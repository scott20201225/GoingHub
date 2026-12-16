"""Offline regression coverage for #129 using disposable WAL databases."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr
import io
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
import wb_ledger as ledger


class LedgerGuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        ledger.convert(self.root)
        self.db = ledger.Ledger(self.root, lambda row: "cn")
        self.addCleanup(self.db.close)
        self.guard = ledger._ConnectionGuard()
        replacement = patch.object(ledger, "_connections", self.guard)
        replacement.start()
        self.addCleanup(replacement.stop)

    def test_blocked_open_limits_pollers_and_recovers(self):
        entered, release = threading.Event(), threading.Event()
        original = sqlite3.connect

        def blocked(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError("open was not released")
            return original(*args, **kwargs)

        def read():
            with self.db.connect() as cx:
                return cx.execute("SELECT count(*) FROM events").fetchone()

        self.guard.limit = 1
        errors = io.StringIO()
        with ThreadPoolExecutor(1) as pool, patch.object(sqlite3, "connect", side_effect=blocked) as connect:
            pending = pool.submit(read)
            try:
                self.assertTrue(entered.wait(3))
                with redirect_stderr(errors):
                    for _ in range(10):
                        with self.assertRaisesRegex(sqlite3.OperationalError, "stalled"):
                            ledger.Reader(self.db)
                self.assertEqual(connect.call_count, 1)
            finally:
                release.set()
            self.assertEqual(pending.result(), (0,))
        self.assertEqual(errors.getvalue().count("oldest=open"), 1)
        self.assertNotIn(str(self.root), errors.getvalue())
        self.assertEqual(read(), (0,))

    def test_stalled_close_allows_cleanup_and_preserves_rows(self):
        raw = b'{"at":1,"total_tokens":7}\n'
        self.db.append(raw)
        reader = ledger.Reader(self.db)
        self.assertFalse(self.guard.active)
        errors = io.StringIO()
        with patch.object(ledger, "time") as clock, redirect_stderr(errors):
            clock.monotonic.return_value = 100
            with self.guard.track("close"):
                clock.monotonic.return_value += self.guard.stall_seconds
                with self.assertRaises(sqlite3.OperationalError):
                    self.db.connection()
                with patch.object(self.guard, "track", wraps=self.guard.track) as track:
                    reader.close()
                    track.assert_called_once_with("close")
                with self.assertRaises(sqlite3.ProgrammingError):
                    reader.cx.execute("SELECT 1")
        self.assertIn("oldest=close", errors.getvalue())
        with ledger.Reader(self.db) as reopened:
            self.assertEqual(reopened.read(), raw)

    def test_failed_open_and_wrong_thread_close_release_slots(self):
        with patch.object(sqlite3, "connect", side_effect=sqlite3.OperationalError("failed")):
            with self.assertRaisesRegex(sqlite3.OperationalError, "failed"):
                self.db.connection()
        with closing(self.db.connection()) as cx, ThreadPoolExecutor(1) as pool:
            with self.assertRaises(sqlite3.ProgrammingError):
                pool.submit(cx.close).result()
            self.assertFalse(self.guard.active)
            self.assertEqual(cx.execute("PRAGMA trusted_schema").fetchone(), (0,))
        self.assertFalse(self.guard.active)


if __name__ == "__main__":
    unittest.main()
