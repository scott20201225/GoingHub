"""Tests for gateway_hint 413, GPT max_tokens clamping and CodeArts 429 mapping."""
import io
import json
import time
import unittest
import sys
import os
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))
import wb_proxy
import wb_codearts

class GatewayFixesTest(unittest.TestCase):
    def test_stream_tool_calls_omit_only_empty_function_names(self):
        calls = [
            {"index": 0, "function": {"name": "", "arguments": '{"city":'}},
            {"index": 1, "id": "call_1", "type": "function",
             "function": {"name": "get_weather", "arguments": ""}},
            {"index": 2, "function": {"arguments": "}"}},
        ]
        raw = json.dumps({"choices": [{"delta": {"tool_calls": calls}}]})
        del calls[0]["function"]["name"]
        for cleaned in (wb_proxy.clean_chunk(raw), wb_proxy.clean_chunk_dict(json.loads(raw))):
            self.assertEqual(json.loads(cleaned)["choices"][0]["delta"]["tool_calls"], calls)

    def test_gateway_hint_413(self):
        hint = wb_proxy.gateway_hint(413, "payload too large (20375735 bytes > 16777216 limit)")
        self.assertIn("WB_MAX_PAYLOAD_BYTES", hint)
        self.assertIn("panel settings", hint)

    def test_gpt_max_tokens_clamping(self):
        body = {"model": "gpt-6-luna", "messages": [], "max_tokens": 1}
        upstream = wb_proxy.build_upstream_body(body)
        self.assertEqual(upstream["max_tokens"], 16)

        body_ds = {"model": "deepseek-v4.1-flash", "messages": [], "max_tokens": 1}
        upstream_ds = wb_proxy.build_upstream_body(body_ds)
        self.assertEqual(upstream_ds["max_tokens"], 1)

        body_ok = {"model": "gpt-6.1-sol", "messages": [], "max_tokens": 32}
        upstream_ok = wb_proxy.build_upstream_body(body_ok)
        self.assertEqual(upstream_ok["max_tokens"], 32)

class CodeArts429Tests(unittest.TestCase):
    """A CodeArts upstream 429 keeps its status and reset instant in the OpenAI envelope."""

    class _Handler(wb_proxy.Handler):
        def __init__(self):
            self.path = "/v1/chat/completions"
            self.status = None
            self.sent_headers = []
            self.wfile = io.BytesIO()
            self._json_etag = None
            self._json_extra_headers = None

        def send_response(self, code, message=None):
            self.status = code

        def send_header(self, key, value):
            self.sent_headers.append((key, value))

        def end_headers(self):
            pass

        def _handle_expect_continue(self):
            pass

        def _discard_body(self):
            pass

        def _key_id(self):
            return None

    def test_codearts_429_maps_to_rate_limit(self):
        reset_text = time.strftime("%Y-%m-%d %H:%M:%S UTC",
                                   time.gmtime(time.time() + 3600))
        exc = wb_codearts.CodeArtsUpstreamError(
            f"usage exceeds frequency limit, reset at {reset_text}",
            status=429)
        handler = self._Handler()
        with mock.patch.object(wb_proxy, "record_error", lambda *a, **k: None):
            handler._codearts_error("glm-5.2", exc, time.time(), "codearts")
        self.assertEqual(handler.status, 429)
        headers = dict(handler.sent_headers)
        self.assertIn("X-RateLimit-Reset", headers)
        self.assertIn("X-RateLimit-Reset-At", headers)
        body = json.loads(handler.wfile.getvalue())
        self.assertEqual(body["error"]["type"], "rate_limit_error")
        self.assertIn("reset_at", body["error"])

