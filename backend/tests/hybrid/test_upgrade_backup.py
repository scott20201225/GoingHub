"""Pre-start backups using private synthetic roots only."""
from contextlib import closing
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
import wb_data_backup as backup
import wb_ledger
import wb_upgrade_backup as upgrade
import wb_usage_io


class UpgradeBackup(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.accounts, self.usage, self.bridge = [self.base / g for g in backup.GROUPS]
        env = patch.dict(os.environ, {"WB_SUBBRIDGE_DATA_DIR": str(self.bridge)})
        env.start()
        self.addCleanup(env.stop)
        self.data = backup.roots(self.accounts, self.usage)
        self.archives = self.accounts / backup.CONTROL / "upgrade"

    def ensure(self):
        return upgrade.ensure(self.accounts, self.usage)

    def put(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value)

    def restore(self, path, target):
        with path.open("rb") as source:
            state = backup.stage(target, source, path.stat().st_size)
        backup.choose(target, state["id"], True)
        self.assertEqual(backup.apply_pending(target), "restored")
        return state["id"]

    def test_empty_then_legacy_segments_and_normal_export(self):
        self.assertEqual(self.ensure(), "")
        self.assertFalse(self.accounts.exists())
        self.put(self.accounts / "README.txt", b"placeholder")
        self.put(self.usage / "usage.sqlite3", b"index")
        self.assertEqual(self.ensure(), "")
        self.assertFalse(self.archives.exists())
        self.put(self.accounts / "sub" / "one.json", b'{"token":"synthetic"}')
        self.put(self.bridge / "config.json", b"{}")
        log = self.usage / "usage.jsonl"
        log.write_bytes(b'{"at":1}\n')
        self.assertTrue(wb_usage_io.rotate(str(log), 1))
        log.write_bytes(b'{"at":2}\n')
        name = self.ensure()
        path = self.archives / name
        self.assertEqual(Path(name).name, name)
        if os.name != "nt":
            self.assertEqual(path.stat().st_mode & 0o077, 0)
            self.assertEqual(self.archives.stat().st_mode & 0o077, 0)
        with zipfile.ZipFile(path) as z:
            self.assertEqual(z.read("usage/usage.jsonl"), b'{"at":1}\n{"at":2}\n')
            self.assertEqual(z.read("subbridge-data/config.json"), b"{}")
            self.assertFalse(any(backup.CONTROL in n for n in z.namelist()))
        log.write_bytes(b'{"at":3}\n')
        self.assertEqual(self.ensure(), name)
        self.assertEqual(list(self.archives.glob("*.zip")), [path])
        regular = io.BytesIO()
        backup.write_zip(self.data, regular)
        with zipfile.ZipFile(regular) as z:
            self.assertFalse(any(backup.CONTROL in n for n in z.namelist()))
        target = {g: self.base / "restored" / g for g in backup.GROUPS}
        self.restore(path, target)
        self.assertEqual((target["usage"] / log.name).read_bytes(), b'{"at":1}\n{"at":2}\n')
        self.assertEqual((target["accounts"] / "sub/one.json").read_bytes(), b'{"token":"synthetic"}')

    def test_restore_id_and_cancel(self):
        settings = self.accounts / "settings.json"
        self.put(settings, b'{"fixture":1}')
        first = self.ensure()
        settings.write_bytes(b'{"fixture":2}')
        restored_id = self.restore(self.archives / first, self.data)
        self.assertEqual(json.loads(settings.read_bytes()), {"fixture": 1})
        before = backup.status(self.data)
        second = self.ensure()
        self.assertNotEqual(first, second)
        self.assertEqual(backup.status(self.data), before)
        self.assertEqual(before["id"], restored_id)
        self.assertEqual(self.ensure(), second)
        payload = (self.archives / second).read_bytes()
        state = backup.stage(self.data, io.BytesIO(payload), len(payload))
        self.assertEqual(self.ensure(), second)
        backup.choose(self.data, state["id"], False)
        self.assertEqual(self.ensure(), second)
        self.assertEqual(len(list(self.archives.glob("*.zip"))), 2)
        self.restore(self.archives / first, self.data)
        third = self.ensure()
        self.assertNotIn(third, (first, second))
        self.assertEqual(self.ensure(), third)

    def test_sqlite_wal_is_restorable(self):
        self.put(self.accounts / "settings.json", b"{}")
        self.put(self.usage / "usage.jsonl", b'{"at":1,"total_tokens":3}\n')
        wb_ledger.convert(self.usage, accounts=self.accounts)
        db = self.usage / wb_ledger.NAME
        with closing(sqlite3.connect(db)) as cx:
            cx.execute("PRAGMA journal_mode=WAL")
            cx.execute("PRAGMA wal_autocheckpoint=0")
            cx.execute("INSERT INTO extra(name,data,stamp) VALUES('fixture',?,1)", (b"committed",))
            cx.commit()
            cx.execute("INSERT INTO extra(name,data,stamp) VALUES('fixture',?,2)", (b"pending",))
            path = self.archives / self.ensure()
            self.assertTrue(cx.in_transaction)
            cx.rollback()
        with zipfile.ZipFile(path) as z:
            self.assertIn("usage/ledger.sqlite3", z.namelist())
            self.assertNotIn("usage/usage.jsonl", z.namelist())
            self.assertFalse(any(n.endswith(("-wal", "-shm")) for n in z.namelist()))
        target = {g: self.base / "restore" / g for g in backup.GROUPS}
        self.restore(path, target)
        output = target["usage"] / wb_ledger.NAME
        self.assertEqual(wb_ledger.validate(output)["tokens"], 3)
        with closing(sqlite3.connect(output)) as cx:
            self.assertEqual(cx.execute("SELECT data FROM extra WHERE name='fixture'").fetchall(),
                             [(b"committed",)])

    def test_no_partial_publication_or_false_success(self):
        self.put(self.accounts / "account.json", b"fixture")
        def incomplete(data, output):
            with zipfile.ZipFile(output, "w") as archive:
                archive.writestr(backup.MANIFEST, json.dumps(
                    {"format": backup.FORMAT, "groups": ["accounts", "usage"]}))
        for writer in (incomplete, OSError("storage unavailable")):
            with patch.object(backup, "write_zip", side_effect=writer):
                with self.assertRaises((backup.BackupError, OSError)):
                    self.ensure()
            self.assertFalse(list(self.archives.glob("*.zip")))
            self.assertFalse(list(self.archives.glob("*.tmp")))
        path = self.archives / self.ensure()
        path.write_bytes(b"corrupt")
        with self.assertRaises(backup.BackupError):
            self.ensure()
        self.assertEqual(path.read_bytes(), b"corrupt")

    def test_closed_wal_does_not_create_sidecars_in_source(self):
        wb_ledger.convert(self.usage)
        with closing(sqlite3.connect(self.usage / wb_ledger.NAME)) as db:
            db.execute("PRAGMA journal_mode=WAL")
        self.put(self.usage / "media" / "sample.bin", b"test")
        with closing(sqlite3.connect(self.usage / "logs.sqlite3")) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE fixture (id INTEGER)")
        before = {p: p.read_bytes() for p in self.usage.rglob("*") if p.is_file()}
        self.assertTrue(self.ensure())
        self.assertEqual(before, {p: p.read_bytes() for p in self.usage.rglob("*") if p.is_file()})
        self.assertFalse((self.usage / backup.CONTROL).exists())

    def test_segments_only_and_log_db(self):
        self.put(self.usage / "usage.jsonl", b'{"at":1}\n')
        self.assertTrue(wb_usage_io.rotate(str(self.usage / "usage.jsonl"), 1))
        with closing(sqlite3.connect(self.usage / "logs.sqlite3")) as cx:
            cx.execute("CREATE TABLE logs(data TEXT)")
        with zipfile.ZipFile(self.archives / self.ensure()) as archive:
            self.assertEqual(archive.read("usage/usage.jsonl"), b'{"at":1}\n')
            self.assertIn("usage/logs.sqlite3", archive.namelist())

    def test_corrupt_sqlite(self):
        self.put(self.usage / wb_ledger.NAME, b"not sqlite")
        with self.assertRaises((ValueError, sqlite3.Error)):
            self.ensure()
        self.assertFalse(list(self.archives.glob("*.zip")))

    def test_unsafe_destination(self):
        self.put(self.accounts / "fixture", b"fixture")
        self.archives.parent.mkdir()
        try:
            self.archives.symlink_to(self.base, target_is_directory=True)
        except OSError:
            self.skipTest("no local symlink privilege")
        with self.assertRaises(backup.BackupError):
            self.ensure()
        self.assertFalse(list(self.base.glob("*.zip")))


if __name__ == "__main__":
    unittest.main()
