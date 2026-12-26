"""Per-account device tokens and the opt-in desktop chat compatibility profile."""

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import wb_accounts
import wb_identity
import wb_settings


def clear_device_token_cache():
    with wb_accounts._DEVICE_TOKEN_LOCK:
        wb_accounts._DEVICE_TOKEN_CACHE.update({
            "key": None,
            "token": "",
            "file_token": "",
            "source": "none",
            "at": 0.0,
        })


class HeaderSanitizerTests(unittest.TestCase):
    def test_valid_ascii_is_trimmed(self):
        self.assertEqual(
            wb_accounts.sanitize_header_value("  device-token-1 \n"),
            "device-token-1",
        )

    def test_unicode_and_header_injection_become_empty(self):
        for value in ("设备令牌", "abc\nInjected: yes", "abc\rInjected: yes"):
            self.assertEqual(wb_accounts.sanitize_header_value(value), "")

    def test_empty_values_stay_empty(self):
        for value in (None, "", "   "):
            self.assertEqual(wb_accounts.sanitize_header_value(value), "")


def make_account(directory, **extra):
    data = {
        "uid": "uid-device",
        "accessToken": "fixture-token",
        "realm": "cn",
        "product": "workbuddy",
    }
    data.update(extra)
    return wb_accounts.Account(
        data, os.path.join(directory, data["uid"] + ".json")
    )


class AccountDeviceTokenTests(unittest.TestCase):
    def setUp(self):
        clear_device_token_cache()
        self.temp = tempfile.TemporaryDirectory(prefix="device-token-")
        self.directory = self.temp.name

    def tearDown(self):
        clear_device_token_cache()
        self.temp.cleanup()

    def test_account_token_round_trips_but_public_stays_redacted(self):
        account = make_account(self.directory, deviceToken=" account-token ")
        path = account.save(self.directory)
        with open(path, encoding="utf-8") as fh:
            stored = json.load(fh)
        self.assertEqual(stored["deviceToken"], "account-token")

        reloaded = wb_accounts.Account(stored, path)
        self.assertEqual(reloaded.device_token, "account-token")
        public = reloaded.public()
        self.assertTrue(public["hasDeviceToken"])
        self.assertNotIn("deviceToken", public)
        self.assertNotIn("device_token", public)
        self.assertNotIn("account-token", json.dumps(public, ensure_ascii=False))

    def test_export_import_preserves_device_token_only_with_secrets(self):
        account = make_account(self.directory, accessToken="aaa.bbb.ccc", deviceToken="device-fixture")
        exported = wb_accounts.build_export_document([account], include_secrets=True)["accounts"][0]
        self.assertEqual(wb_accounts.normalise_import_row(exported)["deviceToken"], "device-fixture")
        redacted = wb_accounts.build_export_document([account], include_secrets=False)["accounts"][0]
        self.assertNotIn("deviceToken", redacted)

    def test_empty_token_is_removed_from_disk(self):
        account = make_account(
            self.directory, device_token=""
        )
        self.assertEqual(account.device_token, "")
        path = account.save(self.directory)
        with open(path, encoding="utf-8") as fh:
            stored = json.load(fh)
        self.assertNotIn("deviceToken", stored)
        self.assertNotIn("device_token", stored)
        self.assertFalse(wb_accounts.Account(stored, path).public()["hasDeviceToken"])

    def test_device_token_precedence_and_identity_boundaries(self):
        token_file = os.path.join(self.directory, "device-token.txt")
        with open(token_file, "w", encoding="utf-8") as fh:
            fh.write("file-token\n")
        wb_settings.set_upstream_config(
            self.directory,
            {"device_token": "literal-token", "device_token_file": token_file},
        )

        account = make_account(self.directory, deviceToken="account-token")
        # Live non-empty device_token_file takes precedence over account token & literal.
        self.assertEqual(account._device_token(), "file-token")
        self.assertEqual(account.headers()["X-Device-Token"], "file-token")

        with open(token_file, "w", encoding="utf-8") as fh:
            fh.write("")
        wb_accounts.reload_device_token(self.directory)
        self.assertEqual(account._device_token(), "account-token")
        self.assertEqual(account.headers()["X-Device-Token"], "account-token")

        fallback = make_account(self.directory, uid="uid-fallback")
        self.assertEqual(fallback._device_token(), "literal-token")
        with open(token_file, "w", encoding="utf-8") as fh:
            fh.write("file-token\n")
        wb_accounts.reload_device_token(self.directory)
        self.assertEqual(fallback._device_token(), "file-token")

        intl = make_account(
            self.directory,
            uid="uid-intl",
            realm="intl",
            deviceToken="intl-account-token",
        )
        cli = make_account(
            self.directory,
            uid="uid-cli",
            product="cli",
            deviceToken="cli-account-token",
        )
        self.assertNotIn("X-Device-Token", intl.headers())
        self.assertNotIn("X-Device-Token", cli.headers())

    def test_reload_and_status_are_redacted_diagnostics(self):
        token_file = os.path.join(self.directory, "device-token.txt")
        old_token = "device-secret-old-8f2c1e"
        new_token = "device-secret-new-7a4b9d"
        with open(token_file, "w", encoding="utf-8") as fh:
            fh.write(old_token)
        wb_settings.set_upstream_config(
            self.directory, {"device_token_file": token_file}
        )

        with mock.patch.object(wb_accounts.time, "time", return_value=1000.0):
            self.assertEqual(
                wb_accounts.resolve_device_token(self.directory), old_token
            )
            with open(token_file, "w", encoding="utf-8") as fh:
                fh.write(new_token)
            status = wb_accounts.device_token_status(self.directory)
        self.assertEqual(status, {
            "source": "file",
            "configured_file": token_file,
            "loaded": True,
            "length": len(old_token),
            "cached_at": 1000,
        })
        self.assertNotIn(old_token, json.dumps(status))

        with mock.patch.object(wb_accounts.time, "time", return_value=1001.0):
            self.assertEqual(
                wb_accounts.reload_device_token(self.directory), new_token
            )
            status = wb_accounts.device_token_status(self.directory)
        self.assertEqual(status["length"], len(new_token))
        self.assertEqual(status["cached_at"], 1001)
        self.assertNotIn(new_token, json.dumps(status))

        wb_settings.set_upstream_config(
            self.directory,
            {"device_token": "literal-token", "device_token_file": token_file},
        )
        self.assertEqual(
            wb_accounts.device_token_status(self.directory)["source"], "file"
        )
        with open(token_file, "w", encoding="utf-8") as fh:
            fh.write("")
        wb_accounts.reload_device_token(self.directory)
        self.assertEqual(
            wb_accounts.device_token_status(self.directory)["source"], "literal"
        )


class DesktopChatCompatTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="desktop-compat-")
        self.directory = self.temp.name
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop("WB_DESKTOP_CHAT_COMPAT", None)
        clear_device_token_cache()

    def tearDown(self):
        self.env.stop()
        clear_device_token_cache()
        self.temp.cleanup()

    def assert_compat_headers(self, headers):
        self.assertEqual(headers["X-Agent-Runtime"], "local-agent")
        self.assertEqual(headers["X-Agent-Core"], "agent-cli")
        self.assertEqual(
            headers["baggage"],
            "buddyId=,buddyName=,codebuddy.session_id=%s,"
            "codebuddy.conversation_request_id=%s" % (
                headers["X-Conversation-ID"],
                headers["X-Conversation-Request-ID"],
            ),
        )
        self.assertNotIn("x-stainless-timeout", headers)

    def test_environment_switch_adds_runtime_and_baggage(self):
        account = wb_accounts.Account({
            "uid": "uid-env",
            "accessToken": "fixture-token",
            "realm": "cn",
            "product": "workbuddy",
        })
        os.environ["WB_DESKTOP_CHAT_COMPAT"] = "1"
        self.assert_compat_headers(account.headers())

    def test_persisted_switch_reaches_account_headers(self):
        self.assertFalse(wb_settings.desktop_chat_compat(self.directory))
        self.assertFalse(
            wb_identity.desktop_chat_compat_enabled(self.directory)
        )
        self.assertTrue(
            wb_settings.set_desktop_chat_compat(self.directory, True)
        )
        self.assertTrue(
            wb_identity.desktop_chat_compat_enabled(self.directory)
        )

        account = make_account(self.directory)
        self.assert_compat_headers(account.headers())

        os.environ["WB_DESKTOP_CHAT_COMPAT"] = "0"
        self.assertNotIn("X-Agent-Runtime", account.headers())
        self.assertNotIn("baggage", account.headers())

    def test_refresh_sends_client_trace_and_device_token_headers(self):
        captured = {}

        def fake_http_json(url, data=None, method="GET", headers=None, timeout=30, proxy=None):
            captured["url"] = url
            captured["headers"] = dict(headers or {})
            return {"data": {"accessToken": "new-at", "refreshToken": "new-rt"}}

        account = wb_accounts.Account({
            "uid": "uid-ref",
            "accessToken": "old-at",
            "refreshToken": "old-rt",
            "deviceToken": "dev-tok-123",
            "realm": "cn",
            "product": "workbuddy",
        })
        with mock.patch.object(wb_accounts, "http_json", side_effect=fake_http_json):
            self.assertTrue(account.refresh())
        hdrs = captured["headers"]
        self.assertEqual(hdrs.get("X-Client-Version"), "5.13.2")
        self.assertEqual(hdrs.get("X-Client-Product"), "WorkBuddy")
        self.assertIn(hdrs.get("X-Client-Platform"), ("windows", "macos", "linux"))
        self.assertTrue(hdrs.get("X-Trace-ID"))
        self.assertEqual(hdrs.get("X-B3-TraceId"), hdrs.get("X-Trace-ID"))
        self.assertTrue(hdrs.get("b3"))
        self.assertEqual(hdrs.get("X-Device-Token"), "dev-tok-123")


