"""Tests for Linux 5.11.8 login/catalog header alignment, 401 catalog rotation, and inference_direct."""

import io
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import wb_accounts
import wb_classic_catalog
import wb_identity
import wb_media_client
import wb_proxy
import wb_settings


class _FakeResp:
    def __init__(self, obj):
        self._raw = json.dumps(obj).encode("utf-8")

    def read(self, n=-1):
        return self._raw if n < 0 else self._raw[:n]

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _make_acct(uid, realm="cn", access_token="a.b.c", refresh_token="r-tok", proxy="http://127.0.0.1:8888", accounts_dir="", product="workbuddy"):
    a = wb_accounts.Account({
        "uid": uid,
        "realm": realm,
        "product": product,
        "domain": "copilot.tencent.com",
        "accessToken": access_token,
        "refreshToken": refresh_token,
        "expiresAt": time.time() + 3600,
        "enabled": True,
        "proxy": proxy,
    })
    if accounts_dir:
        a.accounts_dir = accounts_dir
    return a


class LinuxLoginAndCatalogHeadersTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        wb_settings.save(self.tmp.name, {
            **wb_settings.load(self.tmp.name),
            "upstream": {**wb_settings.upstream_config(self.tmp.name), "client_platform": "linux"},
        })

    def test_poll_login_aligns_linux_headers_and_omits_device_token(self):
        pool = wb_accounts.AccountPool(self.tmp.name, log=lambda _m: None)
        pool.logins["st-lin"] = {
            "created": time.time(),
            "platform": "CLI",
            "realm": "cn",
            "proxy_slot": "",
            "proxy": "",
            "auto_slot": False,
            "device_token": "should-not-be-sent",
        }
        seen_token_headers = []
        seen_acct_headers = []

        def fake_http_json(url, method="GET", headers=None, **kwargs):
            seen_token_headers.append(dict(headers or {}))
            return {"code": 0, "data": {"accessToken": "x.y.z", "refreshToken": "r1", "domain": "copilot.tencent.com"}}

        def fake_urlopen(req, timeout=15):
            seen_acct_headers.append(dict(req.header_items()))
            return _FakeResp({"code": 0, "data": {"nickname": "lin"}})

        with mock.patch.object(wb_accounts, "http_json", side_effect=fake_http_json), \
             mock.patch.object(wb_accounts.urllib.request, "urlopen", side_effect=fake_urlopen), \
             mock.patch.object(wb_accounts, "jwt_uid", return_value="u-lin-1"), \
             mock.patch.object(wb_accounts.Account, "checkin"), \
             mock.patch.object(pool, "add"):
            res = pool.poll_login("st-lin")

        self.assertEqual(res["status"], "ok")
        self.assertEqual(len(seen_token_headers), 1)
        h = seen_token_headers[0]
        self.assertIn("5.11.8", h["User-Agent"])
        self.assertIn("2.176.0", h["User-Agent"])
        self.assertEqual(h["X-Client-Platform"], "linux")
        self.assertEqual(h["X-Client-Version"], "5.11.8")
        self.assertEqual(h["X-Device-Token-Error"], wb_identity.LINUX_DEVICE_TOKEN_ERROR)
        self.assertNotIn("X-Device-Token", h)

        self.assertEqual(len(seen_acct_headers), 1)
        ah = {k.lower(): v for k, v in seen_acct_headers[0].items()}
        self.assertIn("5.11.8", ah["user-agent"])
        self.assertEqual(ah["x-client-platform"], "linux")
        self.assertEqual(ah["x-device-token-error"], wb_identity.LINUX_DEVICE_TOKEN_ERROR)
        self.assertNotIn("x-device-token", ah)

    def test_remote_config_headers_uses_linux_ua_and_error_header(self):
        acct = _make_acct("u-rc-lin", accounts_dir=self.tmp.name)
        h = wb_classic_catalog.remote_config_headers(acct, "cn")
        self.assertIn("5.11.8", h["User-Agent"])
        self.assertIn("2.176.0", h["User-Agent"])
        self.assertEqual(h["X-Client-Platform"], "linux")
        self.assertEqual(h["X-Client-Version"], "5.11.8")
        self.assertEqual(h["X-Device-Token-Error"], wb_identity.LINUX_DEVICE_TOKEN_ERROR)


