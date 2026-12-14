# -*- coding: utf-8 -*-
"""Regression tests for PR #65 & PR #66 follow-up checks.

Verifies:
1. Handler._open_codearts_chat returns 4-tuple (stream, account, model, effort)
   where `effort` comes from normalized `body.get("reasoning_effort")` (never model name).
2. _handle_codearts_chat, _handle_codearts_responses, and _handle_codearts_messages
   all unpack 4 elements and forward the real `effort` (and `""` when omitted) to
   both streaming and non-streaming response writers.
3. POST /codearts/accounts/credits with empty uid returns HTTP 400 "uid required".

Run with: python tests/_test_codearts_reasoning_effort.py
"""
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import wb_codearts
import wb_proxy


class _DummyUpstream:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _FakeHandler:
    _open_codearts_chat = wb_proxy.Handler._open_codearts_chat
    _handle_codearts_chat = wb_proxy.Handler._handle_codearts_chat
    _handle_codearts_responses = wb_proxy.Handler._handle_codearts_responses
    _handle_codearts_messages = wb_proxy.Handler._handle_codearts_messages
    _handle_codearts = wb_proxy.Handler._handle_codearts

    def __init__(self):
        self.calls = []
        self.errors = []

    def _key_id(self):
        return ""

    def _panel_ok(self):
        return True

    def _key_allowed_accounts(self):
        return None

    def _error(self, code, msg, kind="invalid_request_error", **kwargs):
        self.errors.append((code, msg, kind))
        return ("error", code, msg)

    def _json(self, code, data):
        return ("json", code, data)

    def _chat_stream_response(self, *args, **kwargs):
        self.calls.append(("chat_stream", kwargs.get("effort"), kwargs.get("realm")))

    def _chat_nonstream_response(self, *args, **kwargs):
        self.calls.append(("chat_nonstream", kwargs.get("effort"), kwargs.get("realm")))

    def _responses_stream_response(self, *args, **kwargs):
        self.calls.append(("responses_stream", kwargs.get("effort"), kwargs.get("realm")))

    def _responses_nonstream_response(self, *args, **kwargs):
        self.calls.append(("responses_nonstream", kwargs.get("effort"), kwargs.get("realm")))

    def _messages_stream_response(self, *args, **kwargs):
        self.calls.append(("messages_stream", kwargs.get("effort"), kwargs.get("realm")))

    def _messages_nonstream_response(self, *args, **kwargs):
        self.calls.append(("messages_nonstream", kwargs.get("effort"), kwargs.get("realm")))


class CodeArtsReasoningEffortTests(unittest.TestCase):
    def test_open_codearts_chat_returns_four_tuple_with_normalized_effort(self):
        h = _FakeHandler()
        dummy_stream = _DummyUpstream()
        dummy_acc = SimpleNamespace(uid="ca-u1")

        with mock.patch.object(wb_codearts, "load_config", return_value={"enabled": True}), \
             mock.patch.object(wb_codearts, "configured_config", return_value=True), \
             mock.patch.object(
                 wb_codearts,
                 "build_chat_body",
                 return_value={"model": "glm-5.3-flash", "reasoning_effort": "HIGH"},
             ), \
             mock.patch.object(
                 wb_codearts,
                 "open_chat",
                 return_value=(dummy_stream, dummy_acc, "glm-5.3-flash"),
             ):
            out = h._open_codearts_chat({"model": "glm-5.3-flash"}, "sess-1")

        self.assertEqual(len(out), 4)
        self.assertIs(out[0], dummy_stream)
        self.assertIs(out[1], dummy_acc)
        self.assertEqual(out[2], "glm-5.3-flash")
        self.assertEqual(out[3], "high")

        with mock.patch.object(wb_codearts, "load_config", return_value={"enabled": True}), \
             mock.patch.object(wb_codearts, "configured_config", return_value=True), \
             mock.patch.object(
                 wb_codearts,
                 "build_chat_body",
                 return_value={"model": "deepseek-v4.1-flash"},
             ), \
             mock.patch.object(
                 wb_codearts,
                 "open_chat",
                 return_value=(dummy_stream, dummy_acc, "deepseek-v4.1-flash"),
             ):
            out_none = h._open_codearts_chat({"model": "deepseek-v4.1-flash"}, "sess-2")

        self.assertEqual(out_none[2], "deepseek-v4.1-flash")
        self.assertEqual(out_none[3], "")

    def test_all_three_codearts_branches_forward_effort_not_model(self):
        for effort_val in ("high", ""):
            h = _FakeHandler()
            with mock.patch.object(
                h,
                "_open_codearts_chat",
                return_value=(_DummyUpstream(), SimpleNamespace(uid="ca-u1"), "glm-5.3-flash", effort_val),
            ):
                h._handle_codearts_chat(
                    {"model": "glm-5.3-flash", "stream": True, "messages": []},
                    "s1",
                    "codearts",
                )
                h._handle_codearts_chat(
                    {"model": "glm-5.3-flash", "stream": False, "messages": []},
                    "s2",
                    "codearts",
                )
                h._handle_codearts_responses(
                    {"model": "glm-5.3-flash", "messages": []},
                    "s3",
                    "glm-5.3-flash",
                    True,
                    False,
                    None,
                    {},
                    {},
                    "fp",
                    0.0,
                )
                h._handle_codearts_responses(
                    {"model": "glm-5.3-flash", "messages": []},
                    "s4",
                    "glm-5.3-flash",
                    False,
                    False,
                    None,
                    {},
                    {},
                    "fp",
                    0.0,
                )
                h._handle_codearts_messages(
                    {"model": "glm-5.3-flash", "messages": []},
                    "s5",
                    "glm-5.3-flash",
                    True,
                    "fp",
                    0.0,
                )
                h._handle_codearts_messages(
                    {"model": "glm-5.3-flash", "messages": []},
                    "s6",
                    "glm-5.3-flash",
                    False,
                    "fp",
                    0.0,
                )

            self.assertEqual(
                h.calls,
                [
                    ("chat_stream", effort_val, "codearts"),
                    ("chat_nonstream", effort_val, "codearts"),
                    ("responses_stream", effort_val, "codearts"),
                    ("responses_nonstream", effort_val, "codearts"),
                    ("messages_stream", effort_val, "codearts"),
                    ("messages_nonstream", effort_val, "codearts"),
                ],
            )

    def test_credits_detail_missing_uid_returns_400(self):
        h = _FakeHandler()
        with mock.patch.object(wb_codearts, "load_config", return_value={"enabled": True}):
            res = h._handle_codearts("/codearts/accounts/credits", {})
        self.assertEqual(res, ("error", 400, "uid required"))


if __name__ == "__main__":
    unittest.main()
