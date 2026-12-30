# -*- coding: utf-8 -*-
"""Regression tests for Bug #280 (AccountPool.all) and 12153 stop-loss circuit breaker."""
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND = os.path.join(ROOT, "backend")
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

import wb_accounts
import wb_http_core
import wb_management_accounts
import wb_proxy
import wb_scheduler


class AccountPoolAllTests(unittest.TestCase):
    def test_account_pool_all_returns_thread_safe_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool = wb_accounts.AccountPool(tmp)
            a1 = wb_accounts.Account({
                "uid": "u-1", "realm": "cn", "accessToken": "tok-1",
                "product": "workbuddy", "enabled": True,
            })
            a2 = wb_accounts.Account({
                "uid": "u-2", "realm": "cn", "accessToken": "tok-2",
                "product": "workbuddy", "enabled": True,
            })
            pool.add(a1)
            pool.add(a2)
            snap = pool.all()
            self.assertEqual([a.uid for a in snap], ["u-1", "u-2"])
            snap.pop()
            self.assertEqual(len(pool.all()), 2)

    def test_scheduler_session_heartbeats_uses_real_account_pool(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool = wb_accounts.AccountPool(tmp)
            acct = wb_accounts.Account({
                "uid": "u-hb-1", "realm": "cn", "accessToken": "tok-1",
                "product": "workbuddy", "enabled": True,
            })
            pool.add(acct)
            sched = wb_scheduler.Scheduler(pool)
            with mock.patch("wb_settings.session_heartbeat_config",
                            return_value={"enabled": True, "cn_only": True, "interval_seconds": 300}), \
                 mock.patch.object(acct, "send_session_heartbeat",
                                   return_value={"ok": True, "state": "active"}) as mocked:
                done = sched._run_session_heartbeats(time.time())
            self.assertEqual(done, 1)
            mocked.assert_called_once()

    def test_bulk_session_probe_uses_real_account_pool(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool = wb_accounts.AccountPool(tmp)
            acct = wb_accounts.Account({
                "uid": "u-probe-1", "realm": "cn", "accessToken": "tok-1",
                "product": "workbuddy", "enabled": True,
            })
            pool.add(acct)

            class _App:
                ACCOUNTS_DIR = tmp
                POOL = pool

            with mock.patch("wb_settings.session_heartbeat_config",
                            return_value={"enabled": True, "cn_only": True, "interval_seconds": 300}), \
                 mock.patch.object(acct, "send_session_heartbeat",
                                   return_value={"ok": True, "state": "active"}) as mocked:
                res = wb_management_accounts.accounts_session_probe(_App(), {"realm": "cn"})
            self.assertTrue(res["ok"])
            self.assertEqual(res["probed"], 1)
            mocked.assert_called_once()


class RevocationCircuitBreakerTests(unittest.TestCase):
    def setUp(self):
        wb_proxy.reset_session_revocation_state()
        self._old_min = wb_proxy.REVOCATION_BREAKER_MIN
        self._old_win = wb_proxy.REVOCATION_BREAKER_WINDOW
        self._old_hold = wb_proxy.REVOCATION_BREAKER_HOLD_SECONDS
        wb_proxy.REVOCATION_BREAKER_MIN = 2
        wb_proxy.REVOCATION_BREAKER_WINDOW = 60.0
        wb_proxy.REVOCATION_BREAKER_HOLD_SECONDS = 120.0

    def tearDown(self):
        wb_proxy.REVOCATION_BREAKER_MIN = self._old_min
        wb_proxy.REVOCATION_BREAKER_WINDOW = self._old_win
        wb_proxy.REVOCATION_BREAKER_HOLD_SECONDS = self._old_hold
        wb_proxy.reset_session_revocation_state()

    def test_egress_breaker_key_strips_credentials(self):
        self.assertEqual(wb_proxy.egress_breaker_key(""), "direct")
        self.assertEqual(wb_proxy.egress_breaker_key("   "), "direct")
        self.assertEqual(
            wb_proxy.egress_breaker_key("socks5h://user:secret@Proxy.Local:1080/path?x=1"),
            "socks5h://proxy.local:1080",
        )
        self.assertEqual(
            wb_proxy.egress_breaker_key("http://127.0.0.1:7890"),
            "http://127.0.0.1:7890",
        )

    def test_dedup_threshold_non_extending_and_egress_isolation(self):
        now = 1000.0
        # 1 account twice must NOT open breaker.
        self.assertEqual(wb_proxy.note_session_revocation("cn", "u1", "", now=now), 0.0)
        self.assertEqual(wb_proxy.note_session_revocation("cn", "u1", "", now=now + 5), 0.0)
        self.assertEqual(wb_proxy.session_revocation_hold_remaining("cn", "", now=now + 5), 0.0)

        # 2nd distinct account within window opens 120s hold.
        until = wb_proxy.note_session_revocation("cn", "u2", "", now=now + 10)
        self.assertAlmostEqual(until, now + 130.0)
        self.assertGreater(wb_proxy.session_revocation_hold_remaining("cn", "", now=now + 20), 100.0)

        # Non-extending while already held.
        until2 = wb_proxy.note_session_revocation("cn", "u3", "", now=now + 40)
        self.assertAlmostEqual(until2, until)

        # Different proxy egress and different realm stay unaffected.
        self.assertEqual(
            wb_proxy.session_revocation_hold_remaining("cn", "http://127.0.0.1:9000", now=now + 20),
            0.0,
        )
        self.assertEqual(wb_proxy.session_revocation_hold_remaining("intl", "", now=now + 20), 0.0)

        # Self-heal clears hold and hit window.
        wb_proxy.clear_session_revocation_hold("cn", "")
        self.assertEqual(wb_proxy.session_revocation_hold_remaining("cn", "", now=now + 25), 0.0)
        self.assertEqual(wb_proxy.note_session_revocation("cn", "u4", "", now=now + 25), 0.0)

    def test_window_expiry_and_disable(self):
        now = 2000.0
        wb_proxy.note_session_revocation("cn", "u1", "", now=now)
        self.assertEqual(wb_proxy.note_session_revocation("cn", "u2", "", now=now + 61), 0.0)
        wb_proxy.REVOCATION_BREAKER_HOLD_SECONDS = 0.0
        self.assertEqual(wb_proxy.note_session_revocation("cn", "u3", "", now=now + 62), 0.0)
        self.assertEqual(wb_proxy.session_revocation_hold_remaining("cn", "", now=now + 62), 0.0)

    def test_open_upstream_skips_held_egress_and_returns_503_when_all_held(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool = wb_accounts.AccountPool(tmp)
            a1 = wb_accounts.Account({
                "uid": "u-cn-1", "realm": "cn", "accessToken": "tok-1",
                "product": "workbuddy", "enabled": True, "expiresAt": time.time() + 3600,
            })
            a2 = wb_accounts.Account({
                "uid": "u-cn-2", "realm": "cn", "accessToken": "tok-2",
                "product": "workbuddy", "enabled": True, "expiresAt": time.time() + 3600,
            })
            pool.add(a1)
            pool.add(a2)
            # Trip the breaker for ("cn", "direct").
            wb_proxy.note_session_revocation("cn", "u-cn-1", "")
            wb_proxy.note_session_revocation("cn", "u-cn-2", "")

            calls = {"n": 0}

            def _fail_if_called(*args, **kwargs):
                calls["n"] += 1
                raise AssertionError("upstream must not be called while circuit is open")

            with mock.patch.object(wb_proxy, "POOL", pool), \
                 mock.patch.object(wb_proxy, "ACCOUNTS_DIR", tmp), \
                 mock.patch("wb_go_outbound.urlopen", side_effect=_fail_if_called):
                with self.assertRaises(wb_proxy.RateLimited) as ctx:
                    wb_proxy.open_upstream(
                        {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
                        target_realm="cn",
                    )
            self.assertEqual(calls["n"], 0)
            self.assertEqual(ctx.exception.status_code, 503)
            self.assertEqual(ctx.exception.error_code, "session_dead_circuit_open")
            self.assertEqual(ctx.exception.error_type, "server_error")
            self.assertIn("session_dead_circuit_open", ctx.exception.message)
            self.assertGreater(ctx.exception.wait, 0)

    def test_real_401_12153_two_account_trip_and_subsequent_request_return_503(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool = wb_accounts.AccountPool(tmp)
            for uid in ("u-cn-1", "u-cn-2"):
                pool.add(wb_accounts.Account({
                    "uid": uid, "realm": "cn", "accessToken": "tok-" + uid,
                    "product": "workbuddy", "enabled": True, "expiresAt": time.time() + 3600,
                }))
            calls = {"n": 0}

            def _revoked_401(*args, **kwargs):
                calls["n"] += 1
                raise urllib.error.HTTPError(
                    "https://copilot.tencent.com/v2/chat/completions",
                    401,
                    "Unauthorized",
                    {},
                    io.BytesIO(b'{"code":12153,"msg":"session has been revoked"}'),
                )

            with mock.patch.object(wb_proxy, "POOL", pool), \
                 mock.patch.object(wb_proxy, "ACCOUNTS_DIR", tmp), \
                 mock.patch.object(wb_accounts.Account, "refresh", return_value=False), \
                 mock.patch("wb_go_outbound.urlopen", side_effect=_revoked_401):
                with self.assertRaises(wb_proxy.RateLimited) as ctx1:
                    wb_proxy.open_upstream(
                        {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
                        target_realm="cn",
                    )
                self.assertEqual(calls["n"], 2)
                self.assertEqual(ctx1.exception.status_code, 503)
                self.assertEqual(ctx1.exception.error_code, "session_dead_circuit_open")

                # Subsequent request while both accounts are cooled MUST still raise 503 breaker, not RuntimeError.
                with self.assertRaises(wb_proxy.RateLimited) as ctx2:
                    wb_proxy.open_upstream(
                        {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
                        target_realm="cn",
                    )
                self.assertEqual(calls["n"], 2)
                self.assertEqual(ctx2.exception.status_code, 503)
                self.assertEqual(ctx2.exception.error_code, "session_dead_circuit_open")

    def test_partial_hold_with_busy_healthy_egress_returns_pool_busy(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool = wb_accounts.AccountPool(tmp)
            a_held = wb_accounts.Account({
                "uid": "u-held", "realm": "cn", "accessToken": "tok-1",
                "product": "workbuddy", "enabled": True, "expiresAt": time.time() + 3600,
            })
            a_busy = wb_accounts.Account({
                "uid": "u-busy", "realm": "cn", "accessToken": "tok-2",
                "product": "workbuddy", "enabled": True, "expiresAt": time.time() + 3600,
                "proxy": "http://127.0.0.1:9001",
            })
            pool.add(a_held)
            pool.add(a_busy)
            wb_proxy.note_session_revocation("cn", "x1", "")
            wb_proxy.note_session_revocation("cn", "x2", "")

            def _acquire(acct, track_unlimited=True):
                return False

            with mock.patch.object(wb_proxy, "POOL", pool), \
                 mock.patch.object(wb_proxy, "ACCOUNTS_DIR", tmp), \
                 mock.patch.object(wb_proxy, "account_slot_acquire", side_effect=_acquire), \
                 mock.patch("wb_settings.account_max_concurrent", return_value=1), \
                 mock.patch("wb_go_outbound.urlopen", side_effect=AssertionError("must not call upstream")):
                with self.assertRaises(wb_proxy.RateLimited) as ctx:
                    wb_proxy.open_upstream(
                        {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
                        target_realm="cn",
                    )
            self.assertEqual(ctx.exception.status_code, 429)
            self.assertEqual(ctx.exception.error_code, "pool_busy")
            self.assertEqual(ctx.exception.wait, 5)

    def test_pinned_and_refresh_uid_respect_revocation_breaker(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool = wb_accounts.AccountPool(tmp)
            a_held = wb_accounts.Account({
                "uid": "u-pin-held", "realm": "cn", "accessToken": "tok-1",
                "product": "workbuddy", "enabled": True, "expiresAt": time.time() + 3600,
            })
            a_other = wb_accounts.Account({
                "uid": "u-other-ok", "realm": "cn", "accessToken": "tok-2",
                "product": "workbuddy", "enabled": True, "expiresAt": time.time() + 3600,
                "proxy": "http://127.0.0.1:9002",
            })
            pool.add(a_held)
            pool.add(a_other)
            wb_proxy.note_session_revocation("cn", "h1", "")
            wb_proxy.note_session_revocation("cn", "h2", "")

            with mock.patch.object(wb_proxy, "POOL", pool), \
                 mock.patch.object(wb_proxy, "ACCOUNTS_DIR", tmp), \
                 mock.patch("wb_go_outbound.urlopen", side_effect=AssertionError("pinned must not call upstream")):
                with self.assertRaises(wb_proxy.RateLimited) as ctx:
                    wb_proxy.open_upstream(
                        {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
                        target_realm="cn",
                        pin_account=a_held,
                    )
            self.assertEqual(ctx.exception.status_code, 503)
            self.assertEqual(ctx.exception.error_code, "session_dead_circuit_open")

        # refresh_uid: trip breaker for direct egress during refresh; retry must fail over to a_other.
        wb_proxy.reset_session_revocation_state()
        with tempfile.TemporaryDirectory() as tmp:
            pool = wb_accounts.AccountPool(tmp)
            a_ref = wb_accounts.Account({
                "uid": "u-ref-1", "realm": "cn", "accessToken": "tok-ref",
                "product": "workbuddy", "enabled": True, "expiresAt": time.time() + 3600,
            })
            a_alt = wb_accounts.Account({
                "uid": "u-alt-2", "realm": "cn", "accessToken": "tok-alt",
                "product": "workbuddy", "enabled": True, "expiresAt": time.time() + 3600,
                "proxy": "http://127.0.0.1:9003",
            })
            pool.add(a_ref)
            pool.add(a_alt)
            used_proxies = []

            class _Resp(io.BytesIO):
                status = 200
                headers = {}

            def _fake_open(req, *args, **kwargs):
                proxy = kwargs.get("proxy", "")
                used_proxies.append(proxy)
                if not proxy:
                    raise urllib.error.HTTPError(
                        req.full_url, 401, "Unauthorized", {}, io.BytesIO(b'{"msg":"expired"}')
                    )
                return _Resp(b'{"id":"ok","choices":[{"message":{"content":"hi"}}]}')

            def _refresh_and_trip():
                wb_proxy.note_session_revocation("cn", "other-1", "")
                wb_proxy.note_session_revocation("cn", "other-2", "")
                return True

            with mock.patch.object(wb_proxy, "POOL", pool), \
                 mock.patch.object(wb_proxy, "ACCOUNTS_DIR", tmp), \
                 mock.patch.object(a_ref, "refresh", side_effect=_refresh_and_trip), \
                 mock.patch("wb_go_outbound.urlopen", side_effect=_fake_open):
                resp, acct, _model = wb_proxy.open_upstream(
                    {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
                    target_realm="cn",
                )
                try:
                    self.assertEqual(acct.uid, "u-alt-2")
                finally:
                    wb_proxy.account_slot_release(acct)
                    resp.close()
            self.assertEqual(used_proxies, ["", "http://127.0.0.1:9003"])

    def test_http_rate_limited_and_anthropic_emit_503_and_default_429(self):
        class _DummyHandler(wb_http_core.HttpTransport):
            def __init__(self):
                self.path = "/v1/chat/completions"
                self.status = None
                self.headers = []
                self.wfile = io.BytesIO()
                self._capture = None

            def _handle_expect_continue(self):
                pass

            def _discard_body(self):
                pass

            def send_response(self, code):
                self.status = code

            def send_header(self, k, v):
                self.headers.append((k, v))

            def end_headers(self):
                pass

        # OpenAI 503
        h503 = _DummyHandler()
        exc503 = wb_proxy.RateLimited(
            None, "session_dead_circuit_open", wait=120,
            message="paused", reset_at=time.time() + 120,
            error_code="session_dead_circuit_open",
            status_code=503, error_type="server_error",
        )
        h503._rate_limited(exc503)
        self.assertEqual(h503.status, 503)
        self.assertIn(("Retry-After", "120"), h503.headers)
        body503 = json.loads(h503.wfile.getvalue().decode("utf-8"))
        self.assertEqual(body503["error"]["type"], "server_error")
        self.assertEqual(body503["error"]["code"], "session_dead_circuit_open")

        # Anthropic 503
        ha503 = _DummyHandler()
        ha503._anthropic_rate_limited(exc503)
        self.assertEqual(ha503.status, 503)
        self.assertIn(("Retry-After", "120"), ha503.headers)
        abody503 = json.loads(ha503.wfile.getvalue().decode("utf-8"))
        self.assertEqual(abody503["error"]["type"], "api_error")

        # Default 429 unchanged
        h429 = _DummyHandler()
        exc429 = wb_proxy.RateLimited(None, "too fast", wait=30, message="rate limited")
        h429._rate_limited(exc429)
        self.assertEqual(h429.status, 429)
        body429 = json.loads(h429.wfile.getvalue().decode("utf-8"))
        self.assertEqual(body429["error"]["type"], "rate_limit_error")


if __name__ == "__main__":
    unittest.main(verbosity=2)
