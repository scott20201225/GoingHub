# -*- coding: utf-8 -*-
"""Regression tests for Issue #64 (part 2): LogStore bounded queue & crash recovery.

Run with: python tests/_test_logstore_resilience.py
"""
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import wb_logstore


class LogStoreResilienceTests(unittest.TestCase):
    def _entry(self, idx):
        return {
            "id": idx,
            "ts": "2026-12-02T12:00:00",
            "time": "12:00:00",
            "level": "INFO",
            "tag": "system",
            "msg": f"msg-{idx}",
        }

    def test_worker_crash_resets_enabled_thread_wakes_waiters_and_recovers(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = os.path.join(d, "logs.sqlite3")
            store = wb_logstore.LogStore(db_path)

            def failing_loop(_conn):
                raise sqlite3.OperationalError("database or disk is full")

            with mock.patch.object(store, "_loop", side_effect=failing_loop):
                store.configure(True, max_rows=100, max_days=7)
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and (store.enabled or store._thread is not None):
                    time.sleep(0.01)

            self.assertFalse(store.enabled)
            self.assertIsNone(store._thread)

            t0 = time.monotonic()
            self.assertIsNone(store.query(limit=10))
            self.assertIsNone(store.stats())
            self.assertLess(time.monotonic() - t0, 1.0)

            # Once fault clears, configure(True) can restart the worker cleanly.
            self.assertTrue(store.configure(True, max_rows=100, max_days=7))
            store.append(self._entry(1))
            s = store.stats()
            self.assertIsNotNone(s)
            self.assertEqual(s["rows"], 1)
            store.close()

    def test_pending_waiter_woken_promptly_when_loop_dies(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = os.path.join(d, "logs.sqlite3")
            store = wb_logstore.LogStore(db_path)
            started = threading.Event()

            def die_after_start(_conn):
                started.set()
                time.sleep(0.05)
                raise sqlite3.OperationalError("database or disk is full")

            with mock.patch.object(store, "_loop", side_effect=die_after_start):
                store.configure(True)
                self.assertTrue(started.wait(2.0))
                t0 = time.monotonic()
                res = store.stats()
                elapsed = time.monotonic() - t0

            self.assertIsNone(res)
            self.assertLess(elapsed, 1.0, "waiter must not hang 8s after worker exit")
            self.assertFalse(store.enabled)
            self.assertIsNone(store._thread)
            store.close()

    def test_queue_is_bounded_and_close_does_not_deadlock_when_full(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = os.path.join(d, "logs.sqlite3")
            with mock.patch.object(wb_logstore, "_QUEUE_MAX", 8):
                store = wb_logstore.LogStore(db_path)
                release = threading.Event()
                orig_loop = store._loop

                def blocked_loop(conn):
                    release.wait(0.2)
                    orig_loop(conn)

                with mock.patch.object(store, "_loop", side_effect=blocked_loop):
                    store.configure(True)
                    t0 = time.monotonic()
                    for i in range(50):
                        store.append(self._entry(i + 1))
                    self.assertLess(time.monotonic() - t0, 0.5)
                    self.assertLessEqual(store._queue.qsize(), 8)
                    release.set()
                    store.close()
                    self.assertFalse(store.enabled)
                    self.assertIsNone(store._thread)


if __name__ == "__main__":
    unittest.main()
