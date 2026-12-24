# -*- coding: utf-8 -*-
"""Regression tests for Batch 4 provider P1 fixes.

1. CodeArts re-login clears needs_relogin/auth_err_count while preserving
   manual_disabled state.
2. CodeArts preflight errors release the pool slot exactly once (owned by
   open_chat), including concurrency retries.
3. CodeArts open_chat does not exclude a healthy account when acquire() loses
   a race between pick() and acquire().
4. Raccoon keepalive reports failures instead of always ok=True and uses the
   same structured failure summary as CodeArts.
5. Raccoon risk-control codes (200108/200109) survive HTTP error bodies and
   first SSE frames into note_rate_limit / account-wide cooldown.
6. Management /catalog/test-models unpacks the 3-tuple returned by CodeArts
   and Raccoon open_chat.
"""
import datetime
import email
import io
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "backend"))

from _isolated_dirs import isolated_data_dirs

_TMP = isolated_data_dirs("wb-p1-providers-")

import wb_codearts as C
import wb_proxy as P
import wb_raccoon as R
import wb_scheduler
from _fake_raccoon import make_jwt


def _expiration_iso(seconds=7200):
    now = datetime.datetime.now(datetime.timezone.utc)
    return (now + datetime.timedelta(seconds=seconds)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ")


class FakeResp(object):
    def __init__(self, lines, content_type="text/event-stream"):
        self._lines = list(lines)
        self.closed = False
        self.status = 200
        self.headers = {"Content-Type": content_type}

    def readline(self):
        return self._lines.pop(0) if self._lines else b""

    def close(self):
        self.closed = True
        self._lines = []


class _HeldStream(object):
    def __init__(self, acct, pool):
        self.acct = acct
        self.pool = pool
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.pool.release(self.acct)


class CodeArtsProviderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="wb-p1-codearts-")
        self.accounts_dir = os.path.join(self.tmp.name, "accounts")
        os.makedirs(self.accounts_dir, exist_ok=True)
        C.invalidate_pool(self.accounts_dir)
        self.cfg = dict(C.DEFAULTS, enabled=True, accounts_dir=self.accounts_dir,
                        max_concurrent=1, busy_wait_seconds=0.3)
        self.pool = C.CodeArtsPool(self.accounts_dir, self.cfg)
        self.acct = self.pool.add(self._codearts_auth("u-p1", "tok-old"))

    def tearDown(self):
        C.invalidate_pool(self.accounts_dir)
        self.tmp.cleanup()

    def _codearts_auth(self, uid, token):
        return {
            "user_id": uid,
            "user_name": uid,
            "domain_id": "d1",
            "cloud_dragon_token": token,
            "access_key_id": "AK",
            "secret_access_key": "SK",
            "expiration": _expiration_iso(7200),
            "refresh_token": "rt-" + uid,
        }

    def _open_chat_patches(self, open_request):
        return [
            mock.patch.object(C, "pool_for", return_value=self.pool),
            mock.patch.object(C, "_ensure_token", return_value=False),
            mock.patch.object(C, "ensure_models", return_value=[]),
            mock.patch.object(C, "_canonical_model", side_effect=lambda acct, m: m),
            mock.patch.object(C, "_fit_context_window", return_value=None),
            mock.patch.object(C, "_signed_headers", return_value={}),
            mock.patch.object(C.CodeArtsStream, "take_credit_baseline", return_value=None),
            mock.patch.object(C.time, "sleep", return_value=None),
            mock.patch.object(C, "_open_request", open_request),
        ]

    def test_relogin_clears_needs_relogin_and_auth_count(self):
        self.acct.needs_relogin = True
        self.acct.auth_err_count = 3
        self.acct.last_error = "refresh token rejected"
        same = self.pool.add(self._codearts_auth("u-p1", "tok-new"))
        self.assertIs(same, self.acct)
        self.assertFalse(self.acct.needs_relogin)
        self.assertEqual(self.acct.auth_err_count, 0)
        self.assertFalse(self.acct.disabled)

        self.pool.disable("u-p1", "manual")
        self.acct.needs_relogin = True
        self.acct.auth_err_count = 2
        same = self.pool.add(self._codearts_auth("u-p1", "tok-newer"))
        self.assertIs(same, self.acct)
        self.assertFalse(self.acct.needs_relogin)
        self.assertEqual(self.acct.auth_err_count, 0)
        self.assertTrue(self.acct.disabled)
        self.assertTrue(self.acct.manual_disabled)
        self.assertEqual(self.acct.disabled_reason, "manual")

    def test_preflight_concurrency_retry_keeps_slot_until_stream_close(self):
        resp_bad = FakeResp([
            b'data: {"error_code":"500","error_msg":"\xe5\xb9\xb6\xe5\x8f\x91\xe4\xbc\x9a\xe8\xaf\x9d\xe6\x95\xb0\xe5\xb7\xb2\xe8\xbe\xbe\xe4\xb8\x8a\xe9\x99\x90"}\n\n',
        ])
        resp_ok = FakeResp([
            b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n',
            b"data: [DONE]\n\n",
        ])
        responses = [resp_bad, resp_ok]
        release_calls = []
        real_release = self.pool.release

        def release_spy(acct):
            release_calls.append(acct.uid)
            return real_release(acct)

        self.pool.release = release_spy
        patches = self._open_chat_patches(lambda req, timeout, proxy: responses.pop(0))
        with self._enter(patches):
            stream, used_acct, used_model = C.open_chat(
                self.cfg, {"model": "GLM-5.2",
                           "messages": [{"role": "user", "content": "hi"}]})
            self.assertIs(used_acct, self.acct)
            self.assertEqual(used_model, "GLM-5.2")
            self.assertTrue(resp_bad.closed)
            self.assertEqual(self.acct.active_concurrent, 1,
                             "slot must remain held across preflight retry")
            self.assertEqual(release_calls, [])
            stream.close()
        self.assertTrue(resp_ok.closed)
        self.assertEqual(self.acct.active_concurrent, 0)
        self.assertEqual(release_calls, ["u-p1"])

    def test_preflight_error_releases_slot_exactly_once(self):
        resp_bad = FakeResp([
            b'data: {"error_code":"500","error_msg":"boom"}\n\n',
        ])
        release_calls = []
        real_release = self.pool.release

        def release_spy(acct):
            release_calls.append(acct.uid)
            return real_release(acct)

        self.pool.release = release_spy
        patches = self._open_chat_patches(lambda req, timeout, proxy: resp_bad)
        with self._enter(patches):
            with self.assertRaises(C.CodeArtsUpstreamError):
                C.open_chat(self.cfg, {"model": "GLM-5.2",
                                       "messages": [{"role": "user", "content": "hi"}]})
        self.assertTrue(resp_bad.closed)
        self.assertEqual(self.acct.active_concurrent, 0)
        self.assertEqual(release_calls, ["u-p1"])

    def test_acquire_race_does_not_exclude_healthy_account(self):
        real_acquire = self.pool.acquire
        calls = {"n": 0}

        def flaky_acquire(acct):
            calls["n"] += 1
            if calls["n"] == 1:
                return False
            return real_acquire(acct)

        def fake_client_chat(acct, body, session_key):
            return _HeldStream(acct, self.pool), body.get("model") or "GLM-5.2"

        with mock.patch.object(C, "pool_for", return_value=self.pool), \
                mock.patch.object(C, "_ensure_token", return_value=False), \
                mock.patch.object(C, "ensure_models", return_value=[]), \
                mock.patch.object(C, "_client_chat", side_effect=fake_client_chat), \
                mock.patch.object(self.pool, "acquire", side_effect=flaky_acquire):
            stream, acct, model = C.open_chat(
                self.cfg, {"model": "GLM-5.2",
                           "messages": [{"role": "user", "content": "hi"}]})
            self.assertIs(acct, self.acct)
            self.assertGreaterEqual(calls["n"], 2)
            self.assertEqual(self.acct.active_concurrent, 1)
            stream.close()
        self.assertEqual(self.acct.active_concurrent, 0)

    def _enter(self, patches):
        class _Stack(object):
            def __enter__(self_inner):
                self_inner.managers = [p.__enter__() for p in patches]
                return self_inner

            def __exit__(self_inner, *exc):
                for p in reversed(patches):
                    p.__exit__(*exc)
                return False
        return _Stack()


class RaccoonProviderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="wb-p1-raccoon-")
        self.accounts_dir = os.path.join(self.tmp.name, "accounts")
        os.makedirs(self.accounts_dir, exist_ok=True)
        R.invalidate_pool(self.accounts_dir)
        self.cfg = R.save_config(self.accounts_dir, {
            "enabled": True, "credits_auto_claim": False})

    def tearDown(self):
        R.invalidate_pool(self.accounts_dir)
        self.tmp.cleanup()

    def _import_account(self, uid="rc-p1", exp_offset=7200):
        R.import_credentials(self.cfg, {"input": json.dumps({
            "uid": uid,
            "access_token": make_jwt(uid, exp_offset=exp_offset),
            "refresh_token": "rt-" + uid,
        })})
        pool = R.pool_for(self.accounts_dir, trigger_auto=False)
        return pool, pool.get(uid)

    def test_keepalive_reports_failures_and_uncertain_states(self):
        def mk(uid, label):
            acct = mock.Mock()
            acct.uid = uid
            acct.nickname = label
            acct.disabled = False
            acct.tasks_enabled = True
            acct.cool_until = 0.0
            acct.session_capped.return_value = False
            acct.can_refresh.return_value = True
            acct.needs_refresh.return_value = False
            return acct

        ok = mk("rc-ok", "acct-ok")
        bad_auth = mk("rc-auth", "acct-auth")
        bad_net = mk("rc-net", "acct-net")
        bad_502 = mk("rc-502", "acct-502")
        pool = mock.Mock()
        pool.accounts = [ok, bad_auth, bad_net, bad_502]

        def fake_ensure(acct, config, force=False):
            if acct.uid == "rc-ok":
                return True
            if acct.uid == "rc-auth":
                raise R.RaccoonAuthError("invalid refresh token", status=401)
            if acct.uid == "rc-net":
                raise R.RaccoonUnavailable("connection reset")
            raise R.RaccoonServerError("HTTP 502", status=502)

        with mock.patch.object(R, "pool_for", return_value=pool), \
                mock.patch.object(R, "_ensure_token", side_effect=fake_ensure), \
                mock.patch.object(R, "invalidate_overview", return_value=None):
            res = R.keepalive(self.cfg)
        self.assertFalse(res["ok"])
        self.assertEqual(res["refreshed"], 1)
        self.assertEqual(res["failed"], 3)
        self.assertEqual(res["auth_rejected"], 1)
        self.assertEqual(res["uncertain"], 2)
        self.assertEqual(len(res["errors"]), 3)
        self.assertIn("失败 3 个", res["message"])
        self.assertIn("拒签需重登 1 个", res["message"])
        self.assertIn("不确定 2 个", res["message"])
        self.assertIn("首个错误", res["message"])

    def test_scheduler_logs_raccoon_keepalive_failure(self):
        logs = []
        pool = mock.Mock()
        pool.dir = self.accounts_dir
        sched = wb_scheduler.Scheduler(pool)
        sched.log = logs.append
        fake = {"ok": False, "refreshed": 0, "failed": 1,
                "message": "已检查 1 个账号，续期 0 个，失败 1 个"}
        with mock.patch.object(R, "load_config", return_value={"enabled": True}), \
                mock.patch.object(R, "keepalive", return_value=fake):
            refreshed = sched._run_raccoon_keepalive(True)
        self.assertEqual(refreshed, 0)
        self.assertTrue(any("小浣熊自动保活异常" in line and "失败 1 个" in line
                            for line in logs), logs)

    def test_risk_control_classification_precedes_session_dead(self):
        self.assertEqual(
            R._classify_error(403, '{"code":200109,"message":"检测到异常调用"}'),
            "soft_rate")
        self.assertEqual(
            R._classify_error(403, '{"error":{"code":"200108"}}'),
            "soft_rate")
        self.assertEqual(
            R._classify_error(403, '{"code":200009,"message":"token expired"}'),
            "session_dead")
        self.assertEqual(
            R._classify_stream_text('{"code":200108,"message":"limited"}'),
            "soft_rate")

    def test_note_rate_limit_accepts_code_argument(self):
        pool, acct = self._import_account("rc-risk-code")
        acct.cool_until = 0.0
        delay = pool.note_rate_limit(acct, "limited", model=R.DEFAULT_MODEL,
                                     code="200109")
        self.assertGreaterEqual(delay, 4 * 3600)
        self.assertGreaterEqual(acct.cool_until, time.time() + 4 * 3600 - 5)
        self.assertIn("200109", acct.last_error)

    def test_http_429_risk_code_reaches_open_chat_cooldown(self):
        pool, acct = self._import_account("rc-risk-http")
        acct.cool_until = 0.0
        err = urllib.error.HTTPError(
            "https://fixture.invalid/chat/completions", 429, "Too Many Requests", {},
            io.BytesIO(b'{"code":200109,"message":"limited"}'))
        with mock.patch.object(R, "_open_request", side_effect=err):
            with self.assertRaises(R.RaccoonUpstreamError) as caught:
                R._client_chat_once(
                    acct, {"model": R.DEFAULT_MODEL, "messages": []},
                    self.cfg, R.DEFAULT_MODEL)
        self.assertEqual(caught.exception.status, 429)
        self.assertEqual(caught.exception.code, "200109")

        def fake_chat_once(acct, body, cfg, model, turn_title=""):
            raise R.RaccoonUpstreamError("limited", status=429, code="200109")

        with mock.patch.object(R, "pool_for", return_value=pool), \
                mock.patch.object(R, "_ensure_token", return_value=False), \
                mock.patch.object(R, "_client_chat_once", side_effect=fake_chat_once), \
                mock.patch.object(R, "invalidate_overview", return_value=None):
            with self.assertRaises(R.RaccoonUpstreamError):
                R.open_chat(self.cfg, {
                    "model": R.DEFAULT_MODEL,
                    "messages": [{"role": "user", "content": "hi"}],
                })
        self.assertGreaterEqual(acct.cool_until, time.time() + 4 * 3600 - 60)
        self.assertIn("200109", acct.last_error)
        self.assertEqual(acct.active_concurrent, 0)

    def test_first_sse_frame_risk_code_reaches_open_chat_cooldown(self):
        pool, acct = self._import_account("rc-risk-sse")
        acct.cool_until = 0.0
        resp = FakeResp([b'data: {"code":200108,"message":"limited"}\n\n'])
        with mock.patch.object(R, "_open_request", return_value=resp):
            with self.assertRaises(R.RaccoonUpstreamError) as caught:
                R._client_chat_once(
                    acct, {"model": R.DEFAULT_MODEL, "messages": []},
                    self.cfg, R.DEFAULT_MODEL)
        self.assertEqual(caught.exception.status, 429)
        self.assertEqual(caught.exception.code, "200108")
        self.assertTrue(resp.closed)

        def fake_chat_once(acct, body, cfg, model, turn_title=""):
            raise R.RaccoonUpstreamError("limited", status=429, code="200108")

        with mock.patch.object(R, "pool_for", return_value=pool), \
                mock.patch.object(R, "_ensure_token", return_value=False), \
                mock.patch.object(R, "_client_chat_once", side_effect=fake_chat_once), \
                mock.patch.object(R, "invalidate_overview", return_value=None):
            with self.assertRaises(R.RaccoonUpstreamError):
                R.open_chat(self.cfg, {
                    "model": R.DEFAULT_MODEL,
                    "messages": [{"role": "user", "content": "hi"}],
                })
        self.assertGreaterEqual(acct.cool_until, time.time() + 12 * 3600 - 60)
        self.assertIn("200108", acct.last_error)


