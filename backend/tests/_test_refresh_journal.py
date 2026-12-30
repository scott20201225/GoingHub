# -*- coding: utf-8 -*-
"""Refresh phase journal: bounded, atomic, secret-free.

Run with: python tests/_test_refresh_journal.py
"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import wb_accounts


class RefreshJournalTests(unittest.TestCase):
    def test_journal_roundtrip_phase(self):
        with tempfile.TemporaryDirectory() as tmp:
            wb_accounts._refresh_journal_write(tmp, "u-pending", "pending")
            data = wb_accounts._refresh_journal_read(tmp)
            self.assertEqual(data["u-pending"]["phase"], "pending")
            wb_accounts._refresh_journal_write(tmp, "u-pending", "committed")
            data = wb_accounts._refresh_journal_read(tmp)
            self.assertEqual(data["u-pending"]["phase"], "committed")

    def test_journal_is_secret_free_and_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            for i in range(wb_accounts._REFRESH_JOURNAL_MAX + 10):
                wb_accounts._refresh_journal_write(tmp, "u-%d" % i, "committed", "reason")
            data = wb_accounts._refresh_journal_read(tmp)
            self.assertLessEqual(len(data), wb_accounts._REFRESH_JOURNAL_MAX)
            self.assertFalse(os.path.exists(os.path.join(tmp, "_REFRESH_JOURNAL_FILE")))
            raw = open(os.path.join(tmp, ".wb-refresh-journal.json"), encoding="utf-8").read()
            self.assertNotIn("secret", raw.lower())
            self.assertNotIn("Bearer", raw)

    def test_journal_concurrent_writes_preserve_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            errors = []

            def worker(idx):
                try:
                    for j in range(10):
                        wb_accounts._refresh_journal_write(tmp, "u-%d-%d" % (idx, j), "committed")
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
            self.assertEqual(errors, [])
            data = wb_accounts._refresh_journal_read(tmp)
            self.assertEqual(len(data), 80)

    def test_journal_handles_non_dict_entry_during_prune_and_redacts_tokens(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, ".wb-refresh-journal.json")
            seed = {"bad-entry": "not-a-dict"}
            for i in range(wb_accounts._REFRESH_JOURNAL_MAX):
                seed["u-%d" % i] = {"at": float(i + 1), "phase": "committed"}
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(seed, fh)
            wb_accounts._refresh_journal_write(
                tmp, "u-new", "failed",
                "Bearer super-secret-tok eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig"
            )
            data = wb_accounts._refresh_journal_read(tmp)
            self.assertLessEqual(len(data), wb_accounts._REFRESH_JOURNAL_MAX)
            reason = data["u-new"]["reason"]
            self.assertNotIn("super-secret-tok", reason)
            self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", reason)
            self.assertIn("[REDACTED]", reason)

    def test_pool_load_skips_refresh_journal_without_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            wb_accounts._refresh_journal_write(tmp, "u-1", "pending")
            logs = []
            pool = wb_accounts.AccountPool(tmp, log=logs.append)
            self.assertEqual(pool.load(), [])
            self.assertEqual(logs, [])

    def test_refresh_save_failure_does_not_write_committed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "u-save-fail.json")
            acc = wb_accounts.Account({
                "uid": "u-save-fail",
                "realm": "intl",
                "domain": "auth.workbuddy.test",
                "accessToken": "old-at",
                "refreshToken": "old-rt",
                "expiresAt": time.time() + 3600,
            }, path=path)
            with mock.patch.object(wb_accounts, "http_json",
                                   return_value={"data": {"accessToken": "new-at", "refreshToken": "new-rt"}}), \
                 mock.patch.object(acc, "save", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    acc.refresh()
            data = wb_accounts._refresh_journal_read(tmp)
            self.assertNotEqual(data.get("u-save-fail", {}).get("phase"), "committed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