class ConversationFieldInjectionTests(unittest.TestCase):
    def test_only_last_user_message_is_copied_and_updated(self):
        older_user = {"role": "user", "content": "older"}
        latest_user = {"role": "user", "content": "latest"}
        body = {
            "messages": [
                {"role": "system", "content": "system"},
                older_user,
                {"role": "assistant", "content": "answer"},
                latest_user,
                {"role": "assistant", "content": "trailing"},
            ],
            "stream": True,
        }

        out = wb_identity.inject_conversation_fields(body, " request-id ")
        self.assertIsNot(out, body)
        self.assertIsNot(out["messages"], body["messages"])
        self.assertIs(out["messages"][1], older_user)
        self.assertEqual(older_user, {"role": "user", "content": "older"})
        self.assertEqual(latest_user, {"role": "user", "content": "latest"})
        self.assertNotIn("conversationRequestId", body["messages"][3])
        self.assertEqual(
            out["messages"][3]["conversationRequestId"], "request-id"
        )
        self.assertTrue(out["messages"][3]["startsNewUserRequest"])
        self.assertEqual(out["messages"][3]["agent"], "cli")
        self.assertEqual(
            [message.get("conversationRequestId")
             for message in out["messages"] if isinstance(message, dict)],
            [None, None, None, "request-id", None],
        )

    def test_existing_request_id_is_not_overwritten(self):
        body = {"messages": [{
            "role": "user",
            "content": "latest",
            "conversationRequestId": "existing",
            "agent": "custom",
        }]}
        self.assertIs(
            wb_identity.inject_conversation_fields(body, "new-id"), body
        )
        self.assertEqual(
            body["messages"][0]["conversationRequestId"], "existing"
        )
        self.assertEqual(body["messages"][0]["agent"], "custom")

    def test_invalid_body_or_request_id_is_returned_unchanged(self):
        body = {"messages": [{"role": "user", "content": "latest"}]}
        self.assertIs(wb_identity.inject_conversation_fields(body, "  "), body)
        not_a_body = []
        self.assertIs(
            wb_identity.inject_conversation_fields(not_a_body, "id"),
            not_a_body,
        )
        no_messages = {"stream": True}
        self.assertIs(
            wb_identity.inject_conversation_fields(no_messages, "id"),
            no_messages,
        )
        no_user = {"messages": [{"role": "assistant", "content": "answer"}]}
        self.assertIs(
            wb_identity.inject_conversation_fields(no_user, "id"), no_user
        )


