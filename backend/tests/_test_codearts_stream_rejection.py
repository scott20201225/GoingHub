"""同一个上游错误在「首包」与「流中」两种位置含义不同。

CodeArts 用同一句话 ``The request param is invalid, Please check it`` 回应所有
字段层面的拒绝。但它在流里的出现时机决定了它是不是终态：

  * **首包**就被拒 —— 请求确实不合法，客户端应当修正后重发；
  * **流已经跑起来之后**才吐 —— 上游中途放弃。实测这类失败的耗时集中在
    138~142 秒，而同样的请求紧接着重试往往就成功（同一会话同规模请求，
    前一次 200、后一次 400）。

第二种当成终态 400 会让客户端把整轮判为 ``retryable=false`` 并放弃，
所以这里必须改成 429：客户端按退避重试，账号只走软冷却。

无网络：上游响应是合成的一段 SSE。
"""
import io
import os
import sys
import unittest
import json
import time
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import wb_codearts as C


REJECTION = (
    b'data: {"error_code":"invalid_param","error_msg":'
    b'"The request param is invalid, Please check it"}\n\n'
)


class _Pool:
    config = {}


class _Account:
    """Only ``uid`` / ``nickname`` / ``pool`` are touched on this path."""

    uid = "test-account"
    nickname = "test"
    pool = _Pool()


def _stream():
    stream = C.CodeArtsStream(io.BytesIO(REJECTION), "deepseek-v4.1-flash-1017",
                              _Account(), _Account.pool)
    return stream


class FirstFrameIsTerminal(unittest.TestCase):
    """A rejection before any content means the request itself is wrong."""

    def test_first_frame_raises_400(self):
        stream = _stream()
        with self.assertRaises(C.CodeArtsBadRequest) as ctx:
            stream.preflight()
        self.assertEqual(ctx.exception.status, 400)

    def test_first_frame_keeps_the_upstream_code(self):
        stream = _stream()
        with self.assertRaises(C.CodeArtsBadRequest) as ctx:
            stream.preflight()
        self.assertEqual(str(ctx.exception.code), "invalid_param")


class MidStreamIsRetryable(unittest.TestCase):
    """The same sentence after streaming started is the upstream giving up."""

    def test_mid_stream_raises_429(self):
        stream = _stream()
        with self.assertRaises(C.CodeArtsUpstreamError) as ctx:
            list(stream)
        self.assertEqual(ctx.exception.status, 429)

    def test_mid_stream_uses_a_distinct_code(self):
        stream = _stream()
        with self.assertRaises(C.CodeArtsUpstreamError) as ctx:
            list(stream)
        self.assertEqual(ctx.exception.code, "UPSTREAM_STREAM_REJECTED")

    def test_mid_stream_is_not_a_bad_request(self):
        # The 400 type makes the client stop retrying; this path must not use it.
        stream = _stream()
        with self.assertRaises(C.CodeArtsUpstreamError) as ctx:
            list(stream)
        self.assertNotIsInstance(ctx.exception, C.CodeArtsBadRequest)


