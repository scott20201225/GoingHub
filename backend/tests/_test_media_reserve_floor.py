"""保留积分是硬下限：单次预估会打穿保留线的媒体单，派发前就拒掉。

`reserve_blocked()` 只比「当前余额」，`media_budget_ok()` 原来只比「余额 < 本次预估」，
所以余额 150、保留 100 的账号接一条 128 分的 kling 视频照样放行，一次就把余额打到 22，
把「归零后领不到每日额度」的坑直接踩穿（#95 验收 2）。

这个套件钉住 `media_budget_ok()` 的第二道检查：

  1. 预估会打穿保留线 → 拒；
  2. 扣完仍在保留线上（含正好等于）→ 放行；
  3. 保留积分为 0 → 行为与改动前一致（只比余额）；
  4. 免费模型不受保留线影响（#95 验收 5）；
  5. 余额未知照旧不拦（新装账号不能被永久挡在门外）；
  6. 日限额那道检查还在保留线之后生效。
"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import wb_proxy

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class FakeAccount(object):
    """只带 media_budget_ok 会读的字段，不碰网络、不碰磁盘。"""

    def __init__(self, uid, remain=1000.0, reserve=0, daily_limit=0, used=0.0,
                 free_models=()):
        self.uid = uid
        self.credits = ({"remain": remain, "size": remain, "used": 0}
                        if remain is not None else None)
        self.reserve_credits = reserve
        self.daily_credit_limit = daily_limit
        self.daily_credits_today = used
        self._free_models = set(free_models)

    def model_is_free(self, model):
        return model in self._free_models


class MediaReserveFloorTests(unittest.TestCase):
    def test_cost_that_would_cross_the_floor_is_refused(self):
        # #95 的复现：余额 150、保留 100、本次 128。
        account = FakeAccount("a", remain=150.0, reserve=100)
        ok, reason = wb_proxy.media_budget_ok(account, 128.0, model="kling-video")
        self.assertFalse(ok)
        self.assertIn("保留线", reason)

    def test_cost_that_stays_above_the_floor_is_allowed(self):
        account = FakeAccount("a", remain=250.0, reserve=100)
        ok, reason = wb_proxy.media_budget_ok(account, 128.0, model="kling-video")
        self.assertTrue(ok)
        self.assertEqual(reason, "")

    def test_cost_that_lands_exactly_on_the_floor_is_allowed(self):
        # 228 - 128 = 100，正好等于保留线：不动用保留的部分，放行。
        account = FakeAccount("a", remain=228.0, reserve=100)
        ok, _ = wb_proxy.media_budget_ok(account, 128.0, model="kling-video")
        self.assertTrue(ok)

    def test_balance_below_cost_keeps_the_original_reason(self):
        account = FakeAccount("a", remain=50.0, reserve=100)
        ok, reason = wb_proxy.media_budget_ok(account, 128.0, model="kling-video")
        self.assertFalse(ok)
        self.assertIn("缓存余额", reason)

    def test_reserve_zero_keeps_the_previous_behaviour(self):
        account = FakeAccount("a", remain=100.0, reserve=0)
        self.assertTrue(wb_proxy.media_budget_ok(account, 6.0)[0])
        self.assertFalse(wb_proxy.media_budget_ok(account, 128.0)[0])

    def test_free_model_ignores_the_reserve(self):
        # 免费模型不花积分，保留线不该拦（#95 验收 5）。
        account = FakeAccount("a", remain=150.0, reserve=100,
                              free_models=("kling-video-free",))
        ok, _ = wb_proxy.media_budget_ok(account, 128.0, model="kling-video-free")
        self.assertTrue(ok)
        # 同一账号接付费模型仍然被拦。
        self.assertFalse(
            wb_proxy.media_budget_ok(account, 128.0, model="kling-video")[0])

    def test_unknown_balance_does_not_block(self):
        account = FakeAccount("a", remain=None, reserve=100)
        ok, reason = wb_proxy.media_budget_ok(account, 128.0, model="kling-video")
        self.assertTrue(ok)
        self.assertEqual(reason, "")

    def test_daily_limit_is_still_checked_after_the_reserve(self):
        account = FakeAccount("a", remain=1000.0, reserve=0,
                              daily_limit=100, used=98.0)
        ok, reason = wb_proxy.media_budget_ok(account, 6.0)
        self.assertFalse(ok)
        self.assertIn("今日额度", reason)

    def test_media_reserve_reads_the_account_override(self):
        self.assertEqual(wb_proxy.media_reserve(FakeAccount("a", reserve=100)), 100)
        self.assertEqual(wb_proxy.media_reserve(FakeAccount("a", reserve=0)), 0)
        # 免费模型一律 0，不管账号设了多少。
        account = FakeAccount("a", reserve=100, free_models=("m-free",))
        self.assertEqual(wb_proxy.media_reserve(account, "m-free"), 0)


class MediaDispatchPassesTheModelTests(unittest.TestCase):
    """保留线的免费模型豁免靠 model 参数，两条派发路径都必须把它传下去。"""

    def test_every_dispatch_call_passes_the_model(self):
        for module in ("wb_classic_media.py", "wb_classic_media_http.py"):
            with self.subTest(module=module):
                with open(os.path.join(ROOT, "backend", module), encoding="utf-8") as handle:
                    text = handle.read()
                calls = re.findall(r"media_budget_ok\(\s*[a-z_]+\s*,\s*cost_hint[^)]*\)", text)
                self.assertGreaterEqual(len(calls), 2)
                for call in calls:
                    self.assertIn("model=model_id", call, call)


if __name__ == "__main__":
    unittest.main()
