"""First-login migration through wb_upgrade.py, using only disposable local data.

Run with the already built gateway: python -B tests/hybrid/test_wizard_flow.py
"""
from contextlib import closing
import http.client
import json
import math
import os
from pathlib import Path
import sqlite3
import time
import unittest
import zipfile

if __package__:
    from . import test_upgrade_launcher as launcher
    from .test_compatibility import _GUARD, request
else:
    import test_upgrade_launcher as launcher
    from test_compatibility import _GUARD, request

import wb_ledger

auto = launcher.auto
WIZARD = "/settings/gateway/wizard"
PROGRESS = {"phase", "percent", "processed", "total"}
PHASES = {"check", "backup", "convert", "verify", "start", "health", "done", "failed"}
FIELDS = PROGRESS | {"state", "storage", "reason", "accounts", "requests", "tokens",
                     "credit", "backup"}
UID = "mock-cn-acct-1"
KEY_ID = "wizard-test-key"


def ledger_rows(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        rows = [json.loads(raw) for raw, in db.execute("SELECT raw FROM events ORDER BY id")]
        markers = [name for name, in db.execute("SELECT name FROM extra WHERE name LIKE 'hybrid_%'")]
        meta = json.loads(db.execute("SELECT state FROM metadata WHERE id=1").fetchone()[0])
    return rows, markers, meta


class WizardFlow(unittest.TestCase):
    # Exercise the actual unified launcher, including Windows process handoff.
    host = launcher.Upgrade.host
    setUp = launcher.Upgrade.setUp
    server = launcher.Upgrade.server
    login = launcher.Upgrade.login

    def fixture(self, storage):
        self.storage = storage
        self.assertNotIn(self.port, (0, 8799))
        self.up = self.enterContext(auto.MockUpstreamServer(host=self.host, seed=260))
        self.assertEqual(self.up.base_url, f"http://127.0.0.1:{self.up.port}")
        self.assertNotIn(self.up.port, (0, 8799))
        (self.base / "sitecustomize.py").write_text(_GUARD, encoding="utf8")
        env = {k: v for k, v in os.environ.items()
               if k.upper() in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE")}
        env.update(PYTHONPATH=str(self.base), PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1",
                   HOME=str(self.base), USERPROFILE=str(self.base), LOCALAPPDATA=str(self.base),
                   APPDATA=str(self.base), TEMP=str(self.base), TMP=str(self.base),
                   TMPDIR=str(self.base), NO_PROXY="127.0.0.1,localhost",
                   ACCOUNTS_DIR=str(self.a), WB_PROXY_USAGE_DIR=str(self.u),
                   WB_CN_CHAT_UPSTREAM=self.up.base_url, WB_CREDITS_WARM_START="0",
                   WB_PROXY_CATALOG_REMOTE="off", WB_USAGE_WARMUP="0",
                   WB_MEDIA_DIR=str(self.base / "media"), WB_PROXY_CATALOG_DIR=str(self.base / "catalog"))
        # No gateway_engine hint, launcher choice, Go writer epoch or lock.
        auto.replace_json(self.cfg, dict(
            api_keys=[dict(id=KEY_ID, name="wizard", key=auto.KEY, enabled=True, realm="cn")],
            usage_db_enabled=storage == "sqlite", scheduler_enabled=False, daily_activity=False,
            update_check_enabled=False, credits_refresh_hours=0, pricing_enabled=False))
        auto.replace_json(self.a / (UID + ".json"), dict(
            uid=UID, realm="cn", product="workbuddy", domain="copilot.tencent.com",
            nickname="Wizard fixture", accessToken="mock-at-1", refreshToken="mock-rt-1",
            expiresAt=int(time.time()) + 86400 * 30, enabled=True, tasksEnabled=False, credits=500))
        self.history = [
            dict(at=int(time.time()) - 120 + i, request_id=f"v261-{i}", account=UID,
                 key=KEY_ID, model=auto.MODEL, realm="cn", status=200, outcome="completed",
                 prompt_tokens=n, completion_tokens=3, total_tokens=n + 3, credit=credit)
            for i, (n, credit) in enumerate(((11, .125), (23, .375)))
        ]
        self.journal.write_text("".join(json.dumps(row) + "\n" for row in self.history),
                                encoding="utf8", newline="\n")
        if storage == "sqlite":
            wb_ledger.convert(str(self.u), accounts=str(self.a))
            self.journal.unlink()
            rows, markers, _ = ledger_rows(self.db)
            self.assertEqual(rows, self.history)
            self.assertEqual(markers, [])
        else:
            self.assertFalse(self.db.exists())
        self.assertFalse((self.u / ".wb-gateway.lock").exists())
        self.assertNotIn("gateway_engine", json.loads(self.cfg.read_bytes()))
        return env

    def progress(self, data):
        self.assertIn(data["phase"], PHASES)
        for key in ("percent", "processed", "total"):
            self.assertIn(type(data[key]), (int, float))
            self.assertTrue(math.isfinite(data[key]) and data[key] >= 0)
        self.assertLessEqual(data["percent"], 100)
        self.assertLessEqual(data["processed"], data["total"])
        self.assertNotEqual(data["phase"], "failed", data)

    def wizard(self, auth, expected, action=None):
        body = None if action is None else {"action": action}
        code, result = request(self, WIZARD, body, auth)
        self.assertEqual(code, 200, result)
        self.assertEqual(set(result), {"ok", "wizard"})
        self.assertIs(result["ok"], True)
        data = result["wizard"]
        if expected is None:
            self.assertIsNone(data)
            return
        self.assertIsInstance(data, dict)
        if expected == "running" and "job" in data:
            self.assertRegex(data["job"], r"^[0-9a-fA-F]{24}$")
            self.assertEqual(set(data), FIELDS | {"job"})
        else:
            self.assertEqual(set(data), FIELDS)
        self.assertEqual(data["state"], expected, data)
        self.assertEqual(data["reason"], "ready", data)
        self.assertIn(data["storage"], ("sqlite", "jsonl"))
        self.assertIsInstance(data["backup"], str)
        self.assertNotRegex(data["backup"], r"[/\\:]")
        self.progress(data)
        for key in ("accounts", "requests", "tokens", "credit"):
            self.assertIn(type(data[key]), (int, float))
            self.assertTrue(math.isfinite(data[key]) and data[key] >= 0)
        if expected in ("offer", "running", "done"):
            self.assertEqual(data["storage"], self.storage)
            self.assertEqual(data["accounts"], 1)
            self.assertEqual(data["requests"], len(self.history))
            self.assertEqual(data["tokens"], sum(r["total_tokens"] for r in self.history))
            self.assertAlmostEqual(data["credit"], sum(r["credit"] for r in self.history))
            self.assertEqual(data["total"], len(self.history))
        if expected == "offer":
            self.assertEqual(data["phase"], "check")
        if expected == "done":
            self.assertEqual((data["phase"], data["percent"]), ("done", 100))
            self.assertEqual(data["processed"], data["total"])
        return data

    def poll(self, path, headers=None):
        # A refused TCP connection on Windows can take longer than the whole
        # temporary listener lifetime. Keep each same-origin poll bounded.
        try:
            with closing(http.client.HTTPConnection(self.host, self.port, timeout=.1)) as conn:
                conn.request("GET", path, headers=headers or {})
                with conn.getresponse() as res:
                    if res.status == 200:
                        return json.loads(res.read())
        except (OSError, http.client.HTTPException):
            pass  # no listener, or the old listener closed during the handoff

    def wait_for_go(self, job):
        headers = {"X-WB-Upgrade-ID": job} if job else {}
        started = time.monotonic()
        deadline = started + 45
        phases = []
        while time.monotonic() < deadline:
            self.assertIsNone(self.proc.poll(), "launcher exited during upgrade")
            info = self.poll("/upgrade/progress", headers)
            if info is not None:
                self.assertEqual(set(info), PROGRESS)
                self.progress(info)
                if job:
                    self.assertEqual(info["total"], len(self.history))
                phases.append(info["phase"])
            elif phases or time.monotonic() - started >= 3:
                health = self.poll("/health")
                # Wait for the actual Go panel, even if a temporary listener responds.
                if health and health.get("autonomous") and health.get("ok") and health.get("panel"):
                    self.assertTrue(phases, "no same-origin upgrade progress observed")
                    return
            # With just two rows, Linux can finish within a single 25 ms
            # listener cycle. Prioritize progress until the first sample.
            time.sleep(.05 if phases else .005)
        self.fail(f"Go panel did not become healthy, observed phases: {phases[-10:]}")

    def check_backup(self, name):
        self.assertTrue(name.endswith(".zip"), name)
        path = launcher.upgrade._control(self.a) / "upgrade" / name
        with zipfile.ZipFile(path) as archive:
            self.assertIsNone(archive.testzip())
            self.assertIn("accounts/settings.json", archive.namelist())
            self.assertIn("accounts/" + UID + ".json", archive.namelist())
            if self.storage == "sqlite":
                copy = self.base / "safety.sqlite3"
                copy.write_bytes(archive.read("usage/ledger.sqlite3"))
                rows = ledger_rows(copy)[0]
            else:
                rows = [json.loads(line) for line in archive.read("usage/usage.jsonl").splitlines()]
            self.assertEqual(rows, self.history)

    def check_ledger(self, count):
        rows, markers, meta = ledger_rows(self.db)
        self.assertEqual(len(rows), len(self.history) + count)
        self.assertEqual(rows[:len(self.history)], self.history)
        self.assertEqual(len({r["request_id"] for r in rows}), len(rows))
        self.assertEqual(markers.count("hybrid_epoch"), 1)
        self.assertEqual(markers.count("hybrid_settled"), count)
        self.assertNotIn("hybrid_intent", markers)
        self.assertNotIn("hybrid_unresolved", markers)
        self.assertEqual((meta["requests"], meta["rows"]), (len(rows), len(rows)))
        self.assertEqual(meta["tokens"], sum(r["total_tokens"] for r in rows))
        self.assertAlmostEqual(meta["credit"], sum(r["credit"] for r in rows), places=9)
        return rows

    def migrate(self, storage):
        env = self.fixture(storage)
        with self.server(env.copy()):
            auth = self.login("python")
            self.assertEqual(request(self, WIZARD)[0], 401)
            self.wizard(auth, "offer")
            running = self.wizard(auth, "running", "start")
            self.wait_for_go(running.get("job"))
            self.assertEqual(request(self, WIZARD)[0], 401)
            auth = self.login("go")
            report = self.wizard(auth, "done")
            self.check_backup(report["backup"])
            self.check_ledger(0)
            self.assertEqual(self.up.state.snapshot()["total_calls"], 0)
            code, reply = request(self, auto.CHAT_PATH, auto.CHAT, auto.AUTH)
            self.assertEqual(code, 200, reply)
            self.assertEqual(reply["choices"][0]["message"]["content"], "tail-ok")
            rows = self.check_ledger(1)
            # The mock records the call after writing the terminal SSE frame.
            deadline = time.monotonic() + 2
            while not self.up.state.snapshot()["total_calls"] and time.monotonic() < deadline:
                time.sleep(.01)
            calls = self.up.state.snapshot()["calls"]
            self.assertEqual(len(calls), 1)
            row = rows[-1]
            self.assertEqual((row["engine"], row["key"], row["account"], row["outcome"]),
                             ("go", KEY_ID, UID, "completed"))
            self.assertGreater(row["total_tokens"], 0)
            self.assertGreater(row["credit"], 0)
            self.assertEqual(row["total_tokens"], calls[0]["total_tokens"])
            self.assertEqual(row["total_tokens"], reply["usage"]["total_tokens"])
            self.assertAlmostEqual(row["credit"], calls[0]["credit"], places=9)
            self.assertEqual(self.wizard(auth, "done"), report)
            self.wizard(auth, None, "dismiss")
            self.wizard(auth, None)
        # A fresh launcher must neither repeat conversion nor display the
        # dismissed report again. The exact same charged row must survive.
        with self.server(env.copy()):
            self.wizard(self.login("go"), None)
            self.assertEqual(self.check_ledger(1), rows)
            self.assertEqual(self.up.state.snapshot()["total_calls"], 1)

    def test_sqlite(self):
        self.migrate("sqlite")

    def test_jsonl(self):
        self.migrate("jsonl")

    def test_later_keep_review(self):
        env = self.fixture("jsonl")
        with self.server(env.copy()):
            auth = self.login("python")
            self.wizard(auth, "offer")
            self.wizard(auth, "later", "later")
            self.wizard(auth, "later")
        with self.server(env.copy()):
            auth = self.login("python")
            self.wizard(auth, "offer")
            self.wizard(auth, "kept", "keep")
        with self.server(env.copy()):
            auth = self.login("python")
            self.wizard(auth, "kept")
            self.wizard(auth, "offer", "review")
            self.wizard(auth, "offer")
        self.assertFalse(self.db.exists())
        self.assertEqual([json.loads(line) for line in self.journal.read_bytes().splitlines()],
                         self.history)
        self.assertEqual(self.up.state.snapshot()["total_calls"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
