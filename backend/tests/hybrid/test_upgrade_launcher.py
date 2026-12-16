"""Offline M20.6 migration, preflight and rollback using temporary data only."""
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing, contextmanager
from unittest.mock import patch

if __package__:
    from . import test_autonomous as auto
    from ._harness import free_port
    from .test_compatibility import request
else:
    import test_autonomous as auto
    from _harness import free_port
    from test_compatibility import request

BACKEND = Path(__file__).resolve().parents[2] / "backend"
sys.path.insert(0, str(BACKEND))
import wb_upgrade as upgrade


class Upgrade(unittest.TestCase):
    host = "127.0.0.1"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.a, self.u = self.base / "accounts", self.base / "usage"
        self.a.mkdir()
        self.u.mkdir()
        self.cfg = self.a / "settings.json"
        self.db = self.u / "ledger.sqlite3"
        self.journal = self.u / "usage.jsonl"
        self.port = free_port()
        self.env = dict(WB_SUBBRIDGE_DATA_DIR=str(self.base / "bridge"),
                        WB_GATEWAY_BIN=auto.gateway_binary_path(), API_KEY="")
        env = patch.dict(os.environ, self.env)
        env.start()
        self.addCleanup(env.stop)

    def test_migration_choice(self):
        self.cfg.write_text('{"api_keys":[]}', encoding="utf8")
        self.journal.write_text(json.dumps(dict(at=time.time(), account="test", realm="cn",
            model="example", total_tokens=17, credit=0.25)) + "\n", encoding="utf8")
        self.assertEqual(upgrade.check(self.a, self.u), "legacy")
        self.assertFalse(upgrade._control(self.a).exists())
        mode, reason, backup = upgrade.prepare(self.a, self.u)
        self.assertEqual((mode, reason), ("python", "legacy"))
        self.assertTrue(backup)
        self.assertFalse(self.db.exists())
        self.assertTrue(self.journal.is_file())
        mode, reason, other = upgrade.prepare(self.a, self.u, convert=True)
        self.assertEqual((mode, reason, other), ("go", "ready", backup))
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT total_tokens,credit FROM events").fetchall(), [(17, .25)])
        self.assertEqual(upgrade.prepare(self.a, self.u)[2], backup)

    def test_offline_convert_retires_existing_offer(self):
        import wb_wizard
        self.cfg.write_text('{"api_keys":[]}', encoding="utf8")
        self.journal.write_bytes(b'{"at":123,"total_tokens":17}\n')
        endpoint = (self.host, self.port)
        self.assertEqual(upgrade.prepare(self.a, self.u, endpoint=endpoint)[0], "python")
        self.assertEqual(wb_wizard._read(self.a)["state"], "offer")
        with patch.object(upgrade.wb_ledger, "convert", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(upgrade.Blocked, "conversion"):
                upgrade.prepare(self.a, self.u, convert=True, endpoint=endpoint)
        self.assertEqual(wb_wizard._read(self.a)["state"], "offer")
        self.assertEqual(upgrade.prepare(self.a, self.u, convert=True, endpoint=endpoint)[0], "go")
        self.assertEqual(wb_wizard._read(self.a)["state"], "closed")
        for _ in range(2):
            self.assertEqual(upgrade.prepare(self.a, self.u, endpoint=endpoint)[0], "go")
        self.assertEqual(upgrade.prepare(self.a, self.u, "python", endpoint=endpoint)[0], "python")
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT total_tokens FROM events").fetchall(), [(17,)])

    def test_missing_binary_and_guard(self):
        self.cfg.write_text('{"api_keys":[]}', encoding="utf8")
        with patch.object(upgrade, "_binary", return_value=""):
            self.assertEqual(upgrade.prepare(self.a, self.u)[:2], ("python", "missing_go"))
            with self.assertRaisesRegex(upgrade.Blocked, "missing_go"):
                upgrade.prepare(self.a, self.u, "go")
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("INSERT INTO extra(name,data,stamp) VALUES('hybrid_intent',X'00',0)")
            db.commit()
        with self.assertRaisesRegex(upgrade.Blocked, "ledger"):
            upgrade.prepare(self.a, self.u, "python")

    def test_no_overwrite_on_bad_inputs(self):
        self.cfg.write_text('{"api_keys":[],"api_keys":[]}', encoding="utf8")
        with self.assertRaisesRegex(upgrade.Blocked, "settings"):
            upgrade.prepare(self.a, self.u)
        self.cfg.write_text('{"api_keys":[]}', encoding="utf8")
        self.journal.write_bytes(b"broken\n")
        with self.assertRaisesRegex(upgrade.Blocked, "conversion"):
            upgrade.prepare(self.a, self.u, convert=True)
        self.assertFalse(self.db.exists())
        self.assertEqual(self.journal.read_bytes(), b"broken\n")
        self.db.write_bytes(b"bad")
        with self.assertRaisesRegex(upgrade.Blocked, "ledger"):
            upgrade.prepare(self.a, self.u)
        self.assertEqual(self.db.read_bytes(), b"bad")

    def test_pending_restore_under_launcher_lock(self):
        self.cfg.write_text('{"api_keys":[]}', encoding="utf8")
        self.journal.write_text(json.dumps(dict(at=time.time(), account="sample", realm="cn",
            model="example", total_tokens=43, credit=0.12)) + "\n", encoding="utf8")
        data = upgrade.backup.roots(self.a, self.u)
        archive = io.BytesIO()
        upgrade.backup.write_zip(data, archive)
        archive.seek(0)
        ready = upgrade.backup.stage(data, archive, len(archive.getvalue()))
        upgrade.backup.choose(data, ready["id"], True, convert_sqlite=True)
        self.journal.write_bytes(b"")
        with upgrade._exclusive(self.u / ".wb-gateway.lock"):
            mode, reason, name = upgrade.prepare(self.a, self.u)
        self.assertEqual((mode, reason), ("go", "ready"))
        self.assertIn(ready["id"], name)
        self.assertEqual(len(list((upgrade._control(self.a) / "upgrade").glob("*.zip"))), 2)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT total_tokens FROM events").fetchall(), [(43,)])

    def test_read_only_check(self):
        self.cfg.write_text('{"api_keys":[]}', encoding="utf8")
        upgrade.prepare(self.a, self.u)
        before = {p: p.read_bytes() for p in self.base.rglob("*") if p.is_file()}
        self.assertEqual(upgrade.check(self.a, self.u), "ready")
        self.assertEqual(before, {p: p.read_bytes() for p in self.base.rglob("*") if p.is_file()})

    def test_empty_keys_remain_revoked(self):
        import wb_http_access
        from types import SimpleNamespace
        self.cfg.write_text('{"api_keys":[],"launcher_key":"retired"}', encoding="utf8")
        app = SimpleNamespace(ACCOUNTS_DIR=str(self.a), configured_keys=lambda: [], API_KEY="retired")
        with patch.dict(os.environ, WB_UPGRADE_LAUNCH="1"), patch.object(wb_http_access, "app", app, create=True):
            self.assertTrue(wb_http_access.auth_required())
            self.assertIsNone(wb_http_access.identify_key("retired"))

    def test_fresh_and_auth(self):
        import wb_wizard
        expected = ("python", "default_python") if wb_wizard.recommended_engine() == "python" else ("go", "ready")
        self.assertEqual(upgrade.prepare(self.a, self.u)[:2], expected)
        self.assertTrue(self.db.exists())
        self.assertEqual(wb_wizard.is_confirmed(self.a), (True, expected[0]))
        self.cfg.write_text('{"auth_disabled":true}', encoding="utf8")
        with self.assertRaises(upgrade.Blocked):
            upgrade.prepare(self.a, self.u, "go")

    def login(self, mode):
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                self.fail("launcher exited before readiness")
            try:
                code, state = request(self, "/health")
                if code == 200 and (mode == "python" and not state.get("autonomous")
                                    or mode == "go" and state.get("panel")):
                    code, data = request(self, "/panel/login", {"password": "admin"})
                    if code == 200:
                        return {"Origin": f"http://{self.host}:{self.port}",
                                "X-Panel-Token": data["token"]}
            except (OSError, ValueError):
                pass
            time.sleep(.08)
        self.fail(f"{mode} failed to start")

    @contextmanager
    def server(self, env):
        env.pop("WB_GATEWAY_ENGINE", None)
        env.update(self.env)
        args = [sys.executable, "-X", "utf8", str(BACKEND / "wb_upgrade.py"),
                "--port", str(self.port), "--accounts-dir", str(self.a), "--usage-dir", str(self.u)]
        with (self.base / "sample.log").open("wb") as log, subprocess.Popen(
                args, cwd=self.base, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log) as proc:
            self.proc = proc
            try:
                yield
            finally:
                if proc.poll() is None:
                    try:
                        auth = self.login("go" if request(self, "/health")[1].get("autonomous") else "python")
                        request(self, "/shutdown", {}, auth)
                        proc.wait(timeout=15)
                    except Exception:
                        if proc.poll() is None:
                            proc.terminate()
                            proc.wait(timeout=10)
                        raise

    def test_go_to_python_to_go(self):
        with auto.MockUpstreamServer(host=self.host, seed=260) as upstream:
            a, u, env = auto.build_synthetic_env(
                str(self.base), upstream.base_url, api_key=auto.KEY, gateway_engine="go")
            self.a, self.u = Path(a), Path(u)
            self.db = self.u / "ledger.sqlite3"
            route = "/settings/gateway"
            def identity():
                settings = json.loads((self.a / "settings.json").read_text(encoding="utf8"))
                accounts = [json.loads(path.read_text(encoding="utf8")) for path in sorted(self.a.glob("mock-cn-acct-*.json"))]
                self.assertEqual(len(accounts), 2)
                return (settings["api_keys"], settings["usage_storage"], settings["upstream"],
                        [(account["uid"], account["accessToken"], account["enabled"]) for account in accounts])

            def history():
                with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as db:
                    self.assertEqual(db.execute("PRAGMA quick_check").fetchone(), ("ok",))
                    return db.execute("SELECT id,account,model,total_tokens,credit,raw FROM events ORDER BY id").fetchall()

            original = identity()
            with self.server(env):
                headers = self.login("go")
                self.assertEqual(request(self, "/settings", headers=headers)[1]["gateway_runtime_engine"], "go")
                import wb_update_portable as portable
                version = portable._served_version(BACKEND / "wb_proxy.py")
                self.assertTrue(version)
                self.assertTrue(portable.wait_health(self.port, timeout=3, expect_version=version))
                self.assertTrue(request(self, route, headers=headers)[1]["upgrade"]["backup"])
                self.assertEqual(request(self, auto.CHAT_PATH, auto.CHAT, auto.AUTH)[0], 200)
                first = history()
                self.assertEqual(len(first), 1)
                self.assertGreater(first[0][3], 0)
                code, data = request(self, route+"/next-engine", {"engine": "python"}, headers)
                self.assertEqual(code, 200, data)
                self.assertTrue(data["switching"])
                headers = self.login("python")
                self.assertEqual(request(self, "/settings", headers=headers)[1]["gateway_runtime_engine"], "python")
                self.assertEqual(identity(), original)
                self.assertEqual(history(), first)
                self.assertEqual(request(self, route, headers=headers)[1]["upgrade"]["reason"], "rollback")
                self.assertEqual(request(self, auto.CHAT_PATH, auto.CHAT, auto.AUTH)[0], 200)
                code, data = request(self, route+"/next-engine", {"engine": "go"}, headers)
                self.assertEqual(code, 200, data)
                self.assertTrue(data["restart_required"])
            second = history()
            self.assertEqual(len(second), 2)
            self.assertEqual(second[:1], first)
            with self.server(env):
                self.login("go")
                self.assertEqual(identity(), original)
                self.assertEqual(history(), second)
                self.assertEqual(request(self, auto.CHAT_PATH, auto.CHAT, auto.AUTH)[0], 200)
            self.assertEqual(history()[:2], second)
            self.assertEqual(identity(), original)
            with closing(sqlite3.connect(self.db)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 3)
                self.assertEqual(db.execute("SELECT count(*) FROM extra WHERE name IN "
                                            "('hybrid_intent','hybrid_unresolved')").fetchone()[0], 0)
