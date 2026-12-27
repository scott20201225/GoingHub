"""签到判定：业务失败不许记成签到成功。

旧实现 `ok: (code == 0 or code == 10001)` 把两类回执判成成功：

- 200 + code 10001 + 「请求处理中，请勿重复操作」——明确没签成；
- 200 + code 0 + 「签到失败，已签到天数不足 7 天」——code 是 0，文案说失败。

并且它拿到 HTTP 200 就先写 `last_checkin`，于是当天 `can_checkin()` 恒为
False，9 点与 21 点两轮都不会重试，这次失败被永久放弃。
"""
import calendar
import io
import os
import sys
import tempfile
import time
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import wb_accounts
import wb_management_pool
import wb_time


def _account(directory):
    account = wb_accounts.Account(
        {"uid": "checkinstate", "accessToken": "token", "realm": "cn"},
        path=os.path.join(directory, "checkinstate.json"))
    account.headers = lambda purpose=None: {}
    return account


def _http_error(code, body):
    return urllib.error.HTTPError("https://example.invalid/", code, "err", {},
                                  io.BytesIO(body.encode("utf-8")))


class CheckinStateTests(unittest.TestCase):
    """四类归因：checked / already / pending / failed。"""

    def test_state_table(self):
        cases = [
            (0, "success", "checked"),
            (0, "OK", "checked"),
            (0, "签到成功，距离 7 天奖励还不足", "checked"),   # 「不足」不能判失败
            (0, "签到失败，已签到天数不足 7 天", "failed"),     # code=0 但文案说失败
            (10001, "今天已签到", "already"),
            # 生产实测：重复签到时上游回的是 code=0 + 这句，旧实现判成 checked，
            # 面板于是弹「签到成功 (+100积分)」，其实一个积分都没加。
            (0, "今天已签到，请明天再来", "already"),
            (10001, "请求处理中，请勿重复操作", "pending"),
            (10001, "每人限领一次，您已领取过", "failed"),      # 补偿码，不是签到
            (11140, "restricted", "failed"),
        ]
        for code, msg, expected in cases:
            with self.subTest(code=code, msg=msg):
                self.assertEqual(wb_accounts.checkin_state(code, msg), expected)


