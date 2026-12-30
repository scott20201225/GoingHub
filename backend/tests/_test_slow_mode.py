"""Deterministic tests for per-channel Slow Mode across Python backend & pools."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import wb_accounts
import wb_codearts
import wb_management_settings
import wb_raccoon
import wb_settings
import wb_upstream_pool


class _StubHandler:
    def __init__(self):
        self.status = None
        self.body = None

    def _json(self, status, body):
        self.status = status
        self.body = body
        return status

    def _error(self, status, message, err_type="error"):
        self.status = status
        self.body = {"error": {"message": message, "type": err_type}}
        return status


class SlowModeSettingsTests(unittest.TestCase):
    def test_defaults_validation_and_persistence(self):
        with tempfile.TemporaryDirectory(prefix="wb-slow-") as d:
            cfg = wb_settings.slow_mode_config(d)
            self.assertEqual(cfg, {
                "enabled": False,
                "realms": [],
                "max_concurrent": 1,
                "single_connection": True,
                "prefer_expiring": False,
            })
            self.assertFalse(wb_settings.slow_mode_for_realm(d, "cn")["active"])

            saved = wb_settings.set_slow_mode(d, {
                "enabled": True,
                "realms": ["CN", "codearts", "cn"],
                "max_concurrent": 5,
                "single_connection": True,
                "prefer_expiring": True,
            })
            self.assertEqual(saved["realms"], ["cn", "codearts"])
            self.assertEqual(saved["max_concurrent"], 5)
            self.assertTrue(saved["prefer_expiring"])
            self.assertTrue(wb_settings.slow_mode_for_realm(d, "cn")["active"])
            self.assertTrue(wb_settings.slow_mode_for_realm(d, "codearts")["active"])
            self.assertFalse(wb_settings.slow_mode_for_realm(d, "intl")["active"])

            # Upper boundary 100 persists cleanly.
            saved_max = wb_settings.set_slow_mode(d, {"max_concurrent": 100})
            self.assertEqual(saved_max["max_concurrent"], 100)

            for bad in (
                {"max_concurrent": 0},
                {"max_concurrent": -1},
                {"max_concurrent": 101},
                {"max_concurrent": True},
                {"max_concurrent": "3"},
                {"max_concurrent": 1.5},
                {"realms": ["bogus"]},
                {"enabled": "true"},
                {"unknown": 1},
            ):
                with self.assertRaises(ValueError):
                    wb_settings.set_slow_mode(d, bad)

            # Management apply_options returns 400 on invalid patch, 200 on valid patch
            fake_app = mock.Mock()
            fake_app.ACCOUNTS_DIR = d
            fake_app.runtime_settings_view.return_value = {}
            h = _StubHandler()
            reply = {}
            err = wb_management_settings.apply_options(
                fake_app, h, {"slow_mode": {"max_concurrent": 101}}, reply,
            )
            self.assertEqual(err, 400)
            reply2 = {}
            err2 = wb_management_settings.apply_options(
                fake_app, h, {"slow_mode": {"enabled": False, "max_concurrent": 6}}, reply2,
            )
            self.assertEqual(err2, 200)
            self.assertFalse(reply2["slow_mode"]["enabled"])
            self.assertEqual(reply2["slow_mode"]["max_concurrent"], 6)


class SlowModePoolTests(unittest.TestCase):
    def _make_acct(self, uid, realm="cn"):
        a = wb_accounts.Account({
            "uid": uid,
            "domain": "copilot.tencent.com" if realm == "cn" else "www.workbuddy.ai",
            "realm": realm,
            "accessToken": "tok-" + uid,
            "expiresAt": time.time() + 3600,
        })
        return a

    def test_account_pool_slow_mode_sticky_and_switch_on_limit(self):
        with tempfile.TemporaryDirectory(prefix="wb-slow-pool-") as d:
            pool = wb_accounts.AccountPool(d, log=lambda _m: None)
            a1 = self._make_acct("u1", "cn")
            a2 = self._make_acct("u2", "cn")
            pool.accounts = [a1, a2]

            # Always sticks to u1
            for _ in range(4):
                self.assertEqual(pool.pick_slow_mode(realm="cn").uid, "u1")

            # Simulate cooldown on u1 -> switches to u2
            a1.cooldown_until = time.time() + 120
            self.assertEqual(pool.pick_slow_mode(realm="cn").uid, "u2")
            self.assertEqual(pool.slow_active_uid("cn"), "u2")

            # Even after u1 recovers, remains locked on u2
            a1.cooldown_until = 0.0
            self.assertEqual(pool.pick_slow_mode(realm="cn").uid, "u2")

            # Excluding u2 rotates back to u1
            self.assertEqual(pool.pick_slow_mode(realm="cn", exclude={"u2"}).uid, "u1")

    def test_prefer_expiring_order_and_switch(self):
        with tempfile.TemporaryDirectory(prefix="wb-slow-exp-") as d:
            pool = wb_accounts.AccountPool(d, log=lambda _m: None)
            no_exp = self._make_acct("no-exp", "cn")
            later = self._make_acct("later", "cn")
            soonest = self._make_acct("soonest", "cn")
            no_exp.soonest_expiring_seconds = lambda: None
            later.soonest_expiring_seconds = lambda: 86400 * 5
            soonest.soonest_expiring_seconds = lambda: 1800
            pool.accounts = [no_exp, later, soonest]

            # Picks soonest expiring first and stays locked.
            self.assertEqual(pool.pick_slow_mode(realm="cn", prefer_expiring=True).uid, "soonest")
            self.assertEqual(pool.pick_slow_mode(realm="cn", prefer_expiring=True).uid, "soonest")
            # On cooldown -> switches to next soonest (later), not no-exp.
            soonest.cooldown_until = time.time() + 120
            self.assertEqual(pool.pick_slow_mode(realm="cn", prefer_expiring=True).uid, "later")
            # On cooldown of both expiring accounts -> falls back to no-exp.
            later.cooldown_until = time.time() + 120
            self.assertEqual(pool.pick_slow_mode(realm="cn", prefer_expiring=True).uid, "no-exp")

            # Raccoon credit_expire priority under slow mode.
            wb_settings.set_slow_mode(d, {
                "enabled": True,
                "realms": ["raccoon"],
                "max_concurrent": 1,
                "single_connection": True,
                "prefer_expiring": True,
            })
            rc = wb_raccoon.RaccoonPool(d, dict(wb_raccoon.DEFAULTS))
            r_no = wb_raccoon.RaccoonAccount({"uid": "r-no", "access_token": "t1", "expires_at": time.time() + 3600}, rc)
            r_late = wb_raccoon.RaccoonAccount({"uid": "r-late", "access_token": "t2", "expires_at": time.time() + 3600, "credit_expire": int(time.time()) + 86400 * 3, "credit_expire_points": 50}, rc)
            r_soon = wb_raccoon.RaccoonAccount({"uid": "r-soon", "access_token": "t3", "expires_at": time.time() + 3600, "credit_expire": int(time.time()) + 3600, "credit_expire_points": 20}, rc)
            for acc in (r_no, r_late, r_soon):
                acc.models = [{"id": "m1"}]
            rc.accounts = [r_no, r_late, r_soon]
            self.assertEqual(rc.pick("m1").uid, "r-soon")
            r_soon.cool_until = time.time() + 60
            self.assertEqual(rc.pick("m1").uid, "r-late")

    def test_codearts_and_raccoon_slow_mode(self):
        with tempfile.TemporaryDirectory(prefix="wb-slow-prov-") as d:
            wb_settings.set_slow_mode(d, {
                "enabled": True,
                "realms": ["codearts", "raccoon"],
                "max_concurrent": 1,
                "single_connection": True,
            })

            ca = wb_codearts.CodeArtsPool(d, dict(wb_codearts.DEFAULTS))
            c1 = wb_codearts.CodeArtsAccount({"user_id": "c1", "access_token": "t1", "expires_at": time.time() + 3600}, ca)
            c2 = wb_codearts.CodeArtsAccount({"user_id": "c2", "access_token": "t2", "expires_at": time.time() + 3600}, ca)
            c1.models = [{"id": "m1"}]
            c2.models = [{"id": "m1"}]
            c1.max_concurrent = 5
            c2.max_concurrent = 5
            ca.accounts = [c1, c2]

            p1 = ca.pick("m1")
            self.assertEqual(p1.uid, "c1")
            self.assertTrue(ca.acquire(p1))
            # While c1 is busy at cap 1, slow mode returns None (must NOT wake c2)
            self.assertIsNone(ca.pick("m1"))
            self.assertEqual(len(ca.busy_accounts()), 1)
            ca.release(p1)
            # Cooldown c1 -> switches to c2 and stays there
            c1.cool_until = time.time() + 60
            self.assertEqual(ca.pick("m1").uid, "c2")
            c1.cool_until = 0
            self.assertEqual(ca.pick("m1").uid, "c2")

            rc = wb_raccoon.RaccoonPool(d, dict(wb_raccoon.DEFAULTS))
            r1 = wb_raccoon.RaccoonAccount({"uid": "r1", "access_token": "t1", "expires_at": time.time() + 3600}, rc)
            r2 = wb_raccoon.RaccoonAccount({"uid": "r2", "access_token": "t2", "expires_at": time.time() + 3600}, rc)
            r1.models = [{"id": "m1"}]
            r2.models = [{"id": "m1"}]
            r1.max_concurrent = 5
            r2.max_concurrent = 5
            rc.accounts = [r1, r2]

            rp1 = rc.pick("m1")
            self.assertEqual(rp1.uid, "r1")
            self.assertTrue(rc.acquire(rp1))
            self.assertIsNone(rc.pick("m1"))
            self.assertEqual(len(rc.busy_accounts()), 1)
            rc.release(rp1)
            r1.cool_until = time.time() + 60
            self.assertEqual(rc.pick("m1").uid, "r2")
            r1.cool_until = 0
            self.assertEqual(rc.pick("m1").uid, "r2")

    def test_codearts_and_raccoon_custom_max_concurrent(self):
        with tempfile.TemporaryDirectory(prefix="wb-slow-custom-") as d:
            wb_settings.set_slow_mode(d, {
                "enabled": True,
                "realms": ["codearts", "raccoon"],
                "max_concurrent": 3,
                "single_connection": True,
            })

            ca = wb_codearts.CodeArtsPool(d, dict(wb_codearts.DEFAULTS))
            c1 = wb_codearts.CodeArtsAccount({"user_id": "c1", "access_token": "t1", "expires_at": time.time() + 3600}, ca)
            c2 = wb_codearts.CodeArtsAccount({"user_id": "c2", "access_token": "t2", "expires_at": time.time() + 3600}, ca)
            for acc in (c1, c2):
                acc.models = [{"id": "m1"}]
                acc.max_concurrent = 5
            ca.accounts = [c1, c2]

            for _ in range(3):
                picked = ca.pick("m1")
                self.assertEqual(picked.uid, "c1")
                self.assertTrue(ca.acquire(picked))
            self.assertIsNone(ca.pick("m1"))
            ca.release(c1)
            self.assertEqual(ca.pick("m1").uid, "c1")
            ca.release(c1)
            ca.release(c1)

            rc = wb_raccoon.RaccoonPool(d, dict(wb_raccoon.DEFAULTS))
            r1 = wb_raccoon.RaccoonAccount({"uid": "r1", "access_token": "t1", "expires_at": time.time() + 3600}, rc)
            r2 = wb_raccoon.RaccoonAccount({"uid": "r2", "access_token": "t2", "expires_at": time.time() + 3600}, rc)
            for acc in (r1, r2):
                acc.models = [{"id": "m1"}]
                acc.max_concurrent = 5
            rc.accounts = [r1, r2]

            for _ in range(3):
                picked = rc.pick("m1")
                self.assertEqual(picked.uid, "r1")
                self.assertTrue(rc.acquire(picked))
            self.assertIsNone(rc.pick("m1"))
            rc.release(r1)
            self.assertEqual(rc.pick("m1").uid, "r1")
            rc.release(r1)
            rc.release(r1)


class SlowModeSingleConnectionTests(unittest.TestCase):
    def test_upstream_pool_serializes_single_connection(self):
        active = {"cur": 0, "max": 0}
        lock = threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                with lock:
                    active["cur"] += 1
                    active["max"] = max(active["max"], active["cur"])
                time.sleep(0.08)
                body = b"ok"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(body)
                with lock:
                    active["cur"] -= 1

            def log_message(self, *_args):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = "http://127.0.0.1:%d/ping" % srv.server_port
            created_before = wb_upstream_pool._POOL.stats["created"]
            reused_before = wb_upstream_pool._POOL.stats["reused"]
            errs = []

            def worker():
                try:
                    req = urllib.request.Request(
                        url, headers={"Authorization": "Bearer slow-single-test"})
                    with wb_upstream_pool.urlopen(req, timeout=5, single_connection=True) as resp:
                        resp.read()
                except Exception as exc:
                    errs.append(exc)

            threads = [threading.Thread(target=worker) for _ in range(3)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(5)
            self.assertEqual(errs, [])
            self.assertEqual(active["max"], 1)
            self.assertEqual(wb_upstream_pool._POOL.stats["created"] - created_before, 1)
            self.assertGreaterEqual(wb_upstream_pool._POOL.stats["reused"] - reused_before, 2)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
