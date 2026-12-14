# -*- coding: utf-8 -*-
"""Regression tests for LogStore stats caching & since_id fast-path.

Run with: python tests/_test_logstore_idle_cache.py
"""
import datetime
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import wb_logstore


class LogStoreIdleCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "logs.sqlite3")
        self.store = wb_logstore.LogStore(self.db_path)
        self.store.configure(True, max_rows=1000, max_days=7)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _entry(self, idx):
        now = datetime.datetime.now()
        return {
            "id": idx,
            "ts": now.strftime("%Y-%m-%dT%H:%M:%S"),
            "time": now.strftime("%H:%M:%S"),
            "level": "INFO",
            "tag": "system",
            "msg": f"line-{idx}",
        }

    def test_append_before_initial_max_id_read(self):
        self.store.close()
        # Hold the reentrant lock until append has run, so the worker cannot
        # publish its initial database maximum before this entry is queued.
        with self.store._lock:
            self.store.configure(True)
            self.store.append(self._entry(42))
        self.assertEqual(self.store.query()["max_id"], 42)
        self.assertEqual(self.store.query(since_id=41)["max_id"], 42)

    def test_filtered_pages_and_short_page_count(self):
        for idx in (2, 5, 9, 15, 22):
            self.store.append(self._entry(idx))
        page = self.store.query(limit=2, tag="SYSTEM")
        self.assertEqual([x["id"] for x in page["logs"]], [15, 22])
        self.assertEqual((page["total"], page["max_id"]), (5, 22))
        page = self.store.query(limit=2, since_id=5, level="info")
        self.assertEqual([x["id"] for x in page["logs"]], [9, 15])
        self.assertEqual((page["total"], page["max_id"]), (3, 15))
        self.store.close()
        conn = sqlite3.connect(self.db_path)
        try:
            queries = []
            conn.set_trace_callback(queries.append)
            page = self.store._query(conn, limit=2, search="LINE-15")
            self.assertEqual((page["total"], page["max_id"]), (1, 15))
            self.assertEqual(self.store._query(conn, limit=0)["total"], 5)
            self.assertFalse(any("COUNT(" in sql.upper() for sql in queries))
        finally:
            conn.close()

    def test_trim_preserves_newest_with_gaps(self):
        store = wb_logstore.LogStore(":memory:")
        store.configure(False, max_rows=3)
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(wb_logstore._SCHEMA)
            for idx in (2, 8, 12, 30, 41):
                conn.execute("INSERT INTO logs VALUES (:id,:ts,:time,:level,:tag,:msg)",
                             self._entry(idx))
            store._trim(conn)
            store._trim(conn)
            self.assertEqual([x["id"] for x in store._query(conn)["logs"]], [12, 30, 41])
        finally:
            conn.close()

    def test_stats_cached_until_append_or_clear(self):
        self.store.append(self._entry(1))
        self.store.append(self._entry(2))
        s1 = self.store.stats()
        self.assertEqual(s1["rows"], 2)

        with mock.patch.object(self.store, "_stats", wraps=self.store._stats) as stats_spy:
            s2 = self.store.stats()
            s3 = self.store.stats()
            self.assertEqual(s2["rows"], 2)
            self.assertEqual(s3["rows"], 2)
            self.assertEqual(stats_spy.call_count, 0, "idle stats() must hit cache")

        self.store.append(self._entry(3))
        s4 = self.store.stats()
        self.assertEqual(s4["rows"], 3)

        self.store.clear()
        s5 = self.store.stats()
        self.assertEqual(s5["rows"], 0)

    def test_since_id_fast_path_skips_worker_when_idle_and_sees_new_rows(self):
        self.store.append(self._entry(10))
        res1 = self.store.query(limit=200, since_id=0)
        self.assertEqual(res1["max_id"], 10)
        self.assertEqual(len(res1["logs"]), 1)

        with mock.patch.object(self.store, "_query", wraps=self.store._query) as query_spy:
            idle = self.store.query(limit=200, since_id=10)
            self.assertEqual(idle, {"total": 0, "logs": [], "max_id": 10})
            self.assertEqual(query_spy.call_count, 0, "idle since_id poll must skip SQLite")

        self.store.append(self._entry(11))
        fresh = self.store.query(limit=200, since_id=10)
        self.assertEqual(fresh["max_id"], 11)
        self.assertEqual(len(fresh["logs"]), 1)
        self.assertEqual(fresh["logs"][0]["msg"], "line-11")


if __name__ == "__main__":
    unittest.main()
