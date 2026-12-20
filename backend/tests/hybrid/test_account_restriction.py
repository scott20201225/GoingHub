"""Run a synthetic WorkBuddy rejection through the managed Go/Python gateway."""
import json
import sqlite3
import time
import unittest
from contextlib import closing
from pathlib import Path

if __package__:
    from .test_m30_panel import AUTH, CHAT, CHAT_PATH, autonomous, request, sandbox
else:
    from test_m30_panel import AUTH, CHAT, CHAT_PATH, autonomous, request, sandbox


class ManagedRestriction(unittest.TestCase):
    def test_default_keeps_cooldown(self):
        with sandbox("go") as (gw, up):
            async def reject(reader, writer, body, headers, mode, params, rec):
                rec.status = 403
                await up._write_http_json(writer, 403, "Forbidden", {"code": 11140})

            up._dispatch_chat = reject
            with autonomous(gw):
                code, _ = request(gw, CHAT_PATH, CHAT, AUTH)
                self.assertEqual(code, 403)
                self.assertEqual(up.state.snapshot()["total_calls"], 1)
                for path in Path(gw.acc_dir).glob("mock-cn-acct-*.json"):
                    data = json.loads(path.read_bytes())
                    self.assertTrue(data["enabled"])
                    self.assertFalse(data.get("accountBanned"))

    def test_normal_403_does_not_disable(self):
        with sandbox("go", overrides={"WB_GO_DISABLE_ON_11140": "1"}) as (gw, up):
            async def reject(reader, writer, body, headers, mode, params, rec):
                rec.status = 403
                await up._write_http_json(writer, 403, "Forbidden", {"code": 10001})

            up._dispatch_chat = reject
            with autonomous(gw):
                code, _ = request(gw, CHAT_PATH, CHAT, AUTH)
                self.assertEqual(code, 403)
                files = list(Path(gw.acc_dir).glob("mock-cn-acct-*.json"))
                self.assertEqual(len(files), 2)
                for path in files:
                    data = json.loads(path.read_bytes())
                    self.assertTrue(data["enabled"])
                    self.assertFalse(data.get("accountBanned"))

    def test_restriction_survives_restart(self):
        with sandbox("go", overrides={"WB_GO_DISABLE_ON_11140": "1"}) as (gw, up):
            account = Path(gw.acc_dir) / "mock-cn-acct-1.json"
            other = Path(gw.acc_dir) / "mock-cn-acct-2.json"
            other.write_text(json.dumps(dict(json.loads(other.read_bytes()), enabled=False)), encoding="utf8")
            calls = []

            async def reject(reader, writer, body, headers, mode, params, rec):
                rec.status = 403
                code = 11140
                calls.append(code)
                await up._write_http_json(writer, 403, "Forbidden", {"code": code, "message": "unapproved channel"})

            up._dispatch_chat = reject
            db = Path(gw.usage_dir) / "ledger.sqlite3"

            def synced():
                with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
                    count, = conn.execute("SELECT COUNT(*) FROM extra WHERE name LIKE 'hybrid_state_v1:restriction:%'").fetchone()
                return count == 0 and json.loads(account.read_bytes()).get("accountBanned")

            with autonomous(gw):
                code, answer = request(gw, CHAT_PATH, CHAT, AUTH)
                self.assertEqual(code, 403)
                self.assertIn("11140", answer["error"]["message"])
                for _ in range(100):
                    if synced():
                        break
                    time.sleep(.08)
                self.assertTrue(synced(), "panel did not persist restriction")
                data = json.loads(account.read_bytes())
                self.assertFalse(data["enabled"] or data["tasksEnabled"])
                self.assertGreater(data["bannedAt"], 0)
                self.assertFalse(json.loads(other.read_bytes()).get("accountBanned"))
            with autonomous(gw):
                self.assertTrue(synced())
                code, _ = request(gw, CHAT_PATH, CHAT, AUTH)
                self.assertNotEqual(code, 200)
            self.assertEqual(calls, [11140])


if __name__ == "__main__":
    unittest.main()