class Catalog401RotationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_fetch_remote_product_config_rotates_on_401_and_marks_revoked(self):
        pool = wb_accounts.AccountPool(self.tmp.name, log=lambda _m: None)
        dead = _make_acct("dead-1", access_token="dead-tok", refresh_token="dead-rt", accounts_dir=self.tmp.name)
        good = _make_acct("good-2", access_token="good-tok", refresh_token="good-rt", accounts_dir=self.tmp.name)
        pool.accounts = [dead, good]

        def fail_revoked_refresh():
            dead.refresh_revoked = True
            dead.last_auth_error = "12153 refresh token revoked"
            return False

        seen_tokens = []

        def fake_urlopen(req, timeout=10, proxy=""):
            auth = req.get_header("Authorization") or ""
            seen_tokens.append(auth)
            if "dead-tok" in auth:
                raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"revoked"))
            return _FakeResp({
                "data": {
                    "agents": [{"name": "cli", "models": ["deepseek-v4.1-flash"]}],
                    "models": [{"id": "deepseek-v4.1-flash", "credits": "x0.00"}],
                }
            })

        with mock.patch.object(wb_proxy, "POOL", pool), \
             mock.patch.object(wb_proxy, "ACCOUNTS_DIR", self.tmp.name), \
             mock.patch.object(wb_proxy, "persist_remote_catalog"), \
             mock.patch.object(wb_accounts, "prepare_refresh", return_value=fail_revoked_refresh), \
             mock.patch.object(wb_accounts, "urlopen", side_effect=fake_urlopen):
            parsed = wb_classic_catalog.fetch_remote_product_config("cn")

        self.assertIsNotNone(parsed)
        self.assertEqual(parsed[0], ["deepseek-v4.1-flash"])
        # Dead account hit only ONCE (no 2nd UA retry) and marked expired.
        self.assertEqual(seen_tokens.count("Bearer dead-tok"), 1)
        self.assertEqual(seen_tokens.count("Bearer good-tok"), 1)
        self.assertTrue(dead.token_expired)


class InferenceDirectTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_upstream_inference_direct_validation_and_persistence(self):
        self.assertFalse(wb_settings.upstream_config(self.tmp.name)["inference_direct"])
        with self.assertRaises(ValueError):
            wb_settings.validate_upstream_patch({"inference_direct": "yes"})
        cleaned = wb_settings.validate_upstream_patch({"inference_direct": True})
        self.assertEqual(cleaned, {"inference_direct": True})
        wb_settings.save(self.tmp.name, {
            **wb_settings.load(self.tmp.name),
            "upstream": {**wb_settings.upstream_config(self.tmp.name), "inference_direct": True},
        })
        self.assertTrue(wb_settings.upstream_config(self.tmp.name)["inference_direct"])

    def test_media_client_post_bypasses_proxy_when_inference_direct_while_get_keeps_proxy(self):
        wb_settings.save(self.tmp.name, {
            **wb_settings.load(self.tmp.name),
            "upstream": {**wb_settings.upstream_config(self.tmp.name), "inference_direct": True},
        })
        acct = _make_acct("u-med", proxy="http://127.0.0.1:9999", accounts_dir=self.tmp.name)
        seen_proxies = []

        def fake_open(req, timeout=10, proxy=""):
            seen_proxies.append((req.get_method(), proxy))
            return _FakeResp({"ok": True})

        with mock.patch.object(wb_media_client.wb_go_outbound, "urlopen",
                               side_effect=lambda req, kind="media", timeout=10, proxy="", fallback=None: fake_open(req, timeout, proxy)):
            wb_media_client._post(acct, "/v2/images/generations", {"prompt": "cat"}, 10, "image")
            wb_media_client._get_json(acct, "/v3/config", 10)

        self.assertEqual(seen_proxies, [("POST", ""), ("GET", "http://127.0.0.1:9999")])
        # Account's stored proxy stays untouched for login/refresh/checkin/tasks.
        self.assertEqual(acct.proxy, "http://127.0.0.1:9999")