class HybridLedgerLightweightTests(unittest.TestCase):
    def test_hybrid_review_and_reclassify_do_not_block(self):
        import tempfile
        import sqlite3
        import wb_ledger

        with tempfile.TemporaryDirectory(prefix="hybrid-review-") as directory:
            wb_ledger.convert(directory)
            store = wb_ledger.Ledger(directory, lambda _realm: "cn")
            try:
                # Python intents have no reservation: hybrid_review must delete them instead
                # of writing a reservation-less go_usage_review row that breaks Go reserve.go.
                self.assertTrue(store.hybrid_begin("req-1", "epoch-a"))
                store.hybrid_review("req-1", "epoch-a")
                self.assertEqual(store.hybrid_counts()["unresolved"], 0)
                self.assertEqual(store.go_usage_review_count(), 0)

                # Same for reclassify_unresolved_to_review on legacy/corrupt unresolved rows.
                self.assertTrue(store.hybrid_begin("req-2", "epoch-a"))
                store.hybrid_unresolved("req-2", "epoch-a")
                self.assertEqual(store.hybrid_counts()["unresolved"], 1)
                moved = store.reclassify_unresolved_to_review()
                self.assertEqual(moved, 1)
                self.assertEqual(store.hybrid_counts()["unresolved"], 0)
                self.assertEqual(store.go_usage_review_count(), 0)

                # Corrupt unresolved JSON must also be cleaned up, not left behind.
                with store.connect(True) as cx:
                    cx.execute(
                        "INSERT INTO extra(id,name,data,stamp) VALUES(?,?,?,?)",
                        (-999999, "hybrid_unresolved", b"{bad", 1),
                    )
                moved2 = store.reclassify_unresolved_to_review()
                self.assertEqual(moved2, 1)
                self.assertEqual(store.hybrid_counts()["unresolved"], 0)

                # Malformed reservation markers (e.g. empty reservation dict, missing
                # request_id/epoch, non-empty digest, bool/negative tokens or credit)
                # must be deleted rather than promoted into invalid go_usage_review rows.
                bad_rows = [
                    (-777771, {"request_id": "bad-1", "epoch": "e", "reservation": {}}),
                    (-777772, {"request_id": "", "epoch": "e", "reservation": {"key": "k1", "tokens": 1, "credit": 0}}),
                    (-777773, {"request_id": "bad-3", "epoch": "e", "digest": "abc", "reservation": {"key": "k1", "tokens": 1, "credit": 0}}),
                    (-777774, {"request_id": "bad-4", "epoch": "e", "reservation": {"key": "k1", "tokens": -1, "credit": 0}}),
                    (-777775, {"request_id": "bad-5", "epoch": "e", "reservation": {"key": "k1", "tokens": True, "credit": 0}}),
                    (-777776, {"request_id": "bad-6", "epoch": "e", "reservation": {"key": "k1", "tokens": 1, "credit": -0.5}}),
                ]
                with store.connect(True) as cx:
                    for idx, payload in bad_rows:
                        cx.execute(
                            "INSERT INTO extra(id,name,data,stamp) VALUES(?,?,?,?)",
                            (idx, "hybrid_unresolved", json.dumps(payload).encode(), 1),
                        )
                moved_bad = store.reclassify_unresolved_to_review()
                self.assertEqual(moved_bad, len(bad_rows))
                self.assertEqual(store.hybrid_counts()["unresolved"], 0)
                self.assertEqual(store.go_usage_review_count(), 0)

                # A Go-style unresolved row WITH a valid reservation converts to go_usage_review,
                # and clear_hybrid_unresolved clears both unresolved and go_usage_review.
                with store.connect(True) as cx:
                    cx.execute(
                        "INSERT INTO extra(id,name,data,stamp) VALUES(?,?,?,?)",
                        (-888888, "hybrid_unresolved",
                         json.dumps({"request_id": "req-go", "epoch": "epoch-a", "ts_ms": 1,
                                     "reservation": {"key": "k1", "tokens": 10, "credit": 1}}).encode(),
                         1),
                    )
                moved3 = store.reclassify_unresolved_to_review()
                self.assertEqual(moved3, 1)
                self.assertEqual(store.hybrid_counts()["unresolved"], 0)
                self.assertEqual(store.go_usage_review_count(), 1)
                cleared = store.clear_hybrid_unresolved()
                self.assertEqual(cleared, 1)
                self.assertEqual(store.go_usage_review_count(), 0)
            finally:
                store.close()

    def test_native_prepare_auth_and_free_model_while_blocked(self):
        import tempfile
        import wb_gateway_native

        class FakeDB:
            def hybrid_counts(self):
                return {"pending": 0, "unresolved": 0}

        class FakePanel:
            def valid(self, token):
                return token == "panel-ok"

        class FakeProxy:
            def __init__(self, auth_req=True, accounts_dir="", current_realm="cn"):
                self.auth_req = auth_req
                self.ACCOUNTS_DIR = accounts_dir
                self.USAGE_LOG = ""
                self.CURRENT_REALM = current_realm
                self.PANEL = FakePanel()
                self.calls = []

            def auth_required(self):
                return self.auth_req

            def identify_key(self, token):
                if token == "good-key":
                    return {"id": "k1", "key": token}
                if token == "intl-key":
                    return {"id": "k2", "key": token, "realm": "intl"}
                return None

            def key_credit_exhausted(self, key_entry, key_id):
                return (False, 0)

            def free_models_by_realm(self):
                return {
                    "intl": {"hy4flash-free", "deepseek-v4.1-flash"},
                    "cn": {"hy4flash-free"},
                }

        def make_native(auth_req=True, blocked=True, routes=None, accounts_dir="", current_realm="cn", strict=None):
            n = object.__new__(wb_gateway_native.Native)
            n.p = FakeProxy(auth_req, accounts_dir=accounts_dir, current_realm=current_realm)
            n.epoch = "epoch-a"
            n.routes = set(routes or ("chat", "messages"))
            n.db = FakeDB()
            n.blocked = blocked
            n.is_strict_settlement = (lambda: blocked) if strict is None else (lambda: strict)
            n.lock = __import__("threading").Lock()
            n.live = {}
            n.stop = __import__("threading").Event()
            n.active = lambda: True
            return n

        # Key extraction handles lowercase bearer and quoted credentials.
        self.assertEqual(wb_gateway_native._extract_supplied_key({"authorization": "bearer good-key"}), "good-key")
        self.assertEqual(wb_gateway_native._extract_supplied_key({"authorization": 'Bearer "good-key"'}), "good-key")
        self.assertEqual(wb_gateway_native._extract_supplied_key({"x-api-key": "good-key"}), "good-key")

        msg = lambda headers, model="paid-model", route="/v1/chat/completions": {
            "request_id": "req-1",
            "route": route,
            "method": "POST",
            "client_ip": "127.0.0.1",
            "headers": headers,
            "body": {"model": model, "messages": [{"role": "user", "content": "hi"}]},
        }

        # Missing / invalid key must return 401 before blocked 503.
        n = make_native(auth_req=True, blocked=True, strict=True)
        r_missing = n.prepare(msg({}))
        self.assertEqual((r_missing["decision"], r_missing["status"]), ("reject", 401))
        self.assertEqual(r_missing["body"]["error"]["message"], "missing API key")

        r_bad = n.prepare(msg({"Authorization": "Bearer wrong-key"}))
        self.assertEqual((r_bad["decision"], r_bad["status"]), ("reject", 401))
        self.assertEqual(r_bad["body"]["error"]["message"], "invalid API key")

        # Anthropic /v1/messages returns Anthropic error envelope on pre-block 401.
        r_anth = n.prepare(msg({}, route="/v1/messages"))
        self.assertEqual((r_anth["decision"], r_anth["status"]), ("reject", 401))
        self.assertEqual(r_anth["body"]["type"], "error")
        self.assertEqual(r_anth["body"]["error"]["type"], "authentication_error")
        self.assertEqual(r_anth["body"]["error"]["message"], "missing API key")

        # Valid X-Panel-Token satisfies pre-block auth and reaches 503 (never 401).
        r_panel = n.prepare(msg({"X-Panel-Token": "panel-ok"}))
        self.assertEqual((r_panel["decision"], r_panel["status"]), ("reject", 503))
        self.assertEqual(r_panel.get("headers", {}).get("Retry-After"), "5")

        # Delegation checks run before pre-block auth (panel / unauth on unsupported route delegates).
        n_chat_only = make_native(auth_req=True, blocked=True, routes={"chat"})
        r_deleg = n_chat_only.prepare(msg({}, route="/v1/messages"))
        self.assertEqual(r_deleg["decision"], "delegate")

        # Unblocked requests are not prematurely rejected before Lease.start / Admission.do_POST.
        n_open = make_native(auth_req=True, blocked=False)
        orig_start = wb_gateway_native.Lease.start
        wb_gateway_native.Lease.start = lambda self_lease, m: dict(
            decision="reject", status=418, body={"error": {"message": "reached start"}})
        try:
            r_open = n_open.prepare(msg({}))
        finally:
            wb_gateway_native.Lease.start = orig_start
        self.assertEqual(r_open["status"], 418)

        # Paid model with valid key gets 503 + Retry-After when blocked.
        r_paid = n.prepare(msg({"Authorization": "Bearer good-key"}, model="paid-model"))
        self.assertEqual((r_paid["decision"], r_paid["status"]), ("reject", 503))
        self.assertEqual(r_paid.get("headers", {}).get("Retry-After"), "5")
        self.assertEqual(r_paid["body"]["error"].get("code"), "ledger_unresolved")

        # Realm-scoped free models: deepseek-v4.1-flash is free on intl, paid on cn.
        r_cn_paid = n.prepare(msg({"Authorization": "Bearer good-key"}, model="deepseek-v4.1-flash"))
        self.assertEqual((r_cn_paid["decision"], r_cn_paid["status"]), ("reject", 503))

        free_started = []
        orig_start = wb_gateway_native.Lease.start
        def fake_start(self_lease, m):
            free_started.append((self_lease.free_model, m["body"]["model"]))
            return dict(decision="reject", status=418, body={"error": {"message": "passed blocked"}})
        wb_gateway_native.Lease.start = fake_start
        try:
            r_intl_free = n.prepare(msg({"Authorization": "Bearer intl-key"}, model="deepseek-v4.1-flash"))
            r_free = n.prepare(msg({"Authorization": "Bearer good-key"}, model="hy4flash-free"))
        finally:
            wb_gateway_native.Lease.start = orig_start
        self.assertEqual(r_intl_free["status"], 418)
        self.assertEqual(r_free["status"], 418)
        self.assertEqual(free_started, [(True, "deepseek-v4.1-flash"), (True, "hy4flash-free")])

        # Alias resolution runs before free-model check.
        with tempfile.TemporaryDirectory(prefix="native-aliases-") as acc_dir:
            with open(os.path.join(acc_dir, "settings.json"), "w", encoding="utf-8") as fh:
                json.dump({
                    "model_aliases_enabled": True,
                    "model_aliases": {
                        "my-free-alias": "hy4flash-free",
                        "hy4flash-free": "paid-target",
                    },
                }, fh)
            n_alias = make_native(auth_req=True, blocked=True, accounts_dir=acc_dir)
            wb_gateway_native.Lease.start = fake_start
            try:
                r_alias_free = n_alias.prepare(msg({"Authorization": "Bearer good-key"}, model="my-free-alias"))
                r_alias_paid = n_alias.prepare(msg({"Authorization": "Bearer good-key"}, model="hy4flash-free"))
            finally:
                wb_gateway_native.Lease.start = orig_start
            self.assertEqual(r_alias_free["status"], 418)
            self.assertEqual((r_alias_paid["decision"], r_alias_paid["status"]), ("reject", 503))

        n_lease = wb_gateway_native.Lease(n, msg({"Authorization": "Bearer good-key"}, model="hy4flash-free"), "chat", free_model=True)
        self.assertTrue(n_lease.free_model)
        self.assertFalse(n_lease.cancelled.is_set())

        class DummyAccount:
            enabled = True
            uid = "acc-1"

        class DummyHandler:
            key_entry = {"id": "k1", "key": "good-key"}
            def _supplied_key(self):
                return "good-key"
            def _key_id(self):
                return "k1"

        n_lease.handler = DummyHandler()
        self.assertTrue(n_lease.authorized(DummyAccount()))

        # Paid lease must NOT be authorized while owner.blocked=True.
        n_lease_paid = wb_gateway_native.Lease(n, msg({"Authorization": "Bearer good-key"}, model="paid-model"), "chat", free_model=False)
        n_lease_paid.handler = DummyHandler()
        self.assertFalse(n_lease_paid.authorized(DummyAccount()))

        # When auth is disabled (auth_required=False), missing key must not be rejected as 401.
        n_noauth = make_native(auth_req=False)
        r_noauth = n_noauth.prepare(msg({}))
        # It proceeds to route/free check and hits blocked 503, never 401.
        self.assertEqual((r_noauth["decision"], r_noauth["status"]), ("reject", 503))

    def test_upgrade_select_and_verify_respect_strict_settlement(self):
        import tempfile
        from pathlib import Path
        import wb_upgrade
        import wb_ledger

        with tempfile.TemporaryDirectory(prefix="upgrade-light-") as root:
            accounts = Path(root) / "accounts"
            usage = Path(root) / "usage"
            accounts.mkdir()
            usage.mkdir()
            (accounts / "settings.json").write_text("{}", encoding="utf-8")
            wb_ledger.convert(str(usage))
            store = wb_ledger.Ledger(str(usage), lambda _realm: "cn")
            try:
                self.assertTrue(store.hybrid_begin("stuck", "epoch-a"))
                store.hybrid_unresolved("stuck", "epoch-a")
            finally:
                store.close()
            # Default lightweight mode: _verify(python=True) must NOT raise Blocked("ledger").
            self.assertTrue(wb_upgrade._verify(usage, python=True, strict_settlement=False))
            # Strict mode still blocks Python startup on unresolved markers.
            with self.assertRaises(wb_upgrade.Blocked):
                wb_upgrade._verify(usage, python=True, strict_settlement=True)
            # Corrupt settings.json must fail closed in select(python), never silently skip strict check.
            (accounts / "settings.json").write_text("{corrupt", encoding="utf-8")
            with mock.patch.dict(os.environ, {"WB_UPGRADE_LAUNCH": "1", "WB_UPGRADE_MODE": "go",
                                              "WB_UPGRADE_REASON": "ready", "WB_UPGRADE_LOCKED": "0"},
                                 clear=False):
                os.environ.pop("WB_GATEWAY_STRICT_SETTLEMENT", None)
                with self.assertRaisesRegex(ValueError, "settings unavailable"):
                    wb_upgrade.select(str(accounts), str(usage), "python")

    def test_policy_snapshot_emits_free_models_by_realm(self):
        import tempfile
        import wb_gateway_policy

        with tempfile.TemporaryDirectory(prefix="policy-free-") as root:
            with open(os.path.join(root, "settings.json"), "w", encoding="utf-8") as fh:
                json.dump({"api_keys": []}, fh)
            proxy = mock.Mock(
                ACCOUNTS_DIR=root,
                API_KEY="",
                CURRENT_REALM="cn",
                INTL_MODEL_ALIASES=(),
                SYSTEM_PROMPT="",
                MAX_CONCURRENT_CHAT=4,
                CHAT_SLOT_WAIT_SECONDS=5,
                POOL=mock.Mock(accounts=[]),
                _models_cache={},
            )
            proxy._anthropic_messages_enabled.return_value = False
            proxy._representative_text_scope.return_value = None
            proxy.prompt_mode_config.return_value = {"mode": "default"}
            proxy._local_midnight.return_value = 0
            proxy.free_models_by_realm.return_value = {
                "intl": {"hy4flash-free", "deepseek-v4.1-flash"},
                "cn": {"hy4flash-free"},
            }
            with mock.patch.object(wb_gateway_policy.wb_chat_scheduling, "update_auto"), \
                 mock.patch("wb_deep_providers.accounts", return_value=[]):
                snap = wb_gateway_policy.snapshot(proxy)
            self.assertEqual(snap["free_models"], ["deepseek-v4.1-flash", "hy4flash-free"])
            self.assertEqual(snap["free_models_by_realm"], {
                "intl": ["deepseek-v4.1-flash", "hy4flash-free"],
                "cn": ["hy4flash-free"],
            })

    def test_issue190_clean_chunk_and_pr193_raccoon_device_id(self):
        import wb_classic_content
        import wb_raccoon

        # Issue #190 #6: arguments-only legacy function_call chunk must be preserved.
        chunk_cont_raw = json.dumps({"choices": [{"delta": {"function_call": {"arguments": "{\"x\":1}"}}}]})
        chunk_cont_out = json.loads(wb_classic_content.clean_chunk(chunk_cont_raw))
        self.assertIn("function_call", chunk_cont_out["choices"][0]["delta"])

        chunk_empty_raw = json.dumps({"choices": [{"delta": {"function_call": {"name": "", "arguments": ""}}}]})
        self.assertEqual(wb_classic_content.clean_chunk(chunk_empty_raw), "")

        strip_cont = {"function_call": {"arguments": "{\"x\":1}"}}
        self.assertFalse(wb_classic_content._strip_empty_fc(strip_cont))
        self.assertIn("function_call", strip_cont)
        strip_empty = {"function_call": {"name": "", "arguments": ""}}
        self.assertTrue(wb_classic_content._strip_empty_fc(strip_empty))
        self.assertNotIn("function_call", strip_empty)

        # PR #193: _auth_headers includes X-Client-Device-ID; chat paths strip it.
        import types
        from unittest import mock
        acct = wb_raccoon.RaccoonAccount(
            {"uid": "rc-1", "access_token": "tok", "client_device_id": "dev-123"},
            types.SimpleNamespace(config={}),
        )
        auth_h = wb_raccoon._auth_headers(acct)
        self.assertEqual(auth_h.get("X-Client-Device-ID"), "dev-123")
        sdk_h = wb_raccoon._sdk_client_headers()
        self.assertNotIn("X-Client-Device-ID", sdk_h)

        captured_headers = {}
        def _fake_open(req, timeout, proxy):
            captured_headers.update({k.lower(): v for k, v in req.header_items()})
            raise RuntimeError("stop-after-capture")
        with mock.patch.object(wb_raccoon, "_open_request", side_effect=_fake_open):
            with self.assertRaises(RuntimeError):
                wb_raccoon._client_chat_once(acct, {"model": "m", "messages": []}, {}, "m")
        self.assertNotIn("x-client-device-id", captured_headers)

        # Massive JSON integer credit must return False instead of OverflowError.
        import wb_ledger
        self.assertFalse(wb_ledger._valid_review_marker({
            "request_id": "r1",
            "epoch": "e1",
            "ts_ms": 0,
            "reservation": {"key": "k1", "tokens": 1, "credit": 10**400},
        }))

if __name__ == "__main__":
    unittest.main()
