"""Offline unit-rate tests for the classic gateway, using no real account files."""
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
import wb_credit_cost as cost


class Estimate(unittest.TestCase):
    def test_both_history_formats_and_invalidation(self):
        sample = dict(realm="cn", model="mock", kind="chat", outcome="completed",
                      total_tokens=100, credit=2)
        body = {"max_tokens": 32, "messages": [{"content": "你好"}]}
        tokens = len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()) + 32
        for ledger in (True, False):
            with self.subTest(ledger=ledger), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                db = root / "ledger.sqlite3"
                if ledger:
                    with closing(sqlite3.connect(db)) as cx:
                        cx.execute("CREATE TABLE events(id INTEGER PRIMARY KEY, n, model, realm, outcome, credit, raw)")

                def add(row):
                    data = json.dumps(row).encode()
                    if ledger:
                        with closing(sqlite3.connect(db)) as cx:
                            cx.execute("INSERT INTO events VALUES(NULL,1,?,?,?,?,?)",
                                       (row["model"], row["realm"], row["outcome"], row["credit"], data))
                            cx.commit()
                    else:
                        with (root / "usage.jsonl").open("ab") as stream:
                            stream.write(data + b"\n")

                for change in (dict(realm="intl"), dict(model="other"), dict(kind="image"),
                               dict(outcome="failed"), dict(error=True), dict(usage_missing=True),
                               dict(credit=0), dict(total_tokens=0), dict(_agg=True)):
                    add(dict(sample, **change))
                self.assertEqual(cost.estimate(root, "cn", "mock", body), 0)
                add(sample)
                self.assertAlmostEqual(cost.estimate(root, "cn", "mock", body), tokens * .02)
                add(dict(sample, total_tokens=0, prompt_tokens=8, completion_tokens=2))
                self.assertAlmostEqual(cost.estimate(root, "cn", "mock", body), tokens * .2)
                add(dict(sample, credit=.001))
                self.assertAlmostEqual(cost.estimate(root, "cn", "mock", body), tokens * .2)

    def test_missing_ledger_is_not_created(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(cost.estimate(directory, "intl", "mock", {}), 0)
            self.assertEqual(list(Path(directory).iterdir()), [])
