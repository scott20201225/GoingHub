import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "backend"))
import wb_credit_sync


class TestCreditAutoSync(unittest.TestCase):
    def test_estimate_preserves_real_ledger_offsets_and_backup(self):
        from pathlib import Path
        import wb_ledger
        with tempfile.TemporaryDirectory() as td:
            wb_ledger.convert(Path(td))
            db = wb_ledger.Ledger(td, lambda row: 'codearts')
            sync = wb_credit_sync.CreditAutoSync(types.SimpleNamespace(USAGE_DIR=td))
            try:
                raw = json.dumps(dict(realm='codearts', model='m', at=1234567890,
                                      account='demo', credit=0, total_tokens=123)).encode() + b'\n'
                db.append(raw)
                estimates = [((len(raw), wb_credit_sync.estimate_key(raw)), 1.25)]
                self.assertEqual(sync._backfill_ledger(estimates), 1)
                self.assertEqual(sync._backfill_ledger(estimates), 0)
                with db.connect() as cx:
                    self.assertEqual(cx.execute('select id,raw,credit from events').fetchone(),
                                     (len(raw), raw, 0))
            finally:
                db.close()
            wb_ledger.validate(db.file)

    def test_switch_and_shutdown(self):
        from unittest.mock import patch
        syncer = wb_credit_sync.CreditAutoSync(types.SimpleNamespace())
        with patch.dict(os.environ, {"WB_CREDIT_AUTO_SYNC": "0"}):
            syncer.start()
            self.assertFalse(syncer.is_alive())
        with patch.dict(os.environ, {"WB_CREDIT_AUTO_SYNC": "1"}):
            syncer.start()
            self.assertTrue(syncer.is_alive())
            syncer.stop()
            syncer.join()
            self.assertFalse(syncer.is_alive())

    def test_allocate_delta_exact_sum(self):
        allocs = wb_credit_sync.allocate_delta(1.00, [(1, 100.0), (2, 100.0), (3, 100.0)])
        self.assertEqual(len(allocs), 3)
        self.assertAlmostEqual(sum(v for _, v in allocs), 1.00, places=2)
        # Higher weight gets proportional share
        allocs2 = wb_credit_sync.allocate_delta(2.50, [(10, 1000.0), (11, 4000.0)])
        self.assertEqual(allocs2, [(10, 0.5), (11, 2.0)])

    def test_backfill_codearts_and_raccoon_delta(self):
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "ledger.sqlite3")
            con = sqlite3.connect(db)
            con.execute(
                "CREATE TABLE events (id INTEGER PRIMARY KEY, at NUMERIC, realm TEXT, account TEXT, "
                "model TEXT, key TEXT, outcome TEXT, n INTEGER, prompt_tokens INTEGER, "
                "completion_tokens INTEGER, reasoning_tokens INTEGER, cached_tokens INTEGER, "
                "total_tokens INTEGER, credit REAL, raw BLOB)"
            )
            con.execute("CREATE TABLE extra (id INTEGER PRIMARY KEY,name TEXT,data BLOB,stamp INTEGER)")
            for eid, realm, acct, pt, ct in [
                (1, "codearts", "ca-1", 10000, 500),
                (2, "codearts", "ca-1", 30000, 1500),
                (3, "raccoon", "rc-1", 20000, 1000),
            ]:
                raw = json.dumps({"model": "m", "realm": realm, "credit": 0, "at": eid}).encode("utf-8")
                con.execute(
                    "INSERT INTO events VALUES (?, 1700000000, ?, ?, 'm', 'k', 'completed', 1, ?, ?, 0, 0, ?, 0.0, ?)",
                    (eid, realm, acct, pt, ct, pt + ct, raw),
                )
            con.commit()
            con.close()

            app = types.SimpleNamespace(USAGE_DIR=td, ACCOUNTS_DIR=td, log=lambda *a, **kw: None)
            syncer = wb_credit_sync.CreditAutoSync(app)
            syncer._baseline[("codearts", "ca-1")] = 100.0
            syncer._baseline[("raccoon", "rc-1")] = 500.0
            syncer._poll_events(1000.0)

            # Mock upstream balance fetch: codearts used 100 -> 101.20 (+1.20), raccoon remain 500 -> 496.50 (-3.50)
            def fake_refresh(realm, uid):
                if realm == "codearts":
                    return True, 101.20
                if realm == "raccoon":
                    return True, 496.50
                return False, None

            syncer._refresh_account = fake_refresh
            syncer._process_key(("codearts", "ca-1"), 1100.0)
            syncer._process_key(("raccoon", "rc-1"), 1100.0)

            con = sqlite3.connect(db)
            rows = con.execute("SELECT id, credit, CAST(raw AS TEXT) FROM events ORDER BY id").fetchall()
            import wb_usage_sqlite
            data = wb_usage_sqlite.recent(con, {"rows": 3}, None, {}, 0, 1, 10)[-1]
            self.assertEqual(syncer._backfill_ledger([((1, "mismatched"), 5.0)]), 0)
            con.close()
            self.assertTrue(all(r[1] == 0 and json.loads(r[2])["credit"] == 0 for r in rows))
            self.assertAlmostEqual(sum(r["credit_estimate"] for r in data if r["realm"] == "codearts"), 1.2)
            self.assertEqual(data[0]["credit_estimate"], 3.5)
            self.assertFalse(syncer.is_alive())

            # Negative delta (e.g. top-up / check-in) must not write negative credit
            syncer._pending[("raccoon", "rc-1")] = {"first": 1200.0, "last": 1200.0, "items": [(99, 100.0)]}
            syncer._refresh_account = lambda r, u: (True, 600.0)
            syncer._process_key(("raccoon", "rc-1"), 1300.0)
            self.assertEqual(syncer._baseline[("raccoon", "rc-1")], 600.0)


if __name__ == "__main__":
    unittest.main()
