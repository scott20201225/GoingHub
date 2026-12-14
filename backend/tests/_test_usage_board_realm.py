"""`/usage/board` 的 realm 维度：范围必须一路传到 analytics / 序列 / 矩阵 / 环比。"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))
import wb_proxy as P


class UsageBoardRealmTests(unittest.TestCase):
    def _build(self, realm):
        seen = {}
        def fake_analytics(realm=None, since=None, until=None):
            seen["analytics"] = realm
            return {"models": []}
        def fake_series(lo, hi, step, r=None):
            seen["series"] = r
            return {"series": []}
        def fake_perf(realm="all", **kw):
            seen["perf"] = realm
            return {"by_model": {}}
        def fake_heat(now, r=None):
            seen["heat"] = r
            return {"series": []}
        def fake_prev(period, start, now, step, r=None):
            seen["previous"] = r
            return None
        with mock.patch.object(P, "_warm_usage_board", lambda stop, progress: None), \
             mock.patch.object(P, "_usage_board_window", lambda p, s, u, now: (0, 1)), \
             mock.patch.object(P, "_compute_usage_analytics_uncached", fake_analytics), \
             mock.patch.object(P, "_board_series", fake_series), \
             mock.patch.object(P, "perf_stats", fake_perf), \
             mock.patch.object(P, "_board_heat", fake_heat), \
             mock.patch.object(P, "_board_previous", fake_prev):
            core, matrix = P._build_usage_board(("today", None, None, realm), True,
                                                mock.Mock(is_set=lambda: False), lambda a, b: None)
        return seen

    def test_realm_is_passed_through(self):
        seen = self._build("cn")
        self.assertEqual(seen["analytics"], "cn")
        self.assertEqual(seen["series"], "cn")
        self.assertEqual(seen["perf"], "cn")
        self.assertEqual(seen["heat"], "cn")
        self.assertEqual(seen["previous"], "cn")

    def test_all_maps_to_unfiltered_analytics(self):
        seen = self._build("all")
        self.assertIsNone(seen["analytics"])
        self.assertEqual(seen["perf"], "all")
        self.assertEqual(seen["series"], "all")

    def test_board_series_all_uses_none_bucket_key_and_preview_filters_realm(self):
        seen_realms = []
        with mock.patch.object(
            P, "_usage_timeseries_uncached",
            lambda r, lo, hi, step: seen_realms.append(r) or {"series": [], "credits": []}
        ):
            P._board_series(0, 100, 10, "all")
        self.assertEqual(seen_realms, [None])

        import threading
        import time
        rows = [
            {"at": time.time(), "realm": "cn", "model": "deepseek-v4.1-flash",
             "outcome": "completed", "prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            {"at": time.time(), "realm": "intl", "model": "claude-sonnet",
             "outcome": "completed", "prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
        ]

        def fake_scan(offset, fold, bounds=None, skip_raw=None):
            for row in rows:
                fold(row)
            return offset, None

        with mock.patch.object(P, "_scan_usage_from", fake_scan):
            preview_cn = P._preview_usage_today(("today", None, None, "cn"), threading.Event())
        self.assertEqual(preview_cn["summary"]["window"]["total_tokens"], 15)


if __name__ == "__main__":
    unittest.main(verbosity=2)
