# -*- coding: utf-8 -*-
"""入站 IP 黑名单校验、反代可信头解析与入口拦截测试。

Run with: python tests/_test_ip_blacklist.py
"""
from http.server import ThreadingHTTPServer
import ipaddress
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import wb_proxy as P
import wb_settings


class IpBlacklistUnitTests(unittest.TestCase):
    def test_parse_ip_blacklist_validation_and_canonicalization(self):
        cleaned = wb_settings.parse_ip_blacklist([
            " 203.0.113.5 ",
            "",
            "198.51.100.12/24",
            "2001:db8::1",
            "203.0.113.5",
        ])
        self.assertEqual(cleaned, ["203.0.113.5", "198.51.100.0/24", "2001:db8::1"])

        with self.assertRaises(ValueError) as ctx:
            wb_settings.parse_ip_blacklist(["10.0.0.1", "not-an-ip"])
        self.assertIn("第 2 项", str(ctx.exception))

        with self.assertRaises(ValueError):
            wb_settings.parse_ip_blacklist("10.0.0.1")

    def test_trusted_proxy_resolution_and_ipv4_mapped_matching(self):
        # Untrusted public peer cannot spoof X-Forwarded-For / X-Real-IP
        self.assertEqual(
            P.client_ip_of("198.51.100.44", {"X-Forwarded-For": "1.2.3.4", "X-Real-IP": "1.2.3.4"}),
            "198.51.100.44",
        )
        # Loopback peer honors X-Real-IP / first X-Forwarded-For
        self.assertEqual(
            P.client_ip_of("127.0.0.1", {"X-Forwarded-For": "203.0.113.9, 10.0.0.1"}),
            "203.0.113.9",
        )
        old_trusted = P.TRUSTED_PROXIES
        try:
            P.TRUSTED_PROXIES = [ipaddress.ip_network("10.0.0.0/8")]
            self.assertEqual(
                P.client_ip_of("10.1.2.3", {"X-Real-IP": "203.0.113.8"}),
                "203.0.113.8",
            )
        finally:
            P.TRUSTED_PROXIES = old_trusted

        with tempfile.TemporaryDirectory() as tmp:
            wb_settings.set_ip_blacklist(tmp, ["203.0.113.0/24"])
            P.invalidate_ip_blacklist_cache()
            self.assertTrue(P.ip_is_blacklisted("203.0.113.5", accounts_dir=tmp))
            self.assertTrue(P.ip_is_blacklisted("::ffff:203.0.113.5", accounts_dir=tmp))
            self.assertFalse(P.ip_is_blacklisted("203.0.114.5", accounts_dir=tmp))
            P.invalidate_ip_blacklist_cache()


class IpBlacklistHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_accounts_dir = P.ACCOUNTS_DIR
        self._old_pool = P.POOL
        self._old_api_key = P.API_KEY
        P.ACCOUNTS_DIR = self.tmp.name
        P.API_KEY = "test-secret-key"
        wb_settings.set_ip_blacklist(self.tmp.name, ["203.0.113.0/24"])
        P.invalidate_ip_blacklist_cache()
        self.panel_tok = P.PANEL.create()

        class _ExplodingPool(object):
            accounts = []

            def representative(self, realm=None):
                return None

            def count_ready(self, *a, **k):
                return 0

            def pick_for_session(self, *a, **k):
                raise AssertionError("blacklisted IP must not touch account pool")

        P.POOL = _ExplodingPool()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), P.Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        P.PANEL.revoke(self.panel_tok)
        P.API_KEY = self._old_api_key
        P.POOL = self._old_pool
        P.ACCOUNTS_DIR = self._old_accounts_dir
        P.invalidate_ip_blacklist_cache()
        self.tmp.cleanup()

    def _request(self, method, path, body=None, headers=None):
        hdrs = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data,
            method=method,
            headers=hdrs,
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8", "replace") or "{}")
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            exc.close()
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = {"raw": raw}
            return exc.code, parsed

    def test_blocked_ip_gets_403_without_hitting_pool_while_exempt_routes_stay_open(self):
        # API routes from blacklisted XFF -> 403 ip_blocked
        for method, path, body in (
            ("GET", "/v1/models", None),
            ("POST", "/v1/chat/completions", {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]}),
            ("OPTIONS", "/v1/models", None),
        ):
            code, payload = self._request(
                method, path, body=body,
                headers={"X-Forwarded-For": "203.0.113.42", "Authorization": "Bearer test-secret-key"},
            )
            self.assertEqual(code, 403, (method, path, payload))
            self.assertEqual((payload.get("error") or {}).get("type"), "ip_blocked")

        # Exempt routes stay reachable even from blacklisted IP
        code_h, _ = self._request("GET", "/health", headers={"X-Forwarded-For": "203.0.113.42"})
        self.assertNotEqual(code_h, 403)
        code_p, _ = self._request("GET", "/panel/status", headers={"X-Forwarded-For": "203.0.113.42"})
        self.assertEqual(code_p, 200)

        # Hot-reload via /settings/save: invalid CIDR rejected with 400
        code_bad, _ = self._request(
            "POST", "/settings/save",
            body={"ip_blacklist": ["bad-cidr"]},
            headers={"X-Panel-Token": self.panel_tok},
        )
        self.assertEqual(code_bad, 400)

        # Hot-reload clears blacklist -> requests stop getting ip_blocked
        code_ok, saved = self._request(
            "POST", "/settings/save",
            body={"ip_blacklist": []},
            headers={"X-Panel-Token": self.panel_tok},
        )
        self.assertEqual(code_ok, 200)
        self.assertEqual(saved.get("ip_blacklist"), [])
        code_after, _ = self._request(
            "GET", "/v1/models",
            headers={"X-Forwarded-For": "203.0.113.42", "Authorization": "Bearer test-secret-key"},
        )
        self.assertNotEqual(code_after, 403)


if __name__ == "__main__":
    unittest.main()
