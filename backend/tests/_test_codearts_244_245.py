"""Regression tests for CodeArts issues #244 and #245."""

import os
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND = os.path.join(ROOT, "backend")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

import wb_codearts
import wb_classic_providers
import wb_http_core


class CodeArts244RefreshExpiryTests(unittest.TestCase):
    def _dummy_auth(self):
        return {
            "client_id": "test-client",
            "code_verifier": "verifier",
            "refresh_token": "rt-old",
        }

    def test_auth_error_recognizes_refresh_code_expired_and_invalid_refresh_token(self):
        for msg in (
            "Refresh code has expired",
            "Invalid refresh token",
            "invalid_refresh_token",
            "refresh_token expired",
        ):
            with self.subTest(msg=msg):
                with mock.patch.object(wb_codearts.crypto, "keypair_from_jwk", return_value=(None, None)), \
                     mock.patch.object(wb_codearts, "request_token",
                                       side_effect=wb_codearts.CodeArtsAuthError(msg, status=401)):
                    with self.assertRaises(wb_codearts.CodeArtsAuthError) as ctx:
                        wb_codearts.refresh_token_for(self._dummy_auth())
                    self.assertIn("refresh_token 已失效或被拒", str(ctx.exception))

    def test_bad_request_recognizes_refresh_code_expired_and_invalid_refresh_token(self):
        for msg in ("refresh code has expired", "invalid refresh token"):
            with self.subTest(msg=msg):
                with mock.patch.object(wb_codearts.crypto, "keypair_from_jwk", return_value=(None, None)), \
                     mock.patch.object(wb_codearts, "request_token",
                                       side_effect=wb_codearts.CodeArtsBadRequest(msg, status=400)):
                    with self.assertRaises(wb_codearts.CodeArtsAuthError) as ctx:
                        wb_codearts.refresh_token_for(self._dummy_auth())
                    self.assertIn("refresh_token 已失效或被拒", str(ctx.exception))