class Legacy279ProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="wb-legacy-279-")
        self.addCleanup(self.tmp.cleanup)
        wb_settings.save(self.tmp.name, {
            **wb_settings.load(self.tmp.name),
            "desktop_chat_compat": True,
            "session_heartbeat": {"enabled": True},
            "upstream": {
                **wb_settings.upstream_config(self.tmp.name),
                "client_platform": "legacy_279",
                "device_token": "v3:must-not-be-sent",
            },
        })

    def test_validate_and_normalize_legacy_279_aliases(self):
        for raw in ("legacy_279", "legacy", "v2.7.9", "2.7.9", "5.11.3"):
            self.assertEqual(wb_settings.normalize_client_platform(raw), "legacy_279")
            self.assertEqual(
                wb_settings.validate_upstream_patch({"client_platform": raw})["client_platform"],
                "legacy_279",
            )
        with self.assertRaises(ValueError):
            wb_settings.validate_upstream_patch({"client_platform": "unknown_os"})

    def test_chat_login_refresh_catalog_and_checkin_match_v279(self):
        import wb_identity
        import wb_classic_catalog
        import wb_classic_upstream
        import wb_proxy

        acct = _make_acct("u-leg", accounts_dir=self.tmp.name)
        acct.device_token = "v3:must-not-be-sent"
        with mock.patch.object(wb_identity, "_identity_os", return_value="linux"):
            hdrs = acct.headers(purpose="chat")
            self.assertEqual(hdrs["X-Client-Version"], "5.11.3")
            self.assertEqual(hdrs["X-IDE-Version"], "5.11.3")
            self.assertEqual(hdrs["User-Agent"], "WorkBuddy/5.11.3 WorkBuddy/5.11.3 CLI/2.176.0")
            self.assertEqual(hdrs["X-Domain"], "copilot.tencent.com")
            self.assertEqual(hdrs["X-Client-Platform"], "linux")
            for absent in ("X-Device-Token", "X-Device-Token-Error", "X-Auth-Method",
                           "X-Userinfo", "X-Feature-Module", "baggage", "x-stainless-lang", "X-B3-ParentSpanId"):
                self.assertNotIn(absent, hdrs)
            self.assertEqual(wb_identity.checkin_ua("cn", accounts_dir=self.tmp.name), "WorkBuddy/5.11.3")

            cat_hdrs = wb_classic_catalog.remote_config_headers(acct, "cn")
            self.assertEqual(cat_hdrs["User-Agent"], "WorkBuddy/5.11.3 WorkBuddy/5.11.3 CLI/2.176.0")
            self.assertNotIn("X-Device-Token", cat_hdrs)
            self.assertNotIn("X-Device-Token-Error", cat_hdrs)

            # Scope isolation: intl / vscode are untouched; CN CLI follows legacy_279.
            intl = _make_acct("u-intl", realm="intl", accounts_dir=self.tmp.name)
            self.assertEqual(intl.headers(purpose="chat")["X-Client-Version"], wb_identity.DESKTOP_VERSION_INTL)
            cli = _make_acct("u-cli", product="cli", accounts_dir=self.tmp.name)
            cli_hdrs = cli.headers(purpose="chat")
            self.assertEqual(cli_hdrs["X-Domain"], "copilot.tencent.com")
            self.assertEqual(cli_hdrs["X-IDE-Version"], "2.168.2")
            vscode = _make_acct("u-vsc", product="vscode", accounts_dir=self.tmp.name)
            self.assertEqual(vscode.headers(purpose="chat")["X-Domain"], "www.workbuddy.cn")

        # Login must use WorkBuddy/5.11.3 and omit X-Device-Token & X-Device-Id even if heartbeat is on.
        pool = wb_accounts.AccountPool(self.tmp.name)
        login_calls = []

        def fake_http(url, data=None, method="GET", headers=None, **kwargs):
            login_calls.append((method, url, dict(headers or {})))
            if "auth/state" in url:
                return {"code": 0, "data": {"state": "st-leg", "authUrl": "https://example.invalid/login"}}
            return {"code": 11217, "msg": "pending"}

        with mock.patch.object(wb_accounts, "http_json", side_effect=fake_http):
            pool._start_login("cn", "workbuddy", "", "", False)
            pool.poll_login("st-leg")
        self.assertEqual(len(login_calls), 2)
        for _m, _u, h in login_calls:
            self.assertEqual(h["User-Agent"], "WorkBuddy/5.11.3")
            self.assertNotIn("X-Device-Token", h)
            self.assertNotIn("X-Device-Token-Error", h)
            self.assertNotIn("X-Device-Id", h)

        # Refresh must hit copilot.tencent.com with X-Domain=copilot.tencent.com and no X-Device-Token.
        seen_refresh = []

        def fake_refresh(url, data=None, method="POST", headers=None, **kwargs):
            seen_refresh.append((url, dict(headers or {})))
            return {"code": 0, "data": {"accessToken": "tok-new", "refreshToken": "rt-new"}}

        acct.refresh_token = "rt-old"
        with mock.patch.object(wb_accounts, "http_json", side_effect=fake_refresh), \
             mock.patch.object(wb_accounts, "_refresh_journal_write", return_value=None):
            acct._refresh_locked()
        self.assertEqual(len(seen_refresh), 1)
        r_url, r_hdrs = seen_refresh[0]
        self.assertTrue(r_url.startswith("https://copilot.tencent.com/"))
        self.assertEqual(r_hdrs["X-Domain"], "copilot.tencent.com")
        self.assertEqual(r_hdrs["User-Agent"], "WorkBuddy/5.11.3")
        self.assertNotIn("X-Device-Token", r_hdrs)
        self.assertNotIn("X-B3-ParentSpanId", r_hdrs)

        # Classic chat request body in legacy_279 must NOT inject extra_vars / cache_retention / gzip.
        captured_chat = []

        class _PoolStub:
            def __init__(self, a):
                self.a = a
                self.affinity = type("Aff", (), {"bind": lambda *a: None, "unbind": lambda *a: None, "demote": lambda *a: None, "recent": lambda *a: []})()
            def count_ready(self, *a, **kw): return 1
            def pick_for_session(self, **kw): return None if kw.get("exclude") else self.a
            def list_public(self): return []
            def apply_daily_token_limit(self, *a, **kw): return {}
            def apply_daily_credit_limit(self, *a, **kw): return {}
            def apply_model_daily_token_limit(self, *a, **kw): return {}
            def apply_reserve_credits(self, *a, **kw): return {}
            def apply_remaining_weights(self, w=None): return w or {}

        def fake_urlopen(req, timeout=30, proxy="", **kwargs):
            captured_chat.append((req.data, dict(req.header_items())))
            return _FakeResp({"ok": True})

        saved_pool = wb_proxy.POOL
        saved_dir = wb_proxy.ACCOUNTS_DIR
        wb_proxy.POOL = _PoolStub(acct)
        wb_proxy.ACCOUNTS_DIR = self.tmp.name
        try:
            with mock.patch.object(wb_accounts, "urlopen", side_effect=fake_urlopen), \
                 mock.patch.object(wb_classic_upstream.wb_go_outbound, "_control", None):
                resp, _a, _e = wb_proxy.open_upstream(
                    {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
                    target_realm="cn",
                )
                resp.close()
        finally:
            wb_proxy.POOL = saved_pool
            wb_proxy.ACCOUNTS_DIR = saved_dir
        raw_body, req_hdrs = captured_chat[0]
        lower_hdrs = {k.lower(): v for k, v in req_hdrs.items()}
        self.assertNotEqual(lower_hdrs.get("content-encoding"), "gzip")
        sent = json.loads(raw_body.decode("utf-8"))
        self.assertNotIn("extra_vars", sent)
        self.assertNotIn("cache_retention", sent)

    def test_cn_linux_body_harness_version_is_2176(self):
        import gzip
        import wb_classic_upstream
        import wb_proxy

        wb_settings.save(self.tmp.name, {
            **wb_settings.load(self.tmp.name),
            "upstream": {**wb_settings.upstream_config(self.tmp.name), "client_platform": "linux"},
        })
        acct = _make_acct("u-lin-hv", accounts_dir=self.tmp.name)
        captured = []

        class _PoolStub:
            def __init__(self, a):
                self.a = a
                self.affinity = type("Aff", (), {"bind": lambda *a: None, "unbind": lambda *a: None, "demote": lambda *a: None, "recent": lambda *a: []})()
            def count_ready(self, *a, **kw): return 1
            def pick_for_session(self, **kw): return None if kw.get("exclude") else self.a
            def list_public(self): return []
            def apply_daily_token_limit(self, *a, **kw): return {}
            def apply_daily_credit_limit(self, *a, **kw): return {}
            def apply_model_daily_token_limit(self, *a, **kw): return {}
            def apply_reserve_credits(self, *a, **kw): return {}
            def apply_remaining_weights(self, w=None): return w or {}

        def fake_urlopen(req, timeout=30, proxy="", **kwargs):
            captured.append((req.data, dict(req.header_items())))
            return _FakeResp({"ok": True})

        saved_pool = wb_proxy.POOL
        saved_dir = wb_proxy.ACCOUNTS_DIR
        wb_proxy.POOL = _PoolStub(acct)
        wb_proxy.ACCOUNTS_DIR = self.tmp.name
        try:
            with mock.patch.object(wb_accounts, "urlopen", side_effect=fake_urlopen), \
                 mock.patch.object(wb_classic_upstream.wb_go_outbound, "_control", None):
                resp, _a, _e = wb_proxy.open_upstream(
                    {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
                    target_realm="cn",
                )
                resp.close()
        finally:
            wb_proxy.POOL = saved_pool
            wb_proxy.ACCOUNTS_DIR = saved_dir
        raw_body, _req_hdrs = captured[0]
        sent = json.loads(gzip.decompress(raw_body).decode("utf-8"))
        hm = json.loads(sent["extra_vars"]["harnessMetadata"])
        self.assertEqual(hm["harnessVersion"], "2.176.0")

    def test_legacy_279_covers_cn_cli_account(self):
        import gzip
        import wb_classic_upstream
        import wb_proxy

        wb_settings.save(self.tmp.name, {
            **wb_settings.load(self.tmp.name),
            "upstream": {
                **wb_settings.upstream_config(self.tmp.name),
                "client_platform": "legacy_279",
                "device_token_strict": True,
                "device_token": "v3:must-not-send-cli-legacy",
            },
        })
        acct = _make_acct("u-cli-leg", product="cli", accounts_dir=self.tmp.name)
        acct.device_token = "v3:must-not-send-cli-legacy"
        self.assertTrue(wb_identity.cn_legacy_279_enabled(self.tmp.name, "cn", "cli"))
        self.assertEqual(wb_accounts.device_token_gate_block_reason(self.tmp.name, acct), "")

        hdrs = acct.headers(purpose="chat", model="deepseek-v4.1-flash")
        self.assertEqual(hdrs.get("X-IDE-Version"), "2.168.2")
        self.assertEqual(hdrs.get("User-Agent"), "CLI/2.168.2 CodeBuddy/2.168.2")
        self.assertEqual(hdrs.get("x-stainless-package-version"), "6.25.0")
        self.assertEqual(hdrs.get("X-Domain"), "copilot.tencent.com")
        self.assertNotIn("X-Agent-Core", hdrs)
        self.assertNotIn("X-Device-Token", hdrs)
        self.assertNotIn("X-Device-Token-Error", hdrs)

        captured_chat = []

        class _PoolStub:
            def __init__(self, a):
                self.a = a
                self.affinity = type("Aff", (), {"bind": lambda *a: None, "unbind": lambda *a: None, "demote": lambda *a: None, "recent": lambda *a: []})()
            def count_ready(self, *a, **kw): return 1
            def pick_for_session(self, **kw): return None if kw.get("exclude") else self.a
            def list_public(self): return []
            def apply_daily_token_limit(self, *a, **kw): return {}
            def apply_daily_credit_limit(self, *a, **kw): return {}
            def apply_model_daily_token_limit(self, *a, **kw): return {}
            def apply_reserve_credits(self, *a, **kw): return {}
            def apply_remaining_weights(self, w=None): return w or {}

        def fake_urlopen(req, timeout=30, proxy="", **kwargs):
            captured_chat.append((req.data, dict(req.header_items())))
            return _FakeResp({"ok": True})

        saved_pool = wb_proxy.POOL
        saved_dir = wb_proxy.ACCOUNTS_DIR
        wb_proxy.POOL = _PoolStub(acct)
        wb_proxy.ACCOUNTS_DIR = self.tmp.name
        try:
            with mock.patch.object(wb_accounts, "urlopen", side_effect=fake_urlopen), \
                 mock.patch.object(wb_classic_upstream.wb_go_outbound, "_control", None):
                resp, _a, _e = wb_proxy.open_upstream(
                    {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
                    target_realm="cn",
                )
                resp.close()
        finally:
            wb_proxy.POOL = saved_pool
            wb_proxy.ACCOUNTS_DIR = saved_dir

        raw_body, req_hdrs = captured_chat[0]
        lower_hdrs = {k.lower(): v for k, v in req_hdrs.items()}
        self.assertEqual(lower_hdrs.get("content-encoding"), "gzip")
        sent = json.loads(gzip.decompress(raw_body).decode("utf-8"))
        self.assertEqual(sent.get("cache_retention"), "long")
        self.assertNotIn("extra_vars", sent)

        captured_ref = []
        def fake_ref(req, timeout=30, proxy="", **kwargs):
            captured_ref.append(dict(req.header_items()))
            return _FakeResp({"code": 0, "data": {"accessToken": "new-tok", "expiresIn": 3600}})
        with mock.patch.object(wb_accounts, "urlopen", side_effect=fake_ref):
            acct.refresh()
        ref_hdrs = {k.lower(): v for k, v in captured_ref[0].items()}
        self.assertEqual(ref_hdrs.get("user-agent"), "WorkBuddy/5.11.3")
        self.assertEqual(ref_hdrs.get("x-domain"), "copilot.tencent.com")
        self.assertNotIn("x-device-token", ref_hdrs)


class DeviceTokenStrictAndPriceTagTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="wb-306-310-")
        self.addCleanup(self.tmp.cleanup)
        wb_accounts.clear_device_token_cache()
        self.addCleanup(wb_accounts.clear_device_token_cache)

    def test_device_token_strict_blocks_missing_and_stale_and_exempts_special_modes(self):
        self.assertFalse(wb_settings.upstream_config(self.tmp.name)["device_token_strict"])
        with self.assertRaises(ValueError):
            wb_settings.validate_upstream_patch({"device_token_strict": "yes"})
        wb_settings.set_upstream_config(self.tmp.name, {"device_token_strict": True})

        acct = _make_acct("u-strict", accounts_dir=self.tmp.name)
        # Missing token blocks with non-empty reason.
        self.assertIn("missing X-Device-Token", wb_accounts.device_token_gate_block_reason(self.tmp.name, acct))

        # Stale (>300s) pushed token blocks.
        import time as _t
        state_path = wb_accounts._pushed_device_token_path(self.tmp.name)
        with open(state_path, "w", encoding="utf-8") as fh:
            json.dump({"global": None, "accounts": {
                "u-strict": {
                    "token": "v3:stale-token-value-123456",
                    "updated_at": _t.time() - 400,
                    "expires_at": _t.time() + 600,
                }
            }}, fh)
        wb_accounts.clear_device_token_cache()
        self.assertIn("stale", wb_accounts.device_token_gate_block_reason(self.tmp.name, acct))

        # Fresh pushed token passes.
        with open(state_path, "w", encoding="utf-8") as fh:
            json.dump({"global": None, "accounts": {
                "u-strict": {
                    "token": "v3:fresh-token-value-123456",
                    "updated_at": _t.time() - 10,
                    "expires_at": _t.time() + 600,
                }
            }}, fh)
        wb_accounts.clear_device_token_cache()
        self.assertEqual(wb_accounts.device_token_gate_block_reason(self.tmp.name, acct), "")

        # Exemptions: intl, enterprise, static API key, legacy_279, linux.
        os.remove(state_path)
        wb_accounts.clear_device_token_cache()
        self.assertEqual(wb_accounts.device_token_gate_block_reason(
            self.tmp.name, _make_acct("u-intl", realm="intl", accounts_dir=self.tmp.name)), "")
        ent = _make_acct("u-ent", accounts_dir=self.tmp.name)
        ent.enterprise_id = "ent-1"
        self.assertEqual(wb_accounts.device_token_gate_block_reason(self.tmp.name, ent), "")
        ak = _make_acct("u-ak", access_token="ck_secret", accounts_dir=self.tmp.name)
        ak.is_api_key = True
        self.assertEqual(wb_accounts.device_token_gate_block_reason(self.tmp.name, ak), "")
        wb_settings.set_upstream_config(self.tmp.name, {"client_platform": "legacy_279"})
        self.assertEqual(wb_accounts.device_token_gate_block_reason(self.tmp.name, acct), "")
        wb_settings.set_upstream_config(self.tmp.name, {"client_platform": "linux"})
        self.assertEqual(wb_accounts.device_token_gate_block_reason(self.tmp.name, acct), "")

        # open_upstream raises PinnedAccountError(503) without cooling account.
        wb_settings.set_upstream_config(self.tmp.name, {"client_platform": ""})
        import wb_classic_upstream
        class _PoolStub:
            def __init__(self, a):
                self.a = a
                self.affinity = type("Aff", (), {"bind": lambda *a: None, "unbind": lambda *a: None, "demote": lambda *a: None, "recent": lambda *a: []})()
            def count_ready(self, *a, **kw): return 1
            def pick_for_session(self, **kw): return None if kw.get("exclude") else self.a
            def list_public(self): return []
            def apply_daily_token_limit(self, *a, **kw): return {}
            def apply_daily_credit_limit(self, *a, **kw): return {}
            def apply_model_daily_token_limit(self, *a, **kw): return {}
            def apply_reserve_credits(self, *a, **kw): return {}
            def apply_remaining_weights(self, w=None): return w or {}
        saved_pool = wb_proxy.POOL
        saved_dir = wb_proxy.ACCOUNTS_DIR
        wb_proxy.POOL = _PoolStub(acct)
        wb_proxy.ACCOUNTS_DIR = self.tmp.name
        try:
            with mock.patch.object(wb_classic_upstream.wb_go_outbound, "_control", None):
                with self.assertRaises(wb_proxy.PinnedAccountError) as cm:
                    wb_proxy.open_upstream(
                        {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
                        target_realm="cn",
                    )
            self.assertEqual(cm.exception.status, 503)
            self.assertEqual(acct.cooldown_until, 0)
        finally:
            wb_proxy.POOL = saved_pool
            wb_proxy.ACCOUNTS_DIR = saved_dir

    def test_catalog_price_fields_and_optional_name_tag(self):
        saved_dir = wb_proxy.ACCOUNTS_DIR
        wb_proxy.ACCOUNTS_DIR = self.tmp.name
        try:
            wb_settings.set_model_name_price_tag(self.tmp.name, False)
            free_item = wb_classic_catalog.model_entry(
                "hy4.1-flash", {"name": "Hy4.1 flash", "credits": "x0.00"}, realm="cn")
            paid_item = wb_classic_catalog.model_entry(
                "hy4.1-flash-paid", {"name": "Hy4.1 flash", "credits": "x0.21"}, realm="cn")
            self.assertTrue(free_item["is_free"])
            self.assertTrue(free_item["isFree"])
            self.assertEqual(free_item["price_factor"], 0.0)
            self.assertEqual(free_item["priceFactor"], 0.0)
            self.assertEqual(free_item["name"], "Hy4.1 flash")
            self.assertFalse(paid_item["is_free"])
            self.assertFalse(paid_item["isFree"])
            self.assertAlmostEqual(paid_item["price_factor"], 0.21)
            self.assertAlmostEqual(paid_item["priceFactor"], 0.21)
            self.assertEqual(paid_item["name"], "Hy4.1 flash")

            wb_settings.set_model_name_price_tag(self.tmp.name, True)
            free_tagged = wb_classic_catalog.model_entry(
                "hy4.1-flash", {"name": "Hy4.1 flash", "credits": "x0.00"}, realm="cn")
            paid_tagged = wb_classic_catalog.model_entry(
                "hy4.1-flash-paid", {"name": "Hy4.1 flash", "credits": "x0.21"}, realm="cn")
            self.assertEqual(free_tagged["name"], "Hy4.1 flash (免费)")
            self.assertEqual(paid_tagged["name"], "Hy4.1 flash (×0.21)")
        finally:
            wb_proxy.ACCOUNTS_DIR = saved_dir


if __name__ == "__main__":
    unittest.main()
