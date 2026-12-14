"""Token time-series and credit history plumbing (M4 D5).

Run with: python _test_usage_timeseries.py
No upstream credentials or outbound network are used.
"""
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

_startup_dir = tempfile.TemporaryDirectory(prefix="usage-series-")
os.environ["ACCOUNTS_DIR"] = _startup_dir.name
os.environ["WB_PROXY_USAGE_DIR"] = _startup_dir.name
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import wb_proxy


def row(at, total_tokens=100, credit=0.0, error=False, outcome="completed",
        realm="intl"):
    return {"at": at, "model": "m1", "realm": realm, "total_tokens": total_tokens,
            "prompt_tokens": 60, "completion_tokens": 30, "reasoning_tokens": 10,
            "cached_tokens": 5, "credit": credit, "error": error,
            "outcome": outcome}


class TimeseriesTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.log = os.path.join(self.dir.name, "usage.jsonl")
        self.patch = mock.patch.object(wb_proxy, "USAGE_LOG", self.log)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.addCleanup(self.dir.cleanup)

    def write(self, rows):
        with open(self.log, "w", encoding="utf-8") as fh:
            for item in rows:
                fh.write(json.dumps(item) + "\n")

    def test_live_window_recycles_seconds_and_expires_idle_rows(self):
        live = wb_proxy._LiveUsage()
        with mock.patch.object(wb_proxy.time, "monotonic", return_value=10) as clock:
            live.add_completed(100)
            live.add_completed(30)
            live.chat_delta(1)
            clock.return_value = 69
            self.assertEqual(live.snapshot()["rpm"], 2)
            self.assertEqual(live.snapshot()["tpm"], 130)
            self.assertEqual(live.snapshot()["active_chats"], 1)
            clock.return_value = 70
            live.add_completed(9)
            live.chat_delta(-1)
            self.assertEqual(live.snapshot()["tpm"], 9)
            self.assertEqual(live.snapshot()["active_chats"], 0)
            clock.return_value = 130
            self.assertEqual(live.snapshot()["rpm"], 0)

    def test_live_counts_only_committed_completions(self):
        live = wb_proxy._LiveUsage()
        with mock.patch.object(wb_proxy, "_live_usage", live), mock.patch.object(
                wb_proxy.wb_usage_io, "append_line", side_effect=[True, True, False]):
            for outcome in ("completed", "failed", "completed"):
                wb_proxy._persist_usage(row(1, outcome=outcome), "test")
        self.assertEqual(live.snapshot()["rpm"], 1)
        self.assertEqual(live.snapshot()["tpm"], 100)

    def test_bucket_size_auto_scales(self):
        now = time.time()
        one_hour = wb_proxy.usage_timeseries(range="custom", since=now - 3600, until=now)
        self.assertEqual(one_hour["bucket_seconds"], 60)
        three_days = wb_proxy.usage_timeseries(range="custom", since=now - 3 * 86400, until=now)
        self.assertEqual(three_days["bucket_seconds"], 3600)
        thirty_days = wb_proxy.usage_timeseries(range="custom", since=now - 30 * 86400, until=now)
        self.assertEqual(thirty_days["bucket_seconds"], 86400)
        explicit = wb_proxy.usage_timeseries(range="custom", since=now - 3600, until=now,
                                             bucket_seconds=120)
        self.assertEqual(explicit["bucket_seconds"], 120)

    def test_aggregation_counts_tokens_and_credit(self):
        now = time.time()
        self.write([
            row(now - 150, total_tokens=100, credit=2.0),
            row(now - 120, total_tokens=0, credit=1.0, error=True,
                outcome="failed"),
            row(now - 90, total_tokens=0, credit=99.0, outcome="client_aborted"),
            row(now - 60, total_tokens=50, credit=0.5),
        ])
        result = wb_proxy.usage_timeseries(range="custom", since=now - 180, until=now,
                                           bucket_seconds=60)
        totals = {
            "requests": sum(b["requests"] for b in result["series"]),
            "errors": sum(b["errors"] for b in result["series"]),
            "tokens": sum(b["total_tokens"] for b in result["series"]),
            "credit": sum(b["credit"] for b in result["series"]),
        }
        self.assertEqual(totals["requests"], 2)
        # usage_snapshot counts every non-completed row as an error, including
        # client aborts; the series keeps that same definition.
        self.assertEqual(totals["errors"], 2)
        self.assertEqual(totals["tokens"], 150)
        self.assertAlmostEqual(totals["credit"], 3.5)

    def test_realm_filter(self):
        now = time.time()
        self.write([
            row(now - 30, total_tokens=100, realm="cn"),
            row(now - 20, total_tokens=200, realm="intl"),
        ])
        cn = wb_proxy.usage_timeseries(realm="cn", range="custom", since=now - 60, until=now)
        self.assertEqual(sum(b["total_tokens"] for b in cn["series"]), 100)
        all_realms = wb_proxy.usage_timeseries(realm="all", range="custom", since=now - 60,
                                               until=now)
        self.assertEqual(sum(b["total_tokens"] for b in all_realms["series"]), 300)

    def test_custom_window_day_buckets_align_to_local_midnight(self):
        """issue #447：面板热力图用 since=now-366d（任意时刻）拉日桶——
        桶仍必须按本地午夜切分，否则相邻两天会被并进同一个桶（当天的量
        画进昨天的格子）。"""
        now = time.time()
        today0 = wb_proxy._local_midnight(now)
        yest0 = today0 - 86400.0
        rows = [row(yest0 + 60 + i * 3600) for i in range(10)]
        span = max(1.0, now - today0)
        rows += [row(today0 + 1 + i * (span / 6.0)) for i in range(5)]
        self.write(rows)
        got = wb_proxy.usage_timeseries(realm="all", range="custom",
                                        since=now - 366 * 86400, until=now,
                                        bucket_seconds=86400, ttl=0)
        self.assertEqual(got["bucket_seconds"], 86400)
        for b in got["series"]:
            self.assertEqual(wb_proxy._local_midnight(b["at"]), b["at"],
                             "日桶 at 必须落在本地午夜：%r" % (b["at"],))
        by_day = {}
        for b in got["series"]:
            key = wb_proxy._local_day_key(b["at"])
            by_day[key] = by_day.get(key, 0) + b["requests"]
        self.assertEqual(by_day.get(wb_proxy._local_day_key(yest0)), 10)
        self.assertEqual(by_day.get(wb_proxy._local_day_key(today0)), 5)

    def test_custom_window_hour_and_minute_buckets_align_to_wall_clock(self):
        """非整点 / 非整分的 since：小时桶、分钟桶同样要对齐本地墙上时间
        （与切片路径同一网格），不能锚在 since 上。"""
        now = time.time()
        base_hour = wb_proxy._local_hour_start(now - 3600)
        lo = base_hour + 17 * 60 + 23  # 非整点、非整分
        self.write([row(lo + 30), row(lo + 90), row(lo + 150)])
        hourly = wb_proxy.usage_timeseries(realm="all", range="custom",
                                           since=lo, until=lo + 7200,
                                           bucket_seconds=3600, ttl=0)
        self.assertTrue(hourly["series"])
        for b in hourly["series"]:
            self.assertEqual(wb_proxy._local_hour_start(b["at"]), b["at"],
                             "小时桶 at 必须落在本地整点：%r" % (b["at"],))
        minutely = wb_proxy.usage_timeseries(realm="all", range="custom",
                                             since=lo, until=lo + 600,
                                             bucket_seconds=60, ttl=0)
        self.assertTrue(minutely["series"])
        for b in minutely["series"]:
            self.assertEqual(int(b["at"]) % 60, 0,
                             "分钟桶 at 必须落在整分：%r" % (b["at"],))

    def credits_window(self, rows):
        """写日志 + 清时间序列状态（切片/扫描两条路径都从零起）。"""
        self.write(rows)
        wb_proxy._series_cache.clear()
        wb_proxy._series_state.clear()

    def test_credits_top50_ties_keep_log_order(self):
        # 70 条 at 完全相同的计费行跨第 50 名边界：选择必须是「at 倒序、
        # 相同 at 保持日志顺序」——丢掉的只能是同 at 组里日志靠后的那些。
        # 窗口从昨天本地午夜起：切片路径成立，行也全在过去。
        midnight = wb_proxy._local_midnight(time.time() - 86400)
        T = midnight + 3600.0
        rows = [row(T, credit=100.0 + i) for i in range(70)]
        rows += [row(T + 600, credit=200.0 + i) for i in range(5)]
        rows += [row(T - 600, credit=1.0 + i) for i in range(20)]
        self.credits_window(rows)
        # 规范：Python 稳定排序（at 倒序 + 同 at 日志顺序）的前 50 条。
        want = sorted([r for r in rows if r["credit"] > 0],
                      key=lambda r: r["at"], reverse=True)[:50]
        got = wb_proxy.usage_timeseries(realm="all", range="custom", since=midnight,
                                        until=None, ttl=0)
        self.assertEqual([(c["at"], c["credit"]) for c in got["credits"]],
                         [(r["at"], r["credit"]) for r in want])
        # 第 50 名落在同 at 组内部：留下的正是组里日志靠前的 45 条。
        self.assertEqual(len(got["credits"]), 50)
        self.assertEqual(got["credits"][5]["credit"], 100.0)
        self.assertEqual(got["credits"][-1]["credit"], 144.0)
        # 载荷的字段与键序是响应字节的一部分。
        self.assertEqual(list(got["credits"][0].keys()),
                         ["at", "iso", "model", "account", "credit", "total_tokens"])

    def test_credits_scan_builds_only_the_top50_entries(self):
        # 计数桩：整段扫描只为最终进前 50 的行建载荷。前 50 行就是窗口里
        # 最新的 50 条，之后的 1950 行都进不了堆——旧实现会把 2000 条全部
        # 建成字典再排序切片。
        midnight = wb_proxy._local_midnight(time.time() - 86400)
        T = midnight + 7200.0
        rows = [row(T + 1000 - i, credit=500.0 + i) for i in range(50)]
        rows += [row(T - i, credit=1.0 + i) for i in range(1950)]
        self.credits_window(rows)
        os.environ["WB_USAGE_DAY_BUCKETS"] = "0"  # 强制整段扫描路径
        try:
            with mock.patch.object(wb_proxy, "_series_credit_entry",
                                   wraps=wb_proxy._series_credit_entry) as entry:
                got = wb_proxy.usage_timeseries(realm="all", range="custom",
                                                since=midnight, until=None, ttl=0)
        finally:
            os.environ.pop("WB_USAGE_DAY_BUCKETS", None)
        self.assertEqual(entry.call_count, 50)
        self.assertEqual([c["credit"] for c in got["credits"]],
                         [500.0 + i for i in range(50)])

    def test_credits_slice_and_scan_are_byte_identical(self):
        # 同一份日志、同一个窗口：日桶切片与整段扫描（关掉日桶）逐字节一致。
        midnight = wb_proxy._local_midnight(time.time() - 86400)
        T = midnight + 3600.0
        rows = [row(T + i * 3, credit=10.0 + i) for i in range(80)]
        rows += [row(T + 100, credit=90.0) for _ in range(30)]  # 同 at 一组
        self.credits_window(rows)
        os.environ["WB_USAGE_DAY_BUCKETS"] = "0"
        try:
            wb_proxy._series_cache.clear()
            wb_proxy._series_state.clear()
            scan = wb_proxy.usage_timeseries(realm="all", range="custom",
                                             since=midnight, until=None, ttl=0)
        finally:
            os.environ.pop("WB_USAGE_DAY_BUCKETS", None)
        wb_proxy._series_cache.clear()
        wb_proxy._series_state.clear()
        sliced = wb_proxy.usage_timeseries(realm="all", range="custom",
                                           since=midnight, until=None, ttl=0)
        self.assertEqual(json.dumps(sliced["credits"], ensure_ascii=False),
                         json.dumps(scan["credits"], ensure_ascii=False))
        self.assertEqual(json.dumps(sliced["series"], ensure_ascii=False),
                         json.dumps(scan["series"], ensure_ascii=False))