class DispatchRequest(P.Handler):
    def __init__(self, path, headers=None, command="POST", body=b""):
        self.path = path
        self.command = command
        self.request_version = "HTTP/1.1"
        self.close_connection = True
        raw = "".join("%s: %s\r\n" % item for item in (headers or {}).items())
        self.headers = email.message_from_string(raw)
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.status = None
        self.client_address = ("127.0.0.1", 0)

    def send_response(self, code, message=None):
        self.status = code

    def send_header(self, key, value):
        pass

    def end_headers(self):
        pass

    def log_message(self, fmt, *args):
        pass

    def dispatch(self):
        getattr(self, "do_" + self.command)()
        raw = self.wfile.getvalue().decode("utf-8")
        try:
            payload = json.loads(raw) if raw else None
        except ValueError:
            payload = None
        return self.status, payload


class ManagementCatalogTestModelsTests(unittest.TestCase):
    def test_route_unpacks_three_tuple_open_chat_results(self):
        body = json.dumps({"models": [
            {"id": "glm-5.2", "realm": "codearts"},
            {"id": R.DEFAULT_MODEL, "realm": "raccoon"},
        ]}).encode("utf-8")
        headers = {
            "X-Panel-Token": P.PANEL.create(),
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
        }
        req = DispatchRequest("/catalog/test-models", headers=headers,
                              command="POST", body=body)
        token = headers["X-Panel-Token"]
        try:
            with mock.patch.object(C, "load_config", return_value={"enabled": True}), \
                    mock.patch.object(C, "open_chat", return_value=(
                        io.BytesIO(b""), SimpleNamespace(nickname="ca", uid="ca-uid"), "m")), \
                    mock.patch.object(R, "load_config", return_value={"enabled": True}), \
                    mock.patch.object(R, "open_chat", return_value=(
                        io.BytesIO(b""), SimpleNamespace(nickname="rac", uid="rac-uid"), "m")), \
                    mock.patch.object(P, "aggregate_stream", return_value={
                        "choices": [{"message": {"content": "OK"}}]}):
                status, payload = req.dispatch()
        finally:
            P.PANEL.revoke(token)
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["ok"], payload)
        self.assertEqual(payload["tested"], 2)
        self.assertEqual(payload["passed"], 2)


if __name__ == "__main__":
    unittest.main()