class CheckinWriteGateTests(unittest.TestCase):
    """只有 checked / already 才写 last_checkin。"""

    def _run(self, payload=None, error=None):
        with tempfile.TemporaryDirectory(prefix="checkin-") as directory:
            account = _account(directory)
            account.last_checkin = ""
            patcher = mock.patch.object(wb_accounts, "http_json",
                                        return_value=payload if error is None else None)
            if error is not None:
                patcher = mock.patch.object(wb_accounts, "http_json", side_effect=error)
            with patcher:
                result = account._checkin_upstream()
            return result, account.last_checkin

    def test_a_real_success_is_recorded(self):
        result, last = self._run(payload={"code": 0, "msg": "success"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["state"], "checked")
        self.assertNotEqual(last, "")

    def test_an_already_checked_account_counts_as_done(self):
        result, last = self._run(payload={"code": 10001, "msg": "今天已签到"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["state"], "already")
        self.assertNotEqual(last, "")

    def test_a_pending_receipt_is_not_a_success(self):
        result, last = self._run(payload={"code": 10001, "msg": "请求处理中，请勿重复操作"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"], "pending")
        self.assertEqual(last, "")       # 不写盘，当天 9 点 / 21 点还能重试

    def test_already_keeps_todays_real_checkin_time(self):
        """今天早上定时器签的 09:00:31 不能被晚上手点那次覆盖成点击时刻。"""
        with tempfile.TemporaryDirectory(prefix="checkin-") as directory:
            account = _account(directory)
            account.last_checkin = time.strftime("%Y-%m-%d") + " 09:00:31"
            with mock.patch.object(wb_accounts, "http_json",
                                   return_value={"code": 0, "msg": "今天已签到，请明天再来"}):
                result = account._checkin_upstream()
            self.assertTrue(result["ok"])
            self.assertEqual(result["state"], "already")
            self.assertTrue(account.last_checkin.endswith("09:00:31"))

    def test_already_still_fills_a_missing_record(self):
        """本机没有当天记录时仍要补写，否则定时器当天还会再问一次上游。"""
        result, last = self._run(payload={"code": 0, "msg": "今天已签到，请明天再来"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["state"], "already")
        self.assertNotEqual(last, "")

    def test_code_zero_with_failure_text_is_not_a_success(self):
        result, last = self._run(payload={"code": 0, "msg": "签到失败，已签到天数不足 7 天"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"], "failed")
        self.assertEqual(last, "")

    def test_http_400_already_checked_is_done(self):
        result, last = self._run(error=_http_error(400, '{"code": 10001, "msg": "今天已签到"}'))
        self.assertTrue(result["ok"])
        self.assertEqual(result["state"], "already")
        self.assertNotEqual(last, "")

    def test_http_400_pending_is_not_a_success(self):
        result, last = self._run(error=_http_error(400, '{"code": 10001, "msg": "请求处理中，请勿重复操作"}'))
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"], "pending")
        self.assertEqual(last, "")


class IntlCheckinStatusSnapshotTests(unittest.TestCase):
    """国际版积分刷新也要抓签到状态，否则详情页的「签到奖励」永远空着。"""

    def _intl_account(self, directory):
        account = wb_accounts.Account(
            {"uid": "intlcheckin", "accessToken": "token", "realm": "intl"},
            path=os.path.join(directory, "intlcheckin.json"))
        account.headers = lambda purpose=None: {}
        return account

    def _run_fallback(self, account, status_payload, existing=None):
        account.credits = existing
        empty = {"code": 0, "data": {"Response": {"Data": {"Accounts": []}}}}

        def fake(url, **kwargs):
            if url.endswith(wb_accounts.CHECKIN_STATUS_PATH):
                if isinstance(status_payload, Exception):
                    raise status_payload
                return status_payload
            return empty

        with mock.patch.object(wb_accounts, "http_json", fake):
            return account._fetch_credits_fallback()

    def test_fallback_records_checkin_status_for_intl(self):
        with tempfile.TemporaryDirectory(prefix="checkin-") as directory:
            account = self._intl_account(directory)
            status = {"code": 0, "data": {
                "today_checked_in": True, "streak_days": 4,
                "daily_credit": 25, "today_credit": 25, "active": True}}
            res = self._run_fallback(account, status)
            self.assertTrue(res["ok"])
            self.assertEqual(res["credits"]["checkin"]["today_checked_in"], True)
            self.assertEqual(res["credits"]["checkin"]["today_credit"], 25)
            self.assertEqual(res["credits"]["checkin"]["streak_days"], 4)

    def test_status_fetch_failure_keeps_the_previous_snapshot(self):
        with tempfile.TemporaryDirectory(prefix="checkin-") as directory:
            account = self._intl_account(directory)
            previous = {"today_checked_in": True, "streak_days": 2,
                        "daily_credit": 25, "today_credit": 25, "active": True}
            res = self._run_fallback(account, RuntimeError("status down"),
                                     existing={"remain": 10, "checkin": previous})
            self.assertTrue(res["ok"])
            self.assertEqual(res["credits"]["checkin"], previous)

    def test_empty_status_payload_keeps_the_previous_snapshot(self):
        with tempfile.TemporaryDirectory(prefix="checkin-") as directory:
            account = self._intl_account(directory)
            previous = {"today_checked_in": False, "streak_days": 1,
                        "daily_credit": 25, "today_credit": 0, "active": True}
            res = self._run_fallback(account, {"code": 0, "data": {}},
                                     existing={"remain": 10, "checkin": previous})
            self.assertTrue(res["ok"])
            self.assertEqual(res["credits"]["checkin"], previous)


class CheckinCreditRefreshTests(unittest.TestCase):
    """签到成功后顺手刷新积分快照，面板的剩余积分才会跟着变。"""

    def test_successful_checkin_refreshes_credits(self):
        with tempfile.TemporaryDirectory(prefix="checkin-") as directory:
            account = _account(directory)
            calls = []
            with mock.patch.object(wb_accounts, "http_json",
                                   return_value={"code": 0, "msg": "success"}), \
                    mock.patch.object(wb_accounts.Account, "fetch_credits",
                                      lambda self: (calls.append(self.uid) or {"ok": True})):
                result = account.checkin(trigger="manual")
            self.assertTrue(result["ok"])
            self.assertEqual(calls, ["checkinstate"])

    def test_failed_checkin_does_not_refresh_credits(self):
        with tempfile.TemporaryDirectory(prefix="checkin-") as directory:
            account = _account(directory)
            calls = []
            with mock.patch.object(wb_accounts, "http_json",
                                   return_value={"code": 11140, "msg": "blocked"}), \
                    mock.patch.object(wb_accounts.Account, "fetch_credits",
                                      lambda self: (calls.append(self.uid) or {"ok": True})):
                result = account.checkin(trigger="manual")
            self.assertFalse(result["ok"])
            self.assertEqual(calls, [])

    def test_credit_refresh_failure_does_not_fail_checkin(self):
        with tempfile.TemporaryDirectory(prefix="checkin-") as directory:
            account = _account(directory)
            with mock.patch.object(wb_accounts, "http_json",
                                   return_value={"code": 0, "msg": "success"}), \
                    mock.patch.object(wb_accounts.Account, "fetch_credits",
                                      side_effect=RuntimeError("billing down")):
                result = account.checkin(trigger="manual")
            self.assertTrue(result["ok"])


class StatisticsTimezoneGateTests(unittest.TestCase):
    """统计时区开启后，签到 / 活跃的当日闸门与时间戳按北京时间算。"""

    def setUp(self):
        self._orig = wb_time.enabled()

    def tearDown(self):
        wb_time.set_enabled(self._orig)

    def test_can_checkin_uses_statistics_timezone_day(self):
        # 2026-12-23 16:30 UTC == 2026-12-24 00:30 北京时间
        epoch = calendar.timegm((2026, 12, 23, 16, 30, 0, 0, 0, 0))
        fixed = time.gmtime(epoch + wb_time.BEIJING_OFFSET)
        wb_time.set_enabled(True)
        with tempfile.TemporaryDirectory(prefix="checkin-") as directory:
            account = _account(directory)
            with mock.patch.object(wb_time, "localtime", lambda *a: fixed):
                account.last_checkin = "2026-12-24 00:10:00"
                self.assertFalse(account.can_checkin())
                account.last_checkin = "2026-12-23 23:50:00"
                self.assertTrue(account.can_checkin())
                account.last_daily_chat = "2026-12-24 00:10:00"
                self.assertFalse(account.can_daily_chat())
                account.last_activity_report = "2026-12-24 00:10:00"
                self.assertFalse(account.can_report_activity())

    def test_mark_checkin_done_writes_statistics_timezone_stamp(self):
        epoch = calendar.timegm((2026, 12, 23, 16, 30, 0, 0, 0, 0))
        fixed = time.gmtime(epoch + wb_time.BEIJING_OFFSET)
        wb_time.set_enabled(True)
        with tempfile.TemporaryDirectory(prefix="checkin-") as directory:
            account = _account(directory)
            account.last_checkin = ""
            with mock.patch.object(wb_time, "localtime", lambda *a: fixed):
                account._mark_checkin_done("checked")
            self.assertEqual(account.last_checkin, "2026-12-24 00:30:00")


class PackageStampTimezoneTests(unittest.TestCase):
    """积分包时间戳与统计时区对齐：否则「积分获取历史」的动作关联整体差 8 小时。"""

    def setUp(self):
        self._orig = wb_time.enabled()

    def tearDown(self):
        wb_time.set_enabled(self._orig)

    def test_create_time_and_expiry_follow_statistics_timezone(self):
        wb_time.set_enabled(True)
        account = _account("")
        account.headers = lambda purpose=None: {}
        # 2026-12-24 03:17:35 UTC == 北京时间 11:17:35
        raw = {
            "PackageName": "Check-in Bonus Credits",
            "PackageCode": "P1",
            "CycleCapacitySize": 25,
            "CycleCapacityRemain": 25,
            "CycleCapacityUsed": 0,
            "CreateTime": 1798082255000,
            "DeductionEndTime": 1798732799000,
        }
        pkg = account._parse_package_account(raw)
        self.assertEqual(pkg["create_time"], "2026-12-24 11:17:35")
        self.assertEqual(pkg["expire_time"], "2026-12-31 23:59:59")
        expected_days = (wb_time.mktime((2026, 12, 31, 23, 59, 59, 0, 0, 0))
                         - time.time()) / 86400.0
        self.assertAlmostEqual(pkg["days_left"], round(expected_days, 1), delta=0.15)


class FallbackCheckinTimestampPreservationTests(unittest.TestCase):
    """fallback 保留旧 prev_checkin 时不得重写 updated_iso，避免覆盖当日 last_checkin。"""

    def test_prev_checkin_keeps_its_own_updated_iso(self):
        import wb_time
        today = wb_time.strftime("%Y-%m-%d")
        with tempfile.TemporaryDirectory(prefix="checkin-fb-") as directory:
            account = _account(directory)
            account.realm = "intl"
            account.credits = {
                "remain": 100,
                "updated_iso": f"{today} 00:10:00",
                "checkin": {"today_checked_in": False, "today_credit": 25},
            }
            account.last_checkin = f"{today} 09:00:00"
            account.headers = lambda purpose=None: {"Authorization": "Bearer ok"}
            with mock.patch.object(wb_accounts, "http_json",
                                   return_value={"data": {"Response": {"Data": {"Accounts": []}}}}), \
                 mock.patch.object(wb_accounts.Account, "_fetch_checkin_status", return_value=None):
                res = account._fetch_credits_fallback()
            self.assertTrue(res["ok"])
            self.assertEqual(res["credits"]["checkin"]["updated_iso"], f"{today} 00:10:00")
            # checkin_today_of must prefer newer local last_checkin over older fallback checkin snapshot.
            info = wb_management_pool.checkin_today_of(account)
            self.assertTrue(info["checkin_today"])


if __name__ == "__main__":
    unittest.main()
