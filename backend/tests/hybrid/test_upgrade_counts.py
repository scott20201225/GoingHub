"""Upgrade wizard totals and row progress on isolated usage directories."""
from contextlib import closing
import gzip
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
import wb_ledger as ledger
import wb_usage_io as journal


class UpgradeCounts(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.log = self.root / "usage.jsonl"
        self.db = self.root / ledger.NAME

    def snapshot(self):
        # SQLite holds byte-range locks in live -shm files on Windows.
        return {p.relative_to(self.root): (p.stat().st_mtime_ns, p.stat().st_size,
                                           None if p.name.endswith("-shm") else p.read_bytes())
                for p in self.root.rglob("*") if p.is_file()}

    def check_counts(self, requests, tokens, credit, total):
        before = self.snapshot()
        self.assertEqual(ledger.measure_upgrade(str(self.root)),
                         dict(requests=requests, tokens=tokens, credit=credit, total=total))
        self.assertEqual(self.snapshot(), before)

    def test_empty(self):
        missing = self.root / "missing"
        self.assertEqual(ledger.measure_upgrade(missing),
                         dict(requests=0, tokens=0, credit=0.0, total=0))
        self.assertFalse(missing.exists())
        rows = []
        ledger.convert(self.root, row_progress=rows.append)
        self.assertEqual(rows, [0])
        self.check_counts(0, 0, 0, 0)

    def test_pruned_compressed_segment_and_active(self):
        with gzip.open(journal.pruned_path(str(self.log)), "wb") as out:
            out.write(b'\n{"_agg_count":8,"total_tokens":40,"credit":2.5}\n{}\n')
        self.log.write_bytes(b'{"error":"failed","total_tokens":3,"credit":0.25}\n')
        self.assertTrue(journal.rotate(str(self.log), 1))
        segment = Path(journal.sealed_segments(str(self.log))[0][-1])
        with gzip.open(str(segment) + ".gz", "wb") as out:
            out.write(segment.read_bytes())
        segment.unlink()
        self.log.write_bytes(b' \n{"_agg_count":0,"prompt_tokens":12}\n'
                             b'{"_agg_count":"2","total_tokens":"10","credit":"1.5"}')
        self.check_counts(13, 53, 4.25, 5)
        rows, messages = [], []
        with patch.object(ledger, "_PROGRESS_BATCH", 2):
            state = ledger.convert(self.root, messages.append, None, rows.append)
        self.assertEqual(rows, [2, 4, 5])
        self.assertEqual((state["archived"], state["rows"]), (2, 3))
        self.assertTrue(any(m.startswith("SQLite import ") for m in messages))
        self.assertTrue(messages[-1].startswith("SQLite conversion complete"))
        # Once the authoritative database exists, leftover JSONL is ignored.
        self.log.write_bytes(b"invalid")
        self.check_counts(13, 53, 4.25, 5)

    def test_archive_only_exact_batch(self):
        with gzip.open(journal.pruned_path(str(self.log)), "wb") as out:
            out.write(b'{"_agg_count":99}\n \n{}')
        rows = []
        self.check_counts(100, 0, 0, 2)
        with patch.object(ledger, "_PROGRESS_BATCH", 2):
            ledger.convert(self.root, row_progress=rows.append)
        self.assertEqual(rows, [2])
        self.check_counts(100, 0, 0, 2)

    def test_live_and_closed_wal(self):
        ledger.convert(self.root)
        db = ledger.Ledger(self.root, lambda *_: "test")
        with closing(db.connection()) as cx:
            cx.execute("PRAGMA wal_autocheckpoint=0")
            raw = b'{"_agg_count":4,"total_tokens":9,"credit":0.5}\n'
            cx.execute("BEGIN IMMEDIATE")
            db._append(cx, json.loads(raw), raw)
            cx.commit()
            cx.execute("BEGIN IMMEDIATE")
            db._append(cx, json.loads(raw), raw)
            self.assertTrue((self.root / (ledger.NAME + "-wal")).stat().st_size)
            self.check_counts(4, 9, 0.5, 1)
            cx.rollback()
        self.assertFalse((self.root / (ledger.NAME + "-wal")).exists())
        self.check_counts(4, 9, 0.5, 1)

    def test_orphaned_wal_does_not_fall_back_to_jsonl(self):
        self.log.write_bytes(b'{}\n')
        (self.root / (ledger.NAME + "-wal")).write_bytes(b"orphan")
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "orphaned"):
            ledger.measure_upgrade(self.root)
        self.assertEqual(self.snapshot(), before)

    def test_bad_source_is_not_silently_skipped(self):
        self.log.write_bytes(b'{}\n{')
        with self.assertRaises(ValueError):
            ledger.measure_upgrade(self.root)
        with self.assertRaises(ValueError):
            ledger.convert(self.root)
        self.assertFalse(self.db.exists())
        self.log.write_bytes(b'{}\n')
        ledger.convert(self.root)
        with closing(sqlite3.connect(self.db)) as cx:
            cx.execute("UPDATE events SET n=42")
            cx.commit()
        with self.assertRaisesRegex(ValueError, "reconciliation"):
            ledger.measure_upgrade(self.root)

    def test_progress_error_aborts_publication(self):
        self.log.write_bytes(b'{}\n')
        before = self.snapshot()

        def fail(processed):
            raise RuntimeError("interrupted")

        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            ledger.convert(self.root, row_progress=fail)
        self.assertEqual(self.snapshot(), before)
