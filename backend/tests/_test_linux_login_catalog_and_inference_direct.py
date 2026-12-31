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

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _make_acct(uid, realm="cn", access_token="a.b.c", refresh_token="r-tok", proxy="http://127.0.0.1:8888", accounts_dir=""):
    a = wb_accounts.Account({
        "uid": uid,
        "realm": realm,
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


if __name__ == "__main__":
    unittest.main()
