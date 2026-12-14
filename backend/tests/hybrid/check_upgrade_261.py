"""Offline v2.6.1 -> current restore -> autonomous Go -> v2.6.1 readback.

Run: python -B tests/hybrid/check_upgrade_261.py
Requires a local v2.6.1 Git tag and the existing gateway binary. No release
archive, production data directory, Python gateway or external API is used.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

if __package__:
    from . import test_go_parent as parent
else:
    import test_go_parent as parent

import wb_data_backup as backup

auto = parent.auto
ROOT = Path(__file__).resolve().parents[2]
TAG = "v2.6.1"

# -I in a fresh interpreter for each direction: importing old and current
# modules in the same process could silently mix their ledger implementations.
OLD = r"""
import json, os, sys
from contextlib import closing
from pathlib import Path

def offline(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "socket.bind", "socket.sendto"):
        raise RuntimeError("network unavailable to archived backup and ledger code")

sys.addaudithook(offline)
source = Path.cwd()
sys.path.insert(0, str(source))
import wb_data_backup, wb_ledger, wb_usage_io, wb_keyquota
for module in (wb_data_backup, wb_ledger, wb_usage_io, wb_keyquota):
    if Path(module.__file__).resolve().parent != source:
        raise RuntimeError("unexpected module origin")

job = json.load(sys.stdin)
accounts = Path(job["accounts"])
usage = Path(job["usage"])
data = wb_data_backup.roots(accounts, usage)
journal = str(usage / "usage.jsonl")
native = job["storage"] == "sqlite"
if job["action"] == "export" and native:
    wb_ledger.convert(usage, accounts=accounts)
if native:
    db = wb_ledger.Ledger(usage, lambda row: row.get("realm"), accounts=accounts)
    wb_ledger.CURRENT = db
    db.keep_open()

try:
    if job["action"] == "export":
        for event in job["history"]:
            if not wb_usage_io.append_line(journal, json.dumps(event)):
                raise RuntimeError("old journal write failed")
        # Keep the SQLite writer open: the backup must include committed WAL data.
        with open(job["archive"], "xb") as target:
            wb_data_backup.write_zip(data, target)
    with wb_usage_io.open_log(journal, "rb") as handle:
        rows = [json.loads(line) for line in handle]
    report = {"rows": rows, "used": wb_keyquota.used(str(usage), job["key_id"])}
    if native:
        report["status"] = db.status()
        report["accounts"] = db.read(lambda cx, state: dict(cx.execute(
            "SELECT account, sum(total_tokens) FROM account_totals GROUP BY account")))
        # validate() opens an immutable image. Include any WAL left by Go
        # shutdown via SQLite's online backup rather than copying a live DB.
        import sqlite3
        snapshot = Path(job["report"]).with_suffix(".sqlite3")
        with closing(db.connection()) as src, closing(sqlite3.connect(snapshot)) as dst:
            src.backup(dst)
        report["metadata"] = wb_ledger.validate(snapshot)
    Path(job["report"]).write_text(json.dumps(report), encoding="utf8")
finally:
    if native:
        db.close()
