"""Go owns the listener and ledger across Python worker restarts."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import threading
from unittest.mock import patch
import time
import unittest

if __package__:
    from . import test_autonomous as auto
    from .test_compatibility import request
else:
    import test_autonomous as auto
    from test_compatibility import request


class GoParent(unittest.TestCase):
    host = auto.HOST
    setUp = auto.Autonomous.setUp
    gateway = auto.Autonomous.gateway
    exchange = auto.Autonomous.exchange
    rows = auto.Autonomous.rows
    health = auto.Autonomous.health
    chat = auto.Autonomous.chat
    settled = auto.Autonomous.settled

    def wait_panel(self, expected):
        until = time.monotonic() + 25
        while time.monotonic() < until:
            if json.loads(self.exchange()[2])["panel"] is expected:
                return
            time.sleep(.04)
        self.fail(f"panel did not reach {expected}")

    def login(self):
        code, payload = request(self, "/panel/login", {"password": "admin"})
        self.assertEqual(code, 200, payload)
        return {"Origin": f"http://{self.host}:{self.port}", "X-Panel-Token": payload["token"]}

    def test_restart(self):
        with self.gateway(panel=True) as proc:
            self.wait_panel(True)
            base = "/settings/gateway"
            for action in ("/reload", "/restart-panel"):
                self.assertEqual(request(self, base + action, {})[0], 401)
            self.assertEqual(request(self, "/accounts/credits/grants", headers=auto.AUTH)[0], 401)
            auth = self.login()
            code, reply = request(self, base, headers=auth)
            self.assertEqual(code, 200)
            status = reply["runtime"]
            self.assertTrue(status["managed_panel"] and status["panel_healthy"])
            self.assertNotEqual(proc.pid, status["panel_pid"])
            self.assertEqual(request(self, "/v1/models", headers=auth)[0], 200)
            self.assertEqual(request(self, "/v1/chat/completions", auto.CHAT, auth)[0], 401)
            self.assertEqual(request(self, "/accounts/credits/grants", headers=auth)[0], 200)
            self.assertEqual(request(self, "/v1/media/tasks", headers={**auth, **auto.AUTH})[0], 200)
            self.assertEqual(request(self, "/v1/models", headers={**auto.AUTH, "X-Panel-Token":"invalid"})[0], 401)
            self.chat()
            for action in ("/reload", "/restart-panel"):
                code, reply = request(self, base + action, {}, auth)
                self.assertEqual(code, 200, reply)
            self.wait_panel(False)
            self.chat(stream=True)
            self.wait_panel(True)
            auth = self.login()
            current = request(self, base, headers=auth)[1]["runtime"]
            self.assertGreater(current["panel_restarts"], status["panel_restarts"])
            self.assertNotEqual(current["panel_pid"], status["panel_pid"])
            self.assertEqual(len(self.rows()), 2)
            self.assertEqual(request(self, "/shutdown", {}, auth)[0], 200)
            self.assertEqual(proc.wait(timeout=20), 0)

    def test_live_credit_hold_and_release(self):
        for uid in ("mock-cn-acct-1", "mock-cn-acct-2"):
            file = self.accounts / (uid + ".json")
            entry = json.loads(file.read_bytes())
            entry["credits"] = dict(remain=150, updated_at=time.time())
            auto.replace_json(file, entry)
        policy = {"global": dict(precheck=True, fallback=128, new_session=100,
                                 stale_hours=1), "cn": None, "intl": None}
        inside, resume = threading.Event(), threading.Event()
        dispatch = self.up._dispatch_chat

        async def hold(*args, **kwargs):
            inside.set()
            while not resume.is_set():
                await asyncio.sleep(.01)
            await dispatch(*args, **kwargs)

        def accounts():
            code, data = request(self, "/accounts?realm=cn", headers=auth)
            self.assertEqual(code, 200)
            return data["accounts"]

        with self.gateway(panel=True) as proc, patch.object(self.up, "_dispatch_chat", hold):
            self.wait_panel(True)
            auth = self.login()
            try:
                self.assertEqual(request(self, "/settings", {"credit_guard": policy}, auth)[0], 200)
                self.assertEqual(request(self, "/settings", headers=auth)[1]["credit_guard"], policy)
                self.assertEqual(request(self, "/settings/gateway/reload", {}, auth)[0], 200)
                with ThreadPoolExecutor(max_workers=1) as workers:
                    future = workers.submit(self.exchange, auto.CHAT)
                    try:
                        self.assertTrue(inside.wait(5))
                        held = [r for r in accounts() if r["creditHeld"]]
                        self.assertEqual(len(held), 1)
                        self.assertEqual(held[0]["creditHeld"], 128)
                        self.assertEqual(held[0]["creditGuardState"], "blocked")
                    finally:
                        resume.set()
                    self.assertEqual(future.result(timeout=8)[0], 200)
                self.assertTrue(all(a["creditHeld"] == 0 for a in accounts()))
            finally:
                request(self, "/shutdown", {}, auth)
                proc.wait(timeout=20)