class CodeArts245CreditBackoffTests(unittest.TestCase):
    def _make_pool(self, count=1, credit_cooldown=600.0):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = dict(wb_codearts.DEFAULTS)
        cfg["credit_cooldown_seconds"] = credit_cooldown
        pool = wb_codearts.CodeArtsPool(tmp.name, cfg)
        for i in range(count):
            acct = wb_codearts.CodeArtsAccount({
                "user_id": f"uid-{i}",
                "user_name": f"acct-{i}",
                "cloud_dragon_token": f"tok-{i}",
                "expires_at": time.time() + 3600,
            }, pool)
            pool.accounts.append(acct)
        return pool, tmp.name

    def test_credit_exhausted_escalates_and_resets_on_success(self):
        pool, accounts_dir = self._make_pool(count=1, credit_cooldown=600.0)
        acct = pool.accounts[0]
        cfg = {"enabled": True, "accounts_dir": accounts_dir}
        expected_delays = [600.0, 1200.0, 2400.0, 3600.0]
        with mock.patch.object(wb_codearts, "pool_for", return_value=pool), \
             mock.patch.object(wb_codearts, "_ensure_token"), \
             mock.patch.object(wb_codearts, "ensure_models"), \
             mock.patch.object(wb_codearts, "_client_chat",
                               side_effect=wb_codearts.CodeArtsUpstreamError(
                                   "积分已耗尽", status=429, code="CREDIT_EXHAUSTED")):
            for step, expected in enumerate(expected_delays, start=1):
                acct.cool_until = 0.0
                before = time.time()
                with self.assertRaises(wb_codearts.CodeArtsUpstreamError) as ctx:
                    wb_codearts.open_chat(cfg, {"model": "glm-5.2"})
                self.assertEqual(ctx.exception.status, 429)
                self.assertEqual(ctx.exception.code, "CREDIT_EXHAUSTED")
                self.assertIsNotNone(ctx.exception.reset_at)
                delay = acct.cool_until - before
                self.assertGreaterEqual(delay, expected - 5.0, f"step {step}")
                self.assertLessEqual(delay, expected + 5.0, f"step {step}")

        pool.note_success(acct)
        self.assertEqual(acct.credit_exhausted_streak, 0)
        self.assertEqual(acct.cool_until, 0)

    def test_credit_exhausted_probe_cap_and_all_cooled_returns_429_reset_at(self):
        pool, accounts_dir = self._make_pool(count=6, credit_cooldown=600.0)
        cfg = {"enabled": True, "accounts_dir": accounts_dir}
        calls = []

        def fake_chat(acct, body, session_key):
            calls.append(acct.uid)
            raise wb_codearts.CodeArtsUpstreamError(
                "积分已耗尽", status=429, code="CREDIT_EXHAUSTED")

        with mock.patch.object(wb_codearts, "pool_for", return_value=pool), \
             mock.patch.object(wb_codearts, "_ensure_token"), \
             mock.patch.object(wb_codearts, "ensure_models"), \
             mock.patch.object(wb_codearts, "_client_chat", side_effect=fake_chat):
            with self.assertRaises(wb_codearts.CodeArtsUpstreamError) as ctx:
                wb_codearts.open_chat(cfg, {"model": "glm-5.2"})
        self.assertEqual(len(calls), 4)
        self.assertEqual(ctx.exception.status, 429)
        self.assertIsNotNone(ctx.exception.reset_at)

        # Now cool all remaining accounts for credit exhaustion -> fast 429 with reset_at.
        soon = time.time() + 180.0
        for acct in pool.accounts:
            acct.cool_until = soon
            acct.last_error = "积分已耗尽"
        with mock.patch.object(wb_codearts, "pool_for", return_value=pool):
            with self.assertRaises(wb_codearts.CodeArtsUpstreamError) as ctx2:
                wb_codearts.open_chat(cfg, {"model": "glm-5.2"})
        self.assertEqual(ctx2.exception.status, 429)
        self.assertEqual(ctx2.exception.code, "CREDIT_EXHAUSTED")
        self.assertAlmostEqual(ctx2.exception.reset_at, soon, delta=2.0)

    def test_codearts_error_and_http_core_emit_retry_after(self):
        future = int(time.time()) + 300
        captured = {}

        class FakeApp:
            def record_error(self, *args, **kwargs):
                pass
            def gateway_hint(self, code, msg):
                return ""
            def _usable_reset_epoch(self, val):
                return int(val) if val else None
            def parse_rate_limit_reset(self, msg):
                return None
            def rate_limit_reset_note(self, epoch):
                return f" (resets at {epoch})"
            def rate_limit_headers(self, epoch):
                return [("X-RateLimit-Reset", str(epoch))]

        class DummyHandler(wb_classic_providers.ProviderRoutes, wb_http_core.HttpTransport):
            def _key_id(self):
                return "k1"
            def _handle_expect_continue(self):
                pass
            def _discard_body(self):
                pass
            def _json(self, code, obj):
                captured["code"] = code
                captured["obj"] = obj
                captured["headers"] = dict(self._json_extra_headers or [])

        old_prov_app = wb_classic_providers.app if hasattr(wb_classic_providers, "app") else None
        old_core_app = wb_http_core.app if hasattr(wb_http_core, "app") else None
        fake = FakeApp()
        wb_classic_providers.initialize(fake)
        wb_http_core.initialize(fake)
        try:
            handler = DummyHandler()
            exc = wb_codearts.CodeArtsUpstreamError(
                "积分已耗尽", status=429, code="CREDIT_EXHAUSTED", reset_at=future)
            handler._codearts_error("glm-5.2", exc, time.time(), "codearts")
        finally:
            wb_classic_providers.initialize(old_prov_app)
            wb_http_core.initialize(old_core_app)

        self.assertEqual(captured["code"], 429)
        self.assertEqual(captured["obj"]["error"]["reset_at"], future)
        self.assertIn("Retry-After", captured["headers"])
        retry_after = int(captured["headers"]["Retry-After"])
        self.assertGreaterEqual(retry_after, 1)
        self.assertLessEqual(retry_after, 305)

    def test_tm1041_not_credit_exhausted_and_streak_resets(self):
        self.assertFalse(wb_codearts._is_credit_exhausted_message("TM.00001041 并发会话"))
        self.assertTrue(wb_codearts._is_credit_exhausted_message("TM.00001050 积分已耗尽"))

        pool, _ = self._make_pool(count=1, credit_cooldown=600.0)
        acct = pool.accounts[0]
        acct.credit_exhausted_streak = 4
        acct.cool_until = time.time() + 600
        acct.last_error = "积分已耗尽"
        # update_auth during active cooldown must preserve last_error
        acct.update_auth({"cloud_dragon_token": "tok-new", "expires_at": time.time() + 7200})
        self.assertEqual(acct.last_error, "积分已耗尽")
        pool.clear_cooldown(acct.uid)
        self.assertEqual(acct.credit_exhausted_streak, 0)
        acct.credit_exhausted_streak = 3
        pool.enable(acct.uid)
        self.assertEqual(acct.credit_exhausted_streak, 0)
        acct.credit_exhausted_streak = 3
        pool.note_error(acct, "other error", soft=True, cooldown=60.0)
        self.assertEqual(acct.credit_exhausted_streak, 0)

    def test_open_chat_all_cooled_respects_allowed_accounts(self):
        pool, accounts_dir = self._make_pool(count=2, credit_cooldown=600.0)
        cfg = {"enabled": True, "accounts_dir": accounts_dir}
        soon = time.time() + 300.0
        pool.accounts[0].cool_until = soon
        pool.accounts[0].last_error = "积分已耗尽"
        pool.accounts[0].credit_exhausted_streak = 1
        # Account 1 is cooled for a non-credit reason and excluded by allowed_accounts
        pool.accounts[1].cool_until = soon
        pool.accounts[1].last_error = "rate limit"
        with mock.patch.object(wb_codearts, "pool_for", return_value=pool):
            with self.assertRaises(wb_codearts.CodeArtsUpstreamError) as ctx:
                wb_codearts.open_chat(cfg, {"model": "glm-5.2"}, allowed_accounts={pool.accounts[0].uid})
        self.assertEqual(ctx.exception.status, 429)
        self.assertEqual(ctx.exception.code, "CREDIT_EXHAUSTED")
        self.assertNotIn("acct-1", str(ctx.exception))

    def test_anthropic_codearts_429_emits_reset_at_and_retry_after(self):
        future = int(time.time()) + 240
        captured = {}

        class FakeApp:
            def record_error(self, *args, **kwargs):
                pass
            def _usable_reset_epoch(self, val):
                return int(val) if val else None
            def parse_rate_limit_reset(self, msg):
                return None
            def rate_limit_reset_note(self, epoch):
                return f" (resets at {epoch})"
            def rate_limit_headers(self, epoch):
                return [("X-RateLimit-Reset", str(epoch))]
            def anthropic_error_obj(self, code, message, err_type=None):
                return {"type": "error", "error": {"type": err_type, "message": message}}

        class DummyHandler(wb_classic_providers.ProviderRoutes, wb_http_core.HttpTransport):
            def _key_id(self):
                return "k1"
            def _handle_expect_continue(self):
                pass
            def _discard_body(self):
                pass
            def _json(self, code, obj):
                captured["code"] = code
                captured["obj"] = obj
                captured["headers"] = dict(self._json_extra_headers or [])

        old_prov_app = wb_classic_providers.app if hasattr(wb_classic_providers, "app") else None
        old_core_app = wb_http_core.app if hasattr(wb_http_core, "app") else None
        fake = FakeApp()
        wb_classic_providers.initialize(fake)
        wb_http_core.initialize(fake)
        try:
            handler = DummyHandler()
            exc = wb_codearts.CodeArtsUpstreamError(
                "积分已耗尽", status=429, code="CREDIT_EXHAUSTED", reset_at=future)
            handler._codearts_anthropic_error("glm-5.2", exc, time.time(), "codearts")
        finally:
            wb_classic_providers.initialize(old_prov_app)
            wb_http_core.initialize(old_core_app)

        self.assertEqual(captured["code"], 429)
        self.assertIn("Retry-After", captured["headers"])
        self.assertIn("X-RateLimit-Reset", captured["headers"])


if __name__ == "__main__":
    unittest.main()
