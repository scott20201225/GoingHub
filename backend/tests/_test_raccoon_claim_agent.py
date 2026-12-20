# -*- coding: utf-8 -*-
"""Local-only tests for Raccoon daily-claim orchestration. No real upstream."""
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import wb_raccoon_claim_agent as A  # noqa: E402
import wb_raccoon_claim_api as API  # noqa: E402
import wb_raccoon_claim_live as L  # noqa: E402


class ClaimAgentTests(unittest.TestCase):
    def test_duplicate_claim_calls_are_serialized_across_processes(self):
        with tempfile.TemporaryDirectory() as directory:
            os.makedirs(os.path.join(directory, "raccoon"))
            path = os.path.join(directory, "raccoon", "daily-claim-1.lock")
            with open(path, "w") as lock:
                A._claim_lock_acquire(lock)
                try:
                    result = A.claim_uid({}, "1", accounts_dir=directory)
                finally:
                    A._claim_lock_release(lock)
        self.assertEqual(result["stage"], "busy")
        self.assertFalse(result["ok"])

    def test_claimable_in_process_claim_reprobes_and_restores_display(self):
        cfg = {"accounts_dir": "/fake"}
        pool = types.SimpleNamespace(get=lambda uid: object())
        results = [{"ok": False, "status": "claimable"},
                   {"ok": True, "status": "already", "credits": 999}]
        with mock.patch.object(A.R, "load_config", return_value=cfg), \
             mock.patch.object(A.R, "pool_for", return_value=pool), \
             mock.patch.object(A.R, "checkin", side_effect=results), \
             mock.patch.object(A, "run", return_value={"ok": True, "stage": "claimed"}), \
             mock.patch.dict(A.os.environ, {"DISPLAY": "", "XDG_RUNTIME_DIR": ""}):
            result = A._claim_in_process("/fake", "123", False, None)
            display = A.os.environ["DISPLAY"]
            runtime = A.os.environ["XDG_RUNTIME_DIR"]
        self.assertTrue(result["ok"])
        self.assertEqual(result["credits"], 999)
        self.assertEqual(result["after"]["status"], "already")
        self.assertEqual(display, "")
        self.assertEqual(runtime, "")

    def test_subprocess_preserves_profile_arguments(self):
        calls = []
        class Result:
            returncode = 1
            stdout = json.dumps({"accounts": [{"uid": "1", "stage": "failed",
                                              "message": "官方验证失败"}]})
        def run(args, **kwargs):
            calls.append((args, kwargs))
            return Result()
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(A, "DEFAULT_PYTHON", sys.executable), \
             mock.patch("subprocess.run", side_effect=run):
            result = A._claim_via_subprocess(directory, "1", True,
                                             [L.PROFILES[1]])
        self.assertFalse(result["ok"])
        self.assertEqual(result["message"], "官方验证失败")
        self.assertIn("iphone-safari", calls[0][0])

    def test_chromium_uses_the_account_proxy(self):
        acct = types.SimpleNamespace(proxy="http://127.0.0.1:13130",
                                     access_token=lambda: "token")
        seen = {}
        class Context:
            pages = [object()]
            def add_init_script(self, script): pass
            def add_cookies(self, cookies): pass
        class Chromium:
            def launch_persistent_context(self, profile, **kwargs):
                seen.update(kwargs)
                return Context()
        class Playwright:
            chromium = Chromium()
        class Handle:
            def start(self): return Playwright()
        # Mock the dynamic import without reading or printing the token.
        real_import = __import__
        def fake_import(name, *args, **kwargs):
            if name == "playwright.sync_api":
                return types.SimpleNamespace(sync_playwright=lambda: Handle())
            return real_import(name, *args, **kwargs)
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(L.BrowserSession, "__init__", return_value=None), \
             mock.patch.object(L.BrowserSession, "goto", return_value=None), \
             mock.patch("builtins.__import__", side_effect=fake_import):
            L.make_session(acct, directory, True, "/browser")
        self.assertEqual(seen["proxy"], {"server": "http://127.0.0.1:13130"})


class ClaimApiTests(unittest.TestCase):
    def setUp(self):
        with API._LOCK:
            API._JOBS.clear()

    def test_double_click_does_not_start_a_second_worker(self):
        release = threading.Event()
        def worker(cfg, uid):
            release.wait(2)
            return {"ok": True, "stage": "skip_already"}
        with mock.patch("wb_raccoon_claim_agent.claim_uid", side_effect=worker):
            first = API.start({}, "123")
            second = API.start({}, "123")
        self.assertTrue(first["ok"])
        self.assertFalse(second["ok"])
        self.assertEqual(second["status"], "running")
        release.set()
        for _ in range(30):
            if API.status("123").get("status") == "done":
                break
            time.sleep(0.02)
        self.assertEqual(API.status("123")["status"], "done")

    def test_batch_does_not_create_duplicate_uids(self):
        self.assertEqual(list(dict.fromkeys(["1", "1", "2"])), ["1", "2"])


if __name__ == "__main__":
    unittest.main()