"""


class Upgrade261(unittest.TestCase):
    setUp = parent.GoParent.setUp
    gateway = parent.GoParent.gateway
    exchange = parent.GoParent.exchange
    health = parent.GoParent.health
    rows = parent.GoParent.rows

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="wb-upgrade-261-")
        cls.addClassCleanup(tmp.cleanup)
        cls.source = Path(tmp.name) / "original"
        archive = Path(tmp.name) / "source.zip"
        subprocess.run(["git", "archive", "--format=zip", "--output", str(archive), TAG],
                       cwd=ROOT, check=True, timeout=45,
                       env=dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0"))
        with zipfile.ZipFile(archive) as src:
            src.extractall(cls.source)
        if not Path(auto.gateway_binary_path()).is_file():
            raise FileNotFoundError(auto.gateway_binary_path())
        if Path(backup.__file__).resolve() != ROOT / "backend" / "wb_data_backup.py":
            raise RuntimeError("restore must use the current worktree")

    def old(self, action, storage, roots, history, archive):
        report = self.root / (action + ".json")
        env = {k: v for k, v in os.environ.items()
               if k.upper() in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE")}
        env.update(HOME=str(self.root), USERPROFILE=str(self.root), APPDATA=str(self.root),
                   LOCALAPPDATA=str(self.root), TEMP=str(self.root), TMP=str(self.root),
                   TMPDIR=str(self.root), WB_SUBBRIDGE_DATA_DIR=str(roots["subbridge-data"]),
                   ACCOUNTS_DIR=str(roots["accounts"]), WB_PROXY_USAGE_DIR=str(roots["usage"]))
        job = dict(action=action, storage=storage, archive=str(archive), history=history,
                   key_id=self.key["id"], report=str(report),
                   accounts=str(roots["accounts"]), usage=str(roots["usage"]))
        subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", OLD],
                       input=json.dumps(job).encode(), cwd=self.source, env=env,
                       check=True, timeout=30)
        return json.loads(report.read_bytes())

    def verify_report(self, report, expected):
        self.assertEqual(report["rows"], expected)
        tokens = sum(r["total_tokens"] for r in expected)
        credit = sum(r["credit"] for r in expected)
        self.assertAlmostEqual(report["used"], credit, places=9)
        if "metadata" in report:
            meta = report["metadata"]
            self.assertTrue(report["status"]["primary"])
            self.assertEqual(report["status"]["rows"], len(expected))
            self.assertEqual((meta["rows"], meta["requests"], meta["tokens"]),
                             (len(expected), len(expected), tokens))
            self.assertAlmostEqual(meta["credit"], credit, places=9)
            self.assertEqual(meta["skipped"], 0)
            by_account = {}
            for row in expected:
                uid = row["account"]
                by_account[uid] = by_account.get(uid, 0) + row["total_tokens"]
            self.assertEqual(report["accounts"], by_account)

    def upgrade(self, storage):
        # Start with fixture accounts only. The source ledger is created and
        # populated entirely by the original tag, never by the current harness.
        original = {group: self.root / "before" / group for group in backup.GROUPS}
        for folder in original.values():
            folder.mkdir(parents=True)
        credentials = {}
        for file in self.accounts.glob("mock-cn-acct-*.json"):
            account = json.loads(file.read_bytes())
            account["nickname"] = TAG + "-" + account["uid"]
            credentials[file.name] = account
            auto.replace_json(original["accounts"] / file.name, account)
        self.assertEqual(len(credentials), 2)
        cfg = dict(self.config, usage_db_enabled=storage == "sqlite")
        for name in ("usage_storage", "gateway_engine", "gateway_native_routes"):
            cfg.pop(name, None)
        cfg["api_keys"][0]["name"] = "restored-from-261"
        auto.replace_json(original["accounts"] / "settings.json", cfg)
        marker = "fixture-bridge.json"
        auto.replace_json(original["subbridge-data"] / marker, {"source": TAG})
        history = [
            dict(at=1700000000 + i, request_id=f"old-{i}", model=auto.MODEL, realm="cn",
                 account=f"mock-cn-acct-{i}", key=self.key["id"], outcome="completed",
                 status=200, prompt_tokens=n, completion_tokens=7, total_tokens=n + 7,
                 credit=credit)
            for i, (n, credit) in enumerate(((123, .012345), (456, .067891)), 1)
        ]
        archive = self.root / "full.zip"
        before = self.old("export", storage, original, history, archive)
        self.verify_report(before, history)
        target = {"accounts": self.accounts, "usage": self.usage,
                  "subbridge-data": self.root / "restored-bridge"}
        with archive.open("rb") as source:
            ready = backup.stage(target, source, archive.stat().st_size)
        self.assertEqual((ready["phase"], ready["storage"]), ("ready", storage))
        self.assertCountEqual(ready["groups"], target)
        pending = backup.choose(target, ready["id"], True,
                                convert_sqlite=True if storage == "legacy" else None)
        self.assertEqual(pending["phase"], "pending")
        self.assertEqual(backup.apply_pending(target), "restored")
        self.assertEqual(backup.status(target)["phase"], "restored")
        self.assertIsNone(backup.apply_pending(target))
        self.assertTrue(self.db.is_file())
        self.assertFalse((self.usage / "usage.jsonl").exists())
        self.assertEqual(json.loads(self.settings.read_bytes()), dict(cfg, usage_db_enabled=True))
        self.assertEqual(json.loads((target["subbridge-data"] / marker).read_bytes()),
                         {"source": TAG})
        for name, account in credentials.items():
            self.assertEqual(json.loads((self.accounts / name).read_bytes()), account)
        self.assertEqual(self.rows(), history)
        with self.gateway():
            code, mime, raw = self.exchange(auto.CHAT)
            self.assertEqual((code, mime), (200, "application/json"), raw)
            reply = json.loads(raw)
            self.assertEqual(reply["choices"][0]["message"]["content"], "tail-ok")
            rows = self.rows()
            self.assertEqual(len(rows), len(history) + 1)
            self.assertEqual(rows[:-1], history)
        calls = self.up.state.snapshot()["calls"]
        self.assertEqual(len(calls), 1)
        call, new = calls[0], rows[-1]
        self.assertEqual(call["path"], "/v2/chat/completions")
        self.assertIn(call["account"], {r["account"] for r in history})
        self.assertEqual((new["engine"], new["key"], new["account"], new["outcome"]),
                         ("go", self.key["id"], call["account"], "completed"))
        self.assertEqual(len({r["request_id"] for r in rows}), len(rows))
        self.assertGreater(call["total_tokens"], 0)
        self.assertGreater(call["credit"], 0)
        for field in ("prompt_tokens", "completion_tokens", "total_tokens"):
            self.assertEqual(new[field], call[field])
            self.assertEqual(reply["usage"][field], call[field])
        self.assertAlmostEqual(new["credit"], call["credit"], places=9)
        after = self.old("read", "sqlite", target, [], archive)
        self.assertIn("metadata", after)
        self.verify_report(after, rows)
        self.assertAlmostEqual(after["used"] - before["used"], call["credit"], places=9)
        label = "JSONL -> SQLite" if storage == "legacy" else "SQLite"
        print(f"{label}: {TAG} readback {len(rows)} events, "
              f"tokens {sum(r['total_tokens'] for r in history)} -> {after['metadata']['tokens']}, "
              f"credit {before['used']:.9f} -> {after['used']:.9f}", flush=True)

    def test_sqlite(self):
        self.upgrade("sqlite")

    def test_jsonl_conversion(self):
        self.upgrade("legacy")


if __name__ == "__main__":
    unittest.main(verbosity=2)