class LoginAndCompatV290Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="v290-devtok-")
        self.directory = self.temp.name
        clear_device_token_cache()

    def tearDown(self):
        clear_device_token_cache()
        self.temp.cleanup()

    def test_login_injects_device_token_and_persists_not_on_account_path(self):
        import io
        token_file = os.path.join(self.directory, "dt.txt")
        with open(token_file, "w", encoding="utf-8") as fh:
            fh.write("v3:live-login-token\n")
        wb_settings.set_upstream_config(self.directory, {"device_token_file": token_file})
        pool = wb_accounts.AccountPool(self.directory)
        calls = []

        def fake_http_json(url, data=None, method="GET", headers=None, timeout=30, retries=1, log=None, proxy=""):
            calls.append((url, dict(headers or {})))
            if "auth/state" in url:
                return {"code": 0, "data": {"state": "st-1", "authUrl": "https://example.invalid/auth"}}
            return {"code": 0, "data": {"accessToken": "at-1", "refreshToken": "rt-1", "domain": "copilot.tencent.com"}}

        acct_calls = []

        class FakeResp(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *args): return False

        def fake_urlopen(req, timeout=15):
            acct_calls.append((req.full_url, dict(req.header_items())))
            return FakeResp(b'{"code":0,"data":{"nickname":"demo"}}')

        with mock.patch.object(wb_accounts, "http_json", side_effect=fake_http_json), \
                mock.patch.object(wb_accounts.urllib.request, "urlopen", side_effect=fake_urlopen), \
                mock.patch.object(wb_accounts, "jwt_uid", return_value="u-login-1"), \
                mock.patch.object(wb_accounts.Account, "checkin"):
            started = pool._start_login("cn", "CLI", "", "", False)
            self.assertEqual(started["state"], "st-1")
            res = pool.poll_login("st-1")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(calls[0][1].get("X-Device-Token"), "v3:live-login-token")
        self.assertEqual(calls[1][1].get("X-Device-Token"), "v3:live-login-token")
        self.assertEqual(len(acct_calls), 1)
        acct_hdrs_lower = {k.lower(): v for k, v in acct_calls[0][1].items()}
        self.assertNotIn("x-device-token", acct_hdrs_lower)
        saved = pool.get("u-login-1")
        self.assertIsNotNone(saved)
        self.assertEqual(saved.device_token, "v3:live-login-token")

    def test_desktop_compat_bearer_userinfo_and_api_key(self):
        import base64
        with mock.patch.dict(os.environ, {"WB_DESKTOP_CHAT_COMPAT": "1"}, clear=False):
            hdrs = wb_identity.build_identity_headers(
                "workbuddy", "cn", "uid-abc", "oauth-token", enterprise_id="ent-9"
            )
            self.assertEqual(hdrs["X-Auth-Method"], "bearer")
            decoded = json.loads(base64.b64decode(hdrs["X-Userinfo"]).decode("utf-8"))
            self.assertEqual(decoded, {"uin": "uid-abc", "owner_uin": "ent-9", "token_source": "bearer"})
            api_hdrs = wb_identity.build_identity_headers("workbuddy", "cn", "uid-k", "ck_key.sec")
            self.assertEqual(api_hdrs["X-Auth-Method"], "api_key")
            self.assertNotIn("X-Userinfo", api_hdrs)

    def test_python_abnormal_finish_reasons_recorded_as_upstream_aborted(self):
        import types
        import wb_classic_chat

        for reason in ("abort", "aborted", "network_error"):
            errors = []
            usages = []
            fake_app = types.SimpleNamespace(
                ACCOUNTS_DIR=self.directory,
                CHAT_PATH="/v2/chat/completions",
                StreamRequestError=RuntimeError,
                aggregate_stream=lambda u, m, cb: {
                    "id": "r1",
                    "model": m,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": reason}],
                    "usage": {"total_tokens": 5},
                },
                client_facing_model=lambda h, m: m,
                record_error=lambda *a, **kw: errors.append((a, kw)),
                record_upstream_usage=lambda *a, **kw: usages.append((a, kw)),
            )
            wb_classic_chat.initialize(fake_app)

            class FakeHandler(wb_classic_chat.ChatRoutes):
                def __init__(self):
                    self.replies = []
                def _key_id(self): return "k1"
                def _json(self, code, body): self.replies.append((code, body))

            class FakeUpstream:
                _wb_billed_model = "deepseek-v4.1-flash"
                def close(self): pass

            acc = types.SimpleNamespace(uid="u1", proxy="", chat_base_url=lambda: "https://example.invalid")
            handler = FakeHandler()
            with mock.patch.object(wb_settings, "egress_backoff_enabled", return_value=False):
                handler._chat_nonstream_response(FakeUpstream(), "deepseek-v4.1-flash", "fp", acc, 100.0, realm="cn")
            self.assertEqual(len(handler.replies), 1)
            self.assertEqual(handler.replies[0][0], 200)
            self.assertEqual(len(usages), 0)
            self.assertEqual(len(errors), 1)
            self.assertEqual(errors[0][1].get("outcome"), "upstream_aborted")


if __name__ == "__main__":
    unittest.main(verbosity=2)