class TimeseriesRouteTests(unittest.TestCase):
    def make_handler(self, authorized=True):
        class Handler(wb_proxy.Handler):
            def __init__(self):
                self.captured = None

            def _authorized(self):
                return authorized

            def _json(self, code, obj):
                self.captured = (code, obj)

        return Handler()

    def test_route_parses_realm_range_and_bucket(self):
        captured = {}

        def fake_series(**kwargs):
            captured.update(kwargs)
            return {"ok": True, "series": []}

        handler = self.make_handler()
        with mock.patch.object(wb_proxy, "usage_timeseries", side_effect=fake_series):
            handler._get_usage_timeseries({
                "realm": ["cn"], "range": ["custom"],
                "since": ["1000"], "until": ["2000"], "bucket": ["120"]})
        code, _obj = handler.captured
        self.assertEqual(code, 200)
        self.assertEqual(captured["realm"], "cn")
        self.assertEqual(captured["range"], "custom")
        self.assertEqual(captured["since"], "1000")
        self.assertEqual(captured["until"], "2000")
        self.assertEqual(captured["bucket_seconds"], 120)

    def test_route_requires_auth(self):
        handler = self.make_handler(authorized=False)
        handler._get_usage_timeseries({})
        self.assertIsNone(handler.captured)


class SQLiteUsageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "usage.jsonl")
        self.index = self.make_index()
        for key, value in (("USAGE_LOG", self.path), ("USAGE_DB", None)):
            patch = mock.patch.object(wb_proxy, key, value)
            patch.start()
            self.addCleanup(patch.stop)

    def make_index(self):
        return wb_proxy.wb_usage_sqlite.UsageIndex(
            self.path, wb_proxy.row_realm, wb_proxy.row_outcome, lambda msg: None)

    def append(self, *rows):
        with open(self.path, "ab") as f:
            for r in rows:
                f.write(r if isinstance(r, bytes) else (json.dumps(r) + "\n").encode())

    def test_upgrade_offer_and_durable_choice(self):
        sql = wb_proxy.wb_usage_sqlite
        with mock.patch.object(wb_proxy, "ACCOUNTS_DIR", self.tmp.name), mock.patch.object(
                wb_proxy, "_USAGE_UPGRADE_BYTES", 0):
            self.append(row(10))
            wb_proxy._init_usage_index()
            self.assertEqual(wb_proxy._USAGE_UPGRADE_BYTES, os.path.getsize(self.path))
            self.assertFalse(os.path.exists(self.index.file))
            # Deferral doesn't create a decision. A later boot still offers it.
            wb_proxy._init_usage_index()
            self.assertGreater(wb_proxy._USAGE_UPGRADE_BYTES, 0)
            for choice in (False, True):
                self.assertFalse(wb_proxy._decide_usage_upgrade(choice)["usage_db_enabled"])
            wb_proxy._init_usage_index()
            self.assertEqual(wb_proxy._USAGE_UPGRADE_BYTES, 0)
            self.assertIsNone(wb_proxy.USAGE_DB)
            self.assertFalse(os.path.exists(self.index.file))
        with tempfile.TemporaryDirectory() as fresh:
            path = os.path.join(fresh, "usage.jsonl")
            self.assertEqual(sql.upgrade_history_bytes(path), 0)
            with open(path, "w") as f:
                f.write('{"at":1}\n')
            self.assertEqual(sql.upgrade_history_bytes(path), 0)

    def test_accept_upgrade_converts_at_restart_and_preserves_rollback(self):
        with mock.patch.object(wb_proxy, "ACCOUNTS_DIR", self.tmp.name), mock.patch.object(
                wb_proxy, "_USAGE_UPGRADE_BYTES", 0):
            self.append(row(10, credit=3), row(20, credit=4))
            wb_proxy._init_usage_index()
            self.assertTrue(wb_proxy._decide_usage_upgrade(True)["usage_db_enabled"])
            self.assertIsNone(wb_proxy.USAGE_DB)
            with mock.patch.object(wb_proxy.wb_ledger, "CURRENT", None):
                self.assertTrue(wb_proxy._decide_usage_upgrade(False)["usage_db_enabled"])
                wb_proxy._init_usage_index()
                db = wb_proxy.USAGE_DB
                self.assertTrue(db.primary)
                self.assertEqual(db.status()["rows"], 2)
                with db.connect() as cx:
                    self.assertEqual(cx.execute("SELECT sum(credit),sum(total_tokens) FROM events").fetchone(), (7,200))
                self.assertFalse(os.path.exists(self.path))
                old = os.path.join(self.tmp.name, ".wb-data-backup", "before-sqlite", "usage.jsonl")
                with open(old, "rb") as f:
                    self.assertEqual(len(f.readlines()), 2)

    def test_conversion_progress_is_distinct_from_incremental_sync(self):
        self.append(*[row(i, credit=0.25) for i in range(1200)], b"bad\n")
        seen = []
        report = self.index._report

        def capture(*args, **kwargs):
            report(*args, **kwargs)
            seen.append(self.index.status()["conversion"])

        with mock.patch.object(self.index, "_report", side_effect=capture):
            self.index.sync()
        phases = [job["phase"] for job in seen]
        self.assertIn("backup", phases)
        self.assertIn("check_backup", phases)
        self.assertTrue(any(j["phase"] == "index" and j["rows"] == 1000
                            and 0 < j["done"] < j["size"] for j in seen))
        self.assertEqual(phases[-2:], ["verify", "complete"])
        final = seen[-1]
        self.assertEqual((final["requests"], final["rows"], final["skipped"]), (1200, 1200, 1))
        self.assertEqual(len({j["id"] for j in seen}), 1)
        self.append(row(1210))
        self.index.sync()
        self.assertEqual(self.index.status()["conversion"], final)
        self.assertEqual(self.index.status()["rows"], 1201)

    def test_failed_import_not_announced_as_complete(self):
        self.append(row(12))
        self.index.begin_conversion()
        initial = self.index.status()["conversion"]
        with mock.patch.object(self.index, "_prepare", side_effect=OSError), mock.patch.object(
                self.index.stop, "wait", side_effect=lambda delay: self.index.stop.set()):
            self.index._run()
        self.assertEqual(self.index.status()["conversion"]["phase"], "retry")
        self.index.stop.clear()
        self.index.sync()
        final = self.index.status()["conversion"]
        self.assertEqual(final["id"], initial["id"])
        self.assertEqual(final["phase"], "complete")

    def test_queries_match_journal(self):
        legacy = row(121, credit=1.5)
        del legacy["realm"]
        self.append(legacy, dict(row(121, credit=2), account="A", key="k"),
                    dict(row(125, credit=3, error=True, outcome="client_aborted"), account="A"),
                    row(140, credit=4, error=True, outcome="failed", realm="cn"),
                    row(148, credit=5), row(151))
        self.index.sync()
        for realm in (None, "intl", "cn"):
            expected = wb_proxy._usage_timeseries_scan(realm, 121, 148, 17)
            with mock.patch.object(wb_proxy, "USAGE_DB", self.index), mock.patch.object(
                    wb_proxy, "_scan_usage_from", side_effect=AssertionError):
                self.assertEqual(wb_proxy._usage_timeseries_scan(realm, 121, 148, 17), expected)
        expected = wb_proxy._usage_by_account_uncached()
        wb_proxy.USAGE_DB = self.index
        with mock.patch.object(wb_proxy, "_byacct_state", {"buckets": None}), mock.patch.object(
                wb_proxy, "_usage_cache_adopt_by_account", side_effect=AssertionError):
            self.assertEqual(wb_proxy._usage_by_account_uncached(), expected)
            self.assertEqual(wb_proxy._byacct_state["offset"], os.path.getsize(self.path))
            self.append(row(152))
            self.assertEqual(sum(b["requests"] for b in wb_proxy._usage_by_account_uncached()), 5)
            self.index.sync()
        with mock.patch.object(wb_proxy, "_recent_scan_filtered", side_effect=AssertionError):
            result = wb_proxy.recent_usage(limit=1, page=2, outcome="failed")
            self.assertEqual(result["total"], 2)
            self.assertTrue(result["total_exact"])
            self.assertEqual(result["rows"][0]["outcome"], "client_aborted")
            self.assertEqual(wb_proxy.recent_usage(
                realm="intl", model="m1", key="k", account="A")["total"], 1)
            self.assertEqual(len(wb_proxy.recent_usage(
                limit=2, page=4, max_rows=3)["rows"]), 1)

    def test_pending_suffix_matches_committed_queries(self):
        import sqlite3
        sql = wb_proxy.wb_usage_sqlite
        self.append(*[dict(row(i, credit=2), account="a", key="k") for i in range(105)])
        self.index.sync()
        self.append(dict(row(104, credit=4), account="a", key="k"),
                    row(104, credit=2, outcome="client_aborted", realm="cn"),
                    {"at": 110, "account": "a", "model": "m1", "credit": 1},
                    b"broken\n", b'{"at":111')
        queries = [(sql.recent, None, {}, 0, 1, 10),
                   (sql.recent, "intl", {"account": "a"}, 5, 3, 2),
                   (sql.recent, None, {"key": "k", "model": "m1"}, 0, 2, 2),
                   (sql.recent, "cn", {"outcome": "failed"}, 0, 1, 5)]
        for realm in (None, "intl", "cn"):
            queries.append((sql.series, realm, 0, 110, 10, 0, wb_proxy._series_credit_entry, 50))
        pending = [self.index.read(*args) for args in queries]
        self.assertNotIn(None, pending)
        self.assertEqual(pending[0][2], 108)
        self.assertEqual(pending[0][-1][0]["at"], 110)
        self.assertEqual(pending[3][2], 1)
        self.assertEqual(pending[4]["credits"][1]["credit"], 2)
        self.assertEqual(pending[4]["credits"][2]["credit"], 4)
        with sqlite3.connect(self.index.file) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM events").fetchone()[0], 105)
        conn.close()
        self.index.sync()
        self.assertEqual(pending, [self.index.read(*args) for args in queries])
        self.assertEqual(self.index.status()["pending_bytes"], 0)

    def test_suffix_limits_and_changed_seam(self):
        sql = wb_proxy.wb_usage_sqlite
        self.append(row(1))
        self.index.sync()
        self.append(row(2), row(3))
        args = (sql.recent, None, {}, 0, 1, 10)
        with mock.patch.object(sql, "_MAX_GAP_BYTES", 1):
            self.assertIsNone(self.index.read(*args))
        with mock.patch.object(sql, "_MAX_GAP_ROWS", 1):
            self.assertIsNone(self.index.read(*args))
        with open(self.path, "r+b") as f:
            f.write(b'{"at": 9')
        self.assertIsNone(self.index.read(*args))
        self.index.sync()
        self.assertEqual(self.index.read(*args)[-1][-1]["at"], 9)

    def test_restart_partial_rewrite_prune(self):
        import zipfile
        self.append(row(1), b"invalid\n", b'{"at":2')
        self.index.sync()
        status = self.index.status()
        self.assertEqual((status["rows"], status["skipped"], status["state"]), (1, 1, "ready"))
        self.assertGreater(status["db_bytes"], 0)
        self.assertGreater(status["backup_bytes"], 0)
        with zipfile.ZipFile(self.index.backup) as backup:
            with open(self.path, "rb") as f:
                self.assertEqual(backup.read("usage.jsonl"), f.read())
        self.append(b'}\n', row(3))
        sql = wb_proxy.wb_usage_sqlite
        self.assertEqual(self.index.read(sql.recent, None, {}, 0, 1, 10)[2], 3)
        self.assertEqual(self.index.status()["state"], "syncing")
        self.assertGreater(self.index.status()["pending_bytes"], 0)
        self.index = self.make_index()
        self.index.sync()
        self.index.sync()
        self.assertEqual(self.index.status()["rows"], 3)
        wb_proxy.wb_usage_io.rotate(self.path, 1)
        self.append(row(4))
        self.index.sync()
        self.assertEqual(self.index.status()["rows"], 4)
        wb_proxy.wb_usage_io.write_pruned_rows(self.path, [
            dict(row(0, 400, credit=4), _agg=True, _agg_count=4)])
        self.index.sync()
        self.assertEqual(self.index.snapshot["requests"], 8)
        self.assertEqual(self.index.status()["rows"], 4)
        with open(self.path + ".new", "wb") as f:
            f.write(b'{"at":8}\n')
        os.replace(self.path + ".new", self.path)
        self.index.sync()
        self.assertEqual(self.index.read(sql.recent, None, {}, 0, 1, 1)[-1][0]["at"], 8)

    def test_failed_transaction_and_corruption_fall_back(self):
        import sqlite3
        self.append(row(10))
        self.index.sync()
        self.append(row(20))
        self.index.stop.set()
        with self.assertRaises(InterruptedError):
            self.index.sync()
        self.index = self.make_index()
        self.index.sync()
        self.assertEqual(self.index.status()["rows"], 2)
        with open(self.index.file, "wb") as f:
            f.write(b"broken database" * 100)
        wb_proxy.USAGE_DB = self.index
        self.assertEqual(wb_proxy._usage_timeseries_scan(None, 0, 30, 60)["series"][0]["requests"], 2)
        with self.assertRaises(sqlite3.DatabaseError):
            self.index.sync()



if __name__ == "__main__":
    unittest.main()
