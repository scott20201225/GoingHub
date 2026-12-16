"""临期积分优先：实时到期、回退基准、缓存与时区。

这层钉的是「计算口径」而不是分派顺序（顺序由 _test_expiring_priority 覆盖）：
- expire_time 是 UTC+8 墙钟，主机时区（Docker 默认 UTC）不能改变结果；
- 没有 expire_time 的老快照用 days_left，但基准是快照的 updated_at，不是 now；
- 缓存按快照指纹失效，新的 remain 必须立刻生效；
- 窗口秒级判定（含半秒容差）、上限 30 天、权重上限 100；
- 窗口外 10%~20% 缓冲带（权重 2→1）、status!=0 的包不参与、public 下发实时秒。

Run with: python tests/_test_expiring_live.py
"""
import datetime
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import wb_accounts


def make_account(uid, credits=None, window=7):
    data = {"uid": uid, "accessToken": "t-%s" % uid, "realm": "cn"}
    if credits is not None:
        data["credits"] = credits
    account = wb_accounts.Account(data)
    account.expiring_window_days = window
    return account


def packages(*entries, updated_at=None):
    """entries: (expire_text or None, days_left or None, remain)."""
    pkgs = []
    for text, days, remain in entries:
        pkg = {"package_code": "package", "remain": remain, "used": 0, "size": remain}
        if text is not None:
            pkg["expire_time"] = text
        if days is not None:
            pkg["days_left"] = days
        pkgs.append(pkg)
    blob = {"remain": sum(entry[2] for entry in entries), "used": 0, "size": 0,
            "packages": pkgs}
    if updated_at is not None:
        blob["updated_at"] = updated_at
    return blob


