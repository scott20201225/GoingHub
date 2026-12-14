# -*- coding: utf-8 -*-
"""P0 优化可观测性与传输缓存测试：
  1. _dashboard() 命中缓存后零磁盘读取直出 gzip 字节，且 304 ETag 仍保持不变；
  2. POST /settings/rescue/reset 鉴权、清空 CONTENT_RESCUE 并回传最新 stats；
  3. record_upstream_usage() 将 _wb_fallback_from 落盘到 fallback_from 字段。

Run with: python tests/_test_p0_observability.py
"""
import builtins
import gzip
from http.server import ThreadingHTTPServer
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import wb_proxy as P


class _StubUpstream(object):
    def __init__(self, billed_model, fallback_from=None):
        self._wb_billed_model = billed_model
        if fallback_from is not None:
            self._wb_fallback_from = fallback_from


class P0ObservabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_accounts_dir = P.ACCOUNTS_DIR
        self._old_usage_dir = P.USAGE_DIR
        self._old_usage_log = P.USAGE_LOG
        self._old_dashboard = P.DASHBOARD_HTML
        self._old_pool = P.POOL
        P.ACCOUNTS_DIR = os.path.join(self.tmp.name, "accounts")
        P.USAGE_DIR = os.path.join(self.tmp.name, "usage")
        P.USAGE_LOG = os.path.join(P.USAGE_DIR, "usage.jsonl")
        os.makedirs(P.ACCOUNTS_DIR, exist_ok=True)
        os.makedirs(P.USAGE_DIR, exist_ok=True)
        with P._DASHBOARD_GZIP_LOCK:
            P._DASHBOARD_GZIP_CACHE.clear()
        P.CONTENT_RESCUE.reset()
        self.panel_tok = P.PANEL.create()

        self.fake_html = os.path.join(self.tmp.name, "dashboard.html")
        with open(self.fake_html, "wb") as fh:
            fh.write(
                b'<!doctype html><html data-ui-language="__WB_UI_LANGUAGE__" '
                b'data-gateway-realm="intl"><span id="headerRealmName">\xe5\x9b\xbd\xe9\x99\x85\xe7\x89\x88</span>'
                b'<body>' + (b"x" * 2048) + b"</body></html>"
            )
        P.DASHBOARD_HTML = self.fake_html
        P.POOL = None
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), P.Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        P.PANEL.revoke(self.panel_tok)
        P.CONTENT_RESCUE.reset()
        with P._DASHBOARD_GZIP_LOCK:
            P._DASHBOARD_GZIP_CACHE.clear()
        P.POOL = self._old_pool
        P.DASHBOARD_HTML = self._old_dashboard
        P.USAGE_LOG = self._old_usage_log
        P.USAGE_DIR = self._old_usage_dir
        P.ACCOUNTS_DIR = self._old_accounts_dir
        self.tmp.cleanup()

    def test_dashboard_cached_gzip_skips_disk_read_and_keeps_304(self):
        url = f"http://127.0.0.1:{self.port}/"
        # First gzip request reads DASHBOARD_HTML and warms _DASHBOARD_GZIP_CACHE
        req1 = urllib.request.Request(url, headers={"Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req1, timeout=5) as resp1:
            self.assertEqual(resp1.status, 200)
            self.assertEqual(resp1.headers.get("Content-Encoding"), "gzip")
            etag = resp1.headers.get("ETag")
            self.assertTrue(etag)
            html1 = gzip.decompress(resp1.read()).decode("utf-8")
            self.assertIn("<!doctype html>", html1)

        # Second gzip request without If-None-Match hits _dashboard_gzip_cached() -> 0 opens of DASHBOARD_HTML
        real_open = builtins.open
        opened_dashboard = []

        def spy_open(file, *args, **kwargs):
            if os.path.abspath(str(file)) == os.path.abspath(self.fake_html):
                opened_dashboard.append(file)
            return real_open(file, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=spy_open):
            req2 = urllib.request.Request(url, headers={"Accept-Encoding": "gzip"})
            with urllib.request.urlopen(req2, timeout=5) as resp2:
                self.assertEqual(resp2.status, 200)
                self.assertEqual(resp2.headers.get("Content-Encoding"), "gzip")
                html2 = gzip.decompress(resp2.read()).decode("utf-8")
                self.assertEqual(html2, html1)
        self.assertEqual(opened_dashboard, [], "cached gzip 200 must not re-read dashboard.html from disk")

        # 304 Not Modified stays intact
        req3 = urllib.request.Request(
            url, headers={"Accept-Encoding": "gzip", "If-None-Match": etag}
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx3:
            urllib.request.urlopen(req3, timeout=5)
        self.assertEqual(ctx3.exception.code, 304)
        ctx3.exception.close()

    def test_rescue_reset_endpoint_and_runtime_stats(self):
        P.CONTENT_RESCUE.remember("hash-a", 1)
        P.CONTENT_RESCUE.remember("hash-b", 2)
        view = P.runtime_settings_view()
        self.assertEqual(view["content_rescue"]["entries"], 2)

        # Unauthenticated POST /settings/rescue/reset -> 401
        req_unauth = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/settings/rescue/reset",
            data=b"{}", method="POST",
            headers={"Content-Type": "application/json"},
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx_u:
            urllib.request.urlopen(req_unauth, timeout=5)
        self.assertEqual(ctx_u.exception.code, 401)
        ctx_u.exception.close()

        # Authenticated reset clears cache and reports 0 entries
        req_ok = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/settings/rescue/reset",
            data=b"{}", method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Panel-Token": self.panel_tok,
            },
        )
        with urllib.request.urlopen(req_ok, timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(payload.get("ok"))
        self.assertEqual(payload["content_rescue"]["entries"], 0)
        self.assertTrue(P.CONTENT_RESCUE.is_empty())

    def test_record_upstream_usage_persists_fallback_from(self):
        upstream = _StubUpstream(billed_model="glm-5.3", fallback_from="deepseek-v4.1-flash-sg")
        P.record_upstream_usage(
            upstream,
            requested_model="deepseek-v4.1-flash",
            usage={"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
            stream=False,
            realm="intl",
        )
        with open(P.USAGE_LOG, encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["model"], "glm-5.3")
        self.assertEqual(rows[0]["requested_model"], "deepseek-v4.1-flash")
        self.assertEqual(rows[0]["fallback_from"], "deepseek-v4.1-flash-sg")


if __name__ == "__main__":
    unittest.main()
