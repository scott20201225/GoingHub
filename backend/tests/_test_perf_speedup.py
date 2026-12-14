# -*- coding: utf-8 -*-
"""Performance optimization regression suite:
  1. wb_pricing: markup_for() & runtime_overrides() use _file_key TTL cache
     and save_runtime_override() invalidates immediately via _forget_file_key.
  2. JSON gzip compression (> 2KB when Accept-Encoding includes gzip) +
     -gzip ETag 304 negotiation; small JSON or plain clients remain raw.
  3. /usage/recent cache stays valid while _recent_reply_stamp() matches
     (no 15s expiry), serves both watch=1 and non-watch requests, preserves
     no-ETag / no-revision semantics for non-watch, and invalidates on append.
  4. _start_usage_warmup() honors WB_USAGE_WARMUP=0 and runs cleanly enabled.
  5. dashboard.html loadAnalytics() dispatches sub-loaders before awaiting.

Run with: python tests/_test_perf_speedup.py
"""
import gzip
from http.server import ThreadingHTTPServer
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import wb_pricing
import wb_proxy as P


class PricingStatCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wb-perf-pricing-")
        wb_pricing.set_data_dir(self.tmp)

    def tearDown(self):
        wb_pricing.set_data_dir(None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_markup_and_overrides_hit_file_key_cache(self):
        with open(os.path.join(self.tmp, "pricing-markup.json"), "w", encoding="utf-8") as fh:
            json.dump({"m1": 1.5}, fh)
        with open(os.path.join(self.tmp, "pricing-overrides.json"), "w", encoding="utf-8") as fh:
            json.dump({"m1": "vendor/m1"}, fh)

        with wb_pricing._file_key_lock:
            wb_pricing._file_key_cache.clear()

        real_stat = os.stat
        stat_calls = []

        def counting_stat(path, *a, **kw):
            s = str(path)
            if s.endswith("pricing-markup.json") or s.endswith("pricing-overrides.json"):
                stat_calls.append(s)
            return real_stat(path, *a, **kw)

        with mock.patch("wb_pricing.os.stat", side_effect=counting_stat):
            for _ in range(50):
                self.assertEqual(wb_pricing.markup_for("m1"), 1.5)
                self.assertEqual(wb_pricing.runtime_overrides(), {"m1": "vendor/m1"})

        markup_stats = sum(1 for s in stat_calls if s.endswith("pricing-markup.json"))
        override_stats = sum(1 for s in stat_calls if s.endswith("pricing-overrides.json"))
        self.assertEqual(markup_stats, 1, f"expected 1 stat for markup, got {markup_stats}")
        self.assertEqual(override_stats, 1, f"expected 1 stat for overrides, got {override_stats}")

    def test_save_runtime_override_invalidates_file_key_immediately(self):
        self.assertEqual(wb_pricing.runtime_overrides(), {})
        wb_pricing.save_runtime_override("m2", "vendor/m2")
        self.assertEqual(wb_pricing.runtime_overrides(), {"m2": "vendor/m2"})


class ProxyGzipAndRecentCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_accounts_dir = P.ACCOUNTS_DIR
        self._old_usage_dir = P.USAGE_DIR
        self._old_usage_log = P.USAGE_LOG
        self._old_pool = P.POOL
        P.ACCOUNTS_DIR = os.path.join(self.tmp.name, "accounts")
        P.USAGE_DIR = os.path.join(self.tmp.name, "usage")
        P.USAGE_LOG = os.path.join(P.USAGE_DIR, "usage.jsonl")
        os.makedirs(P.ACCOUNTS_DIR, exist_ok=True)
        os.makedirs(P.USAGE_DIR, exist_ok=True)
        wb_pricing.set_data_dir(P.USAGE_DIR)
        P.POOL = None
        with P._recent_reply_lock:
            P._recent_replies.clear()
        with P._JSON_ETAG_BYTES_LOCK:
            P._JSON_ETAG_BYTES_CACHE.clear()
        with P._perf_lock:
            P._perf_cache.clear()
        with P._snap_lock:
            P._snap_cache.clear()
        self.panel_tok = P.PANEL.create()

        now = time.time()
        with open(P.USAGE_LOG, "w", encoding="utf-8") as fh:
            for i in range(40):
                row = {
                    "at": now - (40 - i) * 10,
                    "iso": "2026-11-30T14:00:00",
                    "model": f"model-{i % 4}",
                    "realm": "intl",
                    "total_tokens": 1000 + i,
                    "prompt_tokens": 700,
                    "completion_tokens": 300,
                    "reasoning_tokens": 0,
                    "cached_tokens": 100,
                    "credit": 1.25,
                    "error": False,
                    "outcome": "completed",
                    "account": f"acct_{i % 3}_secret",
                    "key": f"k{i % 2}",
                    "elapsed_ms": 500 + i,
                    "ttft_ms": 120,
                    "gen_ms": 380,
                }
                fh.write(json.dumps(row) + "\n")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), P.Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        P.PANEL.revoke(self.panel_tok)
        wb_pricing.set_data_dir(None)
        with P._recent_reply_lock:
            P._recent_replies.clear()
        with P._JSON_ETAG_BYTES_LOCK:
            P._JSON_ETAG_BYTES_CACHE.clear()
        P.POOL = self._old_pool
        P.USAGE_LOG = self._old_usage_log
        P.USAGE_DIR = self._old_usage_dir
        P.ACCOUNTS_DIR = self._old_accounts_dir
        self.tmp.cleanup()

    def _get(self, path, extra_headers=None):
        headers = {"X-Panel-Token": self.panel_tok}
        if extra_headers:
            headers.update(extra_headers)
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def test_large_json_gzip_and_304_negotiation(self):
        # Small endpoint should NOT compress even with Accept-Encoding: gzip
        st_s, hdr_s, body_s = self._get("/health", {"Accept-Encoding": "gzip"})
        self.assertEqual(st_s, 200)
        self.assertIsNone(hdr_s.get("Content-Encoding"))
        self.assertIn("ok", json.loads(body_s.decode("utf-8")))

        # /usage (> 2KB) with Accept-Encoding: gzip compresses and issues -gzip ETag
        st1, hdr1, body1 = self._get("/usage?realm=intl", {"Accept-Encoding": "gzip"})
        self.assertEqual(st1, 200)
        self.assertEqual(hdr1.get("Content-Encoding"), "gzip")
        self.assertEqual(hdr1.get("Vary"), "Accept-Encoding")
        etag_gz = hdr1.get("ETag")
        if etag_gz is None:
            st1, hdr1, body1 = self._get("/usage?realm=intl", {"Accept-Encoding": "gzip"})
            etag_gz = hdr1.get("ETag")
        self.assertTrue(etag_gz and etag_gz.endswith('-gzip"'), f"unexpected etag: {etag_gz}")
        payload_gz = json.loads(gzip.decompress(body1).decode("utf-8"))
        self.assertEqual(payload_gz["requests"], 40)

        # Conditional request with -gzip ETag -> 304
        st304, hdr304, body304 = self._get(
            "/usage?realm=intl", {"Accept-Encoding": "gzip", "If-None-Match": etag_gz}
        )
        self.assertEqual(st304, 304)
        self.assertEqual(body304, b"")
        self.assertEqual(hdr304.get("ETag"), etag_gz)

        # Plain client still gets uncompressed JSON without Vary/Content-Encoding
        st_p, hdr_p, body_p = self._get("/usage?realm=intl")
        self.assertEqual(st_p, 200)
        self.assertIsNone(hdr_p.get("Content-Encoding"))
        self.assertIsNone(hdr_p.get("Vary"))
        payload_plain = json.loads(body_p.decode("utf-8"))
        self.assertEqual(payload_plain, payload_gz)

    def test_recent_cache_persists_past_15s_and_invalidates_on_append(self):
        clock = [1000.0]
        with mock.patch("wb_proxy.time.monotonic", side_effect=lambda: clock[0]), \
             mock.patch("wb_proxy.recent_usage", wraps=P.recent_usage) as read_mock:
            st1, hdr1, b1 = self._get("/usage/recent?limit=20&realm=intl&page=1",
                                      {"Accept-Encoding": "gzip"})
            self.assertEqual(st1, 200)
            self.assertIsNone(hdr1.get("ETag"))
            self.assertEqual(hdr1.get("Content-Encoding"), "gzip")
            d1 = json.loads(gzip.decompress(b1).decode("utf-8"))
            self.assertNotIn("revision", d1)
            self.assertEqual(len(d1["rows"]), 20)
            self.assertEqual(read_mock.call_count, 1)

            # Advance clock well past old 15s TTL; same stamp must hit cache
            clock[0] += 120.0
            st2, _, b2 = self._get("/usage/recent?limit=20&realm=intl&page=1")
            self.assertEqual(st2, 200)
            d2 = json.loads(b2.decode("utf-8"))
            self.assertEqual(d2, d1)
            self.assertEqual(read_mock.call_count, 1)

            # watch=1 shares the exact same cache entry
            st3, hdr3, b3 = self._get("/usage/recent?limit=20&realm=intl&page=1&watch=1",
                                      {"Accept-Encoding": "gzip"})
            self.assertEqual(st3, 200)
            self.assertEqual(hdr3.get("Content-Encoding"), "gzip")
            d3 = json.loads(gzip.decompress(b3).decode("utf-8"))
            rev = d3["revision"]
            self.assertEqual(read_mock.call_count, 1)

            # Matching rev returns small unchanged JSON
            st4, hdr4, b4 = self._get(
                f"/usage/recent?limit=20&realm=intl&page=1&watch=1&rev={rev}",
                {"Accept-Encoding": "gzip"},
            )
            self.assertEqual(st4, 200)
            self.assertIsNone(hdr4.get("Content-Encoding"))
            self.assertEqual(json.loads(b4.decode("utf-8")), {"revision": rev, "unchanged": True})

            # Appending a new row invalidates stamp immediately
            with open(P.USAGE_LOG, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "at": time.time(), "iso": "2026-11-30T15:00:00",
                    "model": "new-model", "realm": "intl", "total_tokens": 99999,
                    "prompt_tokens": 1, "completion_tokens": 1, "reasoning_tokens": 0,
                    "cached_tokens": 0, "credit": 0.1, "error": False,
                    "outcome": "completed", "account": "acct_new",
                    "elapsed_ms": 100, "ttft_ms": 50, "gen_ms": 50,
                }) + "\n")
            st5, _, b5 = self._get("/usage/recent?limit=20&realm=intl&page=1")
            self.assertEqual(st5, 200)
            d5 = json.loads(b5.decode("utf-8"))
            self.assertEqual(d5["rows"][0]["model"], "new-model")
            self.assertEqual(read_mock.call_count, 2)


class WarmupAndDashboardTests(unittest.TestCase):
    def test_warmup_respects_env_and_runs_cleanly(self):
        with mock.patch.dict(os.environ, {"WB_USAGE_WARMUP": "0"}):
            self.assertIsNone(P._start_usage_warmup())
        with mock.patch.dict(os.environ, {"WB_USAGE_WARMUP": "1"}), \
             mock.patch("wb_proxy._run_usage_warmup") as runner:
            t = P._start_usage_warmup()
            self.assertIsNotNone(t)
            t.join(timeout=5)
            self.assertEqual(runner.call_count, 1)

    def test_dashboard_load_analytics_dispatches_in_parallel(self):
        html_path = os.path.join(ROOT, "frontend", "dashboard.html")
        with open(html_path, encoding="utf-8") as fh:
            src = fh.read()
        start = src.index("async function loadAnalytics(){")
        end = src.index("\n// ---", start)
        body = src[start:end]
        await_idx = body.index("await analyticsPromise")
        for sub in ("loadUsageSeries()", "loadRemainingUsage()", "loadCreditGrants()"):
            pos = body.index(sub)
            self.assertLess(pos, await_idx, f"{sub} should be dispatched before awaiting analytics")


if __name__ == "__main__":
    unittest.main()