def fmt(epoch):
    return datetime.datetime.fromtimestamp(epoch, wb_accounts._CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


class ExpireParseTests(unittest.TestCase):
    def test_pins_china_time_regardless_of_host_zone(self):
        want = datetime.datetime(2026, 12, 1, 9, 0,
                                 tzinfo=wb_accounts._CN_TZ).timestamp()
        # Always true: the parser must read the wall-clock text as +08:00, not as
        # the host zone. CI runs in UTC, so a mktime-based implementation fails
        # here even without touching TZ.
        self.assertAlmostEqual(
            wb_accounts._package_expire_epoch({"expire_time": "2026-12-01 09:00:00"}),
            want, delta=0.5)
        # time.tzset() is Unix-only; do the stronger host-zone switch only where
        # it exists instead of erroring out on Windows.
        if not hasattr(time, "tzset"):
            return
        previous = os.environ.get("TZ")
        try:
            os.environ["TZ"] = "UTC"
            time.tzset()
            self.assertAlmostEqual(
                wb_accounts._package_expire_epoch({"expire_time": "2026-12-01 09:00:00"}),
                want, delta=0.5)
        finally:
            if previous is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = previous
            time.tzset()

    def test_iso_t_separator_is_accepted(self):
        a = wb_accounts._package_expire_epoch({"expire_time": "2026-12-01 09:00:00"})
        b = wb_accounts._package_expire_epoch({"expire_time": "2026-12-01T09:00:00"})
        self.assertEqual(a, b)

    def test_bad_text_is_not_a_deadline(self):
        self.assertIsNone(wb_accounts._package_expire_epoch({"expire_time": "not a date"}))
        self.assertIsNone(wb_accounts._package_expire_epoch({}))


class LiveExpiryTests(unittest.TestCase):
    def test_counts_from_now(self):
        account = make_account("a", packages((fmt(time.time() + 3600), None, 100)))
        self.assertAlmostEqual(account.soonest_expiring_seconds(), 3600, delta=5)

    def test_skips_expired_unfunded_enterprise_and_no_expiry(self):
        now = time.time()
        blob = packages(
            (fmt(now - 60), None, 100),   # already lapsed (epoch in the past)
            (fmt(now + 600), None, 0),    # nothing left to spend
            (fmt(now + 900), None, 100),  # the only valid candidate
        )
        blob["packages"].append({"package_code": "enterprise", "remain": 100,
                                 "expire_time": fmt(now + 300)})
        blob["packages"].append({"no_expiry": True, "remain": 100,
                                 "expire_time": fmt(now + 200)})
        account = make_account("a", blob)
        self.assertAlmostEqual(account.soonest_expiring_seconds(), 900, delta=5)

    def test_days_left_is_anchored_to_the_snapshot_clock(self):
        now = time.time()
        # 0.5 day measured 0.5 day ago -> lapsing right now, dropped as non-positive.
        stale = make_account("a", packages((None, 0.5, 100),
                                           updated_at=now - 0.5 * 86400))
        self.assertIsNone(stale.soonest_expiring_seconds())
        # Fresh snapshot: the same 0.5 day still counts from now.
        fresh = make_account("a", packages((None, 0.5, 100), updated_at=now))
        self.assertAlmostEqual(fresh.soonest_expiring_seconds(), 0.5 * 86400, delta=10)

    def test_cache_follows_the_blob_fingerprint(self):
        now = time.time()
        blob = packages((fmt(now + 3600), None, 100), updated_at=now)
        account = make_account("a", blob)
        self.assertAlmostEqual(account.soonest_expiring_remain_live(), 100, delta=0.01)
        blob["packages"][0]["remain"] = 40
        blob["remain"] = 40
        self.assertAlmostEqual(account.soonest_expiring_remain_live(), 40, delta=0.01)


class WindowTests(unittest.TestCase):
    def test_window_boundary_is_seconds_precise(self):
        now = time.time()
        inside = make_account("in", packages((fmt(now + 0.98 * 86400), None, 10)), window=1)
        outside = make_account("out", packages((fmt(now + 1.02 * 86400), None, 10)), window=1)
        self.assertTrue(inside.in_expiring_window())
        self.assertFalse(outside.in_expiring_window())

    def test_window_is_clamped_to_thirty_days(self):
        now = time.time()
        account = make_account("a", packages((fmt(now + 40 * 86400), None, 10)), window=999)
        self.assertFalse(account.in_expiring_window())

    def test_off_window_never_prefers(self):
        account = make_account("a", packages((fmt(time.time() + 60), None, 10)), window=0)
        self.assertFalse(account.in_expiring_window())


class WeightTests(unittest.TestCase):
    def weight(self, account):
        return wb_accounts.AccountPool._expiry_weight(None, account)

    def test_tiny_first_package_does_not_hide_later_balance(self):
        first = (None, 106.96 / 24, 0.11)
        rest = [(None, 150 / 24, 38.5)] * 12
        tiny = make_account("tiny", packages(first))
        many = make_account("many", packages(first, *rest))
        later = make_account("later", packages((None, 154.96 / 24, 5.65)))
        self.assertLess(self.weight(tiny), self.weight(later))
        self.assertGreater(self.weight(many), self.weight(later))

    def test_weight_counts_all_usable_packages_in_window(self):
        blob = packages((None, 1, 0.11), (None, 4, 462), (None, 4.1, 99999),
                        (None, 0, 99999), updated_at=time.time() - 1)
        for flags in ({"status": 3}, {"no_expiry": True}, {"is_expired": True},
                      {"package_code": "enterprise"}):
            blob["packages"].append(dict(flags, days_left=1, remain=99999))
        account = make_account("many", blob, window=4)
        later = make_account("later", packages((None, 3, 5.65)), window=4)
        self.assertEqual(self.weight(account), 49)
        self.assertEqual(self.weight(later), 21)

    def test_weight_rises_as_expiry_approaches(self):
        now = time.time()
        one_hour = make_account("h1", packages((fmt(now + 3600), None, 100)), window=1)
        six_hours = make_account("h6", packages((fmt(now + 6 * 3600), None, 100)), window=1)
        near_edge = make_account("h21", packages((fmt(now + 21 * 3600), None, 100)), window=1)
        self.assertGreater(self.weight(one_hour), self.weight(six_hours))
        self.assertGreater(self.weight(six_hours), self.weight(near_edge))

    def test_weight_is_capped_so_one_account_cannot_take_everything(self):
        account = make_account("a", packages((fmt(time.time() + 60), None, 10000)), window=1)
        self.assertLessEqual(self.weight(account), 100)

    def test_unknown_credit_data_gets_no_weight(self):
        self.assertEqual(self.weight(make_account("a", None)), 1)

class FadeBandTests(unittest.TestCase):
    def test_band_width_is_ten_to_twenty_percent(self):
        for uid in ("u1", "u2", "u3", "u4", "u5", "u6"):
            fraction = make_account(uid).expiring_fade_fraction()
            self.assertGreaterEqual(fraction, 0.10)
            self.assertLessEqual(fraction, 0.20)

    def test_just_outside_the_window_still_gets_a_small_weight(self):
        now = time.time()
        account = make_account("fade-a", packages((fmt(now + 1.05 * 86400), None, 100)), window=1)
        self.assertFalse(account.in_expiring_window())
        self.assertTrue(account.in_expiring_fade())
        weight = wb_accounts.AccountPool._expiry_weight(None, account)
        self.assertGreater(weight, 1.0)
        self.assertLessEqual(weight, 2.0)

    def test_far_outside_the_band_has_no_preference(self):
        now = time.time()
        account = make_account("fade-b", packages((fmt(now + 1.60 * 86400), None, 100)), window=1)
        self.assertFalse(account.in_expiring_fade())
        self.assertEqual(wb_accounts.AccountPool._expiry_weight(None, account), 1)

    def test_public_exposes_live_seconds_and_window(self):
        now = time.time()
        account = make_account("pub", packages((fmt(now + 600), None, 100)), window=1)
        public = account.public()
        self.assertAlmostEqual(public["expiringSeconds"], 600, delta=5)
        self.assertEqual(public["expiringWindowDays"], 1)


class PackageStatusTests(unittest.TestCase):
    def test_non_zero_status_is_not_counted(self):
        now = time.time()
        blob = packages((fmt(now + 600), None, 100))
        blob["packages"][0]["status"] = 3
        self.assertIsNone(make_account("s3", blob).soonest_expiring_seconds())
        blob["packages"][0]["status"] = 0
        self.assertAlmostEqual(
            make_account("s0", blob).soonest_expiring_seconds(), 600, delta=5)

    def test_missing_status_is_treated_as_normal(self):
        now = time.time()
        blob = packages((fmt(now + 600), None, 100))
        blob["packages"][0].pop("status", None)
        self.assertAlmostEqual(
            make_account("s-none", blob).soonest_expiring_seconds(), 600, delta=5)

class ShareCapTests(unittest.TestCase):
    def _pool(self, accounts, window=1, cap=50):
        pool = wb_accounts.AccountPool(tempfile.mkdtemp(prefix="expiry-cap-"),
                                       log=lambda _m: None)
        pool.accounts = accounts
        pool.apply_expiring_window({"global": window, "intl": window, "cn": window})
        for account in accounts:
            account.expiring_share_cap = cap
        return pool

    def test_hot_account_is_capped_and_the_other_still_serves(self):
        now = time.time()
        hot = make_account("hot", packages((fmt(now + 3600), None, 100)), window=1)
        cool = make_account("cool", packages((fmt(now + 20 * 3600), None, 100)), window=1)
        pool = self._pool([hot, cool], cap=50)
        picks = [pool.pick(realm="cn").uid for _ in range(200)]
        share = picks.count("hot") / float(len(picks))
        self.assertLessEqual(share, 0.62, "上限 50%% 时不应再出现接近独占的份额")
        self.assertGreater(picks.count("cool"), 0, "另一个窗口内账号必须分到流量")


if __name__ == "__main__":
    unittest.main()