class ModerationTests(unittest.TestCase):
    message = "CodeArts content blocked by upstream moderation"
    full = "InferHub.ModelArts.81011.403"

    def setUp(self):
        from contextlib import ExitStack
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        self.pool = mock.Mock(config={})
        self.acct = mock.Mock(uid="fake", auth={}, pool=self.pool, proxy="", needs_relogin=False)
        self.pool.accounts = [self.acct, mock.Mock()]
        self.pool.pick.return_value = self.acct
        for name, result in (("pool_for", self.pool), ("ensure_models", None),
                             ("_canonical_model", "fixture"), ("_clamp_output_tokens", None),
                             ("_fit_context_window", None), ("_chat_headers", {}),
                             ("_signed_headers", {}), ("_ot_session_enabled", False)):
            self.patches.enter_context(mock.patch.object(C, name, return_value=result))
        self.token = self.patches.enter_context(mock.patch.object(C, "_ensure_token"))
        self.patches.enter_context(mock.patch.object(C.CodeArtsStream, "take_credit_baseline", return_value=None))
        self.send = self.patches.enter_context(mock.patch.object(C, "_open_request"))

    def open(self):
        return C.open_chat({"enabled": True, "accounts_dir": "fixture"},
                           {"model": "fixture", "messages": [{"role": "user", "content": "PRIVATE"}]})

    def test_http_and_preflight(self):
        for status, payload in (
                (403, {"error_code": self.full}), (400, {"error": {"code": 81011}}),
                (200, {"code": "81011"}), (200, {"error": {"error_code": self.full}})):
            with self.subTest(status=status, payload=payload):
                self.pool.reset_mock()
                self.send.reset_mock()
                self.token.reset_mock()
                body = json.dumps(dict(payload, message="PRIVATE request param is invalid")).encode()
                self.send.side_effect = None
                if status == 200:
                    self.send.return_value = io.BytesIO(b"data: " + body + b"\n\n")
                else:
                    self.send.side_effect = C.urllib.error.HTTPError(
                        "https://fixture.invalid", status, "refused", {}, io.BytesIO(body))
                with self.assertRaises(C.CodeArtsContentBlocked) as caught:
                    self.open()
                exc = caught.exception
                self.assertEqual((exc.status, exc.http_status, exc.retryable), (403, 403, False))
                self.assertEqual(str(exc), self.message)
                self.assertEqual(exc.account_uid, "fake")
                self.pool.pick.assert_called_once()
                self.pool.release.assert_called_once_with(self.acct)
                self.pool.note_error.assert_not_called()
                self.pool.note_auth_failure.assert_not_called()
                self.token.assert_called_once_with(self.acct)
                self.send.assert_called_once()

    def test_ordinary_permission_denial_is_still_auth(self):
        for code in ("181011", "81011.403", self.full + "x", "permission_denied"):
            with self.subTest(code=code):
                body = json.dumps({"code": code, "message": self.full}).encode()
                self.send.side_effect = C.urllib.error.HTTPError(
                    "https://fixture.invalid", 403, "forbidden", {}, io.BytesIO(body))
                with self.assertRaises(C.CodeArtsAuthError):
                    C._client_chat(self.acct, {"model": "fixture", "messages": []}, None)

    def test_json_rejection_and_single_release(self):
        stream = C.CodeArtsStream(io.BytesIO(b'{"error":{"code":81011}}'), "m", self.acct, self.pool)
        with self.assertRaises(C.CodeArtsContentBlocked), stream:
            stream.preflight()
        stream.close()
        self.pool.release.assert_called_once_with(self.acct)

    def test_unrelated_status_is_not_remapped(self):
        self.send.side_effect = C.urllib.error.HTTPError(
            "https://fixture.invalid", 401, "unauthorized", {}, io.BytesIO(b'{"code":81011}'))
        with self.assertRaises(C.CodeArtsAuthError):
            C._client_chat(self.acct, {"model": "fixture", "messages": []}, None)

    def test_anonymous_fixture(self):
        stream = C.CodeArtsStream(io.BytesIO(b'data: {"code":"81011"}\n'), "m", object(), self.pool)
        with self.assertRaises(C.CodeArtsContentBlocked) as caught:
            stream.preflight()
        self.assertIsNone(caught.exception.account_uid)

    def test_classic_protocols(self):
        from _isolated_dirs import isolated_data_dirs
        self.patches.enter_context(mock.patch.dict(os.environ))
        isolated_data_dirs("wb-moderation-")
        import wb_proxy as app
        import wb_settings
        import wb_realm_fallback
        self.assertFalse(wb_realm_fallback.retryable(C.CodeArtsContentBlocked()))
        self.patches.enter_context(mock.patch.object(wb_settings, "egress_backoff_enabled", return_value=False))
        self.patches.enter_context(mock.patch.object(app, "log"))
        persist = self.patches.enter_context(mock.patch.object(app, "_persist_usage"))
        for protocol in ("chat", "responses", "messages"):
            for phase in ("before", "aggregate", "stream"):
                with self.subTest(protocol=protocol, phase=phase):
                    persist.reset_mock()
                    handler = app.Handler.__new__(app.Handler)
                    handler.path = "/"
                    handler.wfile = io.BytesIO()
                    handler._key_id = lambda: "key"
                    handler.send_response = mock.Mock()
                    handler.send_header = handler.end_headers = mock.Mock()
                    handler._error = handler._anthropic_error = mock.Mock()
                    if phase == "before":
                        exc = C.CodeArtsContentBlocked("PRIVATE", code=self.full, account_uid="fake")
                        fn = (handler._codearts_anthropic_error if protocol == "messages"
                              else handler._codearts_error)
                        fn("fixture", exc, time.time(), "codearts")
                    else:
                        raw = io.BytesIO(b'data: {"text":"partial"}\n\n'
                                         b'data: {"error_code":"81011","message":"PRIVATE"}\n\n')
                        stream = C.CodeArtsStream(raw, "fixture", self.acct, self.pool)
                        stream.preflight()
                        mode = "stream" if phase == "stream" else "nonstream"
                        fn = getattr(handler, "_%s_%s_response" % (protocol, mode))
                        extra = ({}, {}) if protocol == "responses" else ()
                        fn(stream, "fixture", *extra, {"preview": "PRIVATE"}, self.acct,
                           time.time(), realm="codearts")
                    persist.assert_called_once()
                    row = persist.call_args.args[0]
                    self.assertEqual((row["status"], row["error_code"], row["message"]),
                                     (403, "81011", self.message))
                    self.assertEqual((row["account"], row["realm"], row["key"]), ("fake", "codearts", "key"))
                    self.assertNotIn("PRIVATE", json.dumps(row))
                    if phase == "stream":
                        wire = handler.wfile.getvalue().decode()
                        self.assertIn(self.message, wire)
                        self.assertIn("81011", wire)
                        self.assertNotIn("PRIVATE", wire)
                        for terminal in ("[DONE]", "message_stop", "response.completed"):
                            self.assertNotIn(terminal, wire)
                    else:
                        self.assertEqual(handler._error.call_args.args[:2], (403, self.message))


if __name__ == "__main__":
    unittest.main(verbosity=2)