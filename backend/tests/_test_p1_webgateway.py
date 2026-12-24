# -*- coding: utf-8 -*-
"""Regression tests for Batch 5 WebGateway P1 fixes."""
import email.utils
import gzip
import io
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.request
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "backend"))

import wb_webtools as W
import wb_webgateway as gw
from wb_webgateway import ir
from wb_webgateway.providers import agentic as agentic_provider
from wb_webgateway.providers import workbuddy as wbp
from wb_webgateway.registry import Registry


class FakeResp(object):
    def __init__(self, body=b"", content_type="text/html", encoding=""):
        self._body = body
        self._pos = 0
        self.status = 200
        self.headers = {"Content-Type": content_type}
        if encoding:
            self.headers["Content-Encoding"] = encoding

    def read(self, n=-1):
        if n is None or n < 0:
            data = self._body[self._pos:]
            self._pos = len(self._body)
            return data
        data = self._body[self._pos:self._pos + n]
        self._pos += len(data)
        return data

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener(object):
    def __init__(self, response):
        self.response = response

    def open(self, req, timeout=None):
        return self.response


class PinnedConnectionTests(unittest.TestCase):
    def test_http_connection_connects_to_pinned_ip_with_original_host(self):
        conn = W._PinnedHTTPConnection(
            "example.com", port=80, pinned_ip="93.184.216.34", pinned_port=80)
        sock = mock.Mock()
        with mock.patch.object(W.socket, "create_connection", return_value=sock) as create:
            conn.connect()
        create.assert_called_once_with(("93.184.216.34", 80), conn.timeout, None)
        self.assertEqual(conn.host, "example.com")
        self.assertIs(conn.sock, sock)

    def test_https_connection_keeps_sni_host_and_pins_ip(self):
        conn = W._PinnedHTTPSConnection(
            "example.com", port=443, pinned_ip="93.184.216.34", pinned_port=443)
        raw = mock.Mock()
        wrapped = mock.Mock()
        conn._context = mock.Mock()
        conn._context.wrap_socket.return_value = wrapped
        with mock.patch.object(W.socket, "create_connection", return_value=raw) as create:
            conn.connect()
        create.assert_called_once_with(("93.184.216.34", 443), conn.timeout, None)
        conn._context.wrap_socket.assert_called_once_with(raw, server_hostname="example.com")
        self.assertIs(conn.sock, wrapped)

    def test_pinned_target_resolves_once_and_rejects_non_public(self):
        calls = []

        def fake_gai(host, port=None, *args, **kwargs):
            calls.append(host)
            if len(calls) == 1:
                return [(2, 1, 6, "", ("93.184.216.34", 0))]
            return [(2, 1, 6, "", ("127.0.0.1", 0))]

        req = urllib.request.Request("https://rebind.example/x")
        with mock.patch.object(W.socket, "getaddrinfo", side_effect=fake_gai):
            host, port, ip = W._pinned_target(req)
        self.assertEqual((host, port, ip), ("rebind.example", 443, "93.184.216.34"))
        self.assertEqual(len(calls), 1, "handler must resolve once and pin the address")

        with mock.patch.object(W.socket, "getaddrinfo",
                               return_value=[(2, 1, 6, "", ("127.0.0.1", 0))]):
            with self.assertRaises(urllib.error.URLError):
                W._pinned_target(urllib.request.Request("https://private.example/x"))


class GzipBombTests(unittest.TestCase):
    def test_gzip_decompression_is_bounded_by_max_bytes(self):
        bomb = gzip.compress(b"A" * (2 * 1024 * 1024))
        opener = FakeOpener(FakeResp(bomb, encoding="gzip"))
        with mock.patch.object(W.urllib.request, "build_opener", return_value=opener):
            raw, _status, _ctype, _charset = W._open_url(
                "https://example.com/bomb", max_bytes=4096)
        self.assertEqual(len(raw), 4096)
        self.assertEqual(raw, b"A" * 4096)


class ProxyOpenerTests(unittest.TestCase):
    def test_socks5_proxy_uses_socks_aware_opener_and_keeps_no_redirect(self):
        opener = wbp._opener_for_proxy("socks5://127.0.0.1:1080")
        kinds = [type(h).__name__ for h in opener.handlers]
        self.assertIn("Socks5HTTPSHandler", kinds)
        self.assertIn("Socks5HTTPHandler", kinds)
        self.assertIn("_NoRedirect", kinds)

    def test_http_proxy_still_uses_proxy_handler(self):
        opener = wbp._opener_for_proxy("http://127.0.0.1:3128")
        kinds = [type(h).__name__ for h in opener.handlers]
        self.assertIn("ProxyHandler", kinds)
        self.assertIn("_NoRedirect", kinds)


class WorkbuddyFetchPagingTests(unittest.TestCase):
    def setUp(self):
        self.provider = wbp.WorkbuddyProvider()

    def test_fetch_honors_start_index_and_requests_cover_range(self):
        content = "".join(chr(65 + (i % 26)) for i in range(500))
        seen = []

        def fake_call(path, body, entry, ctx):
            seen.append(body)
            return {"url": "https://example.com/page", "content": content}

        with mock.patch.object(self.provider, "_call", side_effect=fake_call):
            item = self.provider.fetch({
                "url": "https://example.com/page",
                "start_index": 10,
                "max_chars": 50,
            }, {})
        self.assertEqual(seen[0]["max_length"], 1000)
        self.assertGreaterEqual(seen[0]["max_length"], 10 + 50)
        self.assertEqual(item["content"], content[10:60])
        self.assertTrue(item["content_truncated"])
        self.assertEqual(item["next_start_index"], 60)

    def test_fetch_detects_truncation_at_exact_max_length(self):
        content = "x" * 20000
        with mock.patch.object(self.provider, "_call",
                               return_value={"url": "https://example.com/long",
                                             "content": content}):
            item = self.provider.fetch({"url": "https://example.com/long",
                                        "max_chars": 20000}, {})
        self.assertEqual(len(item["content"]), 20000)
        self.assertTrue(item["content_truncated"])
        self.assertEqual(item["next_start_index"], 20000)

    def test_fetch_short_page_is_not_truncated(self):
        content = "short page"
        with mock.patch.object(self.provider, "_call",
                               return_value={"url": "https://example.com/s",
                                             "content": content}):
            item = self.provider.fetch({"url": "https://example.com/s",
                                        "max_chars": 20000}, {})
        self.assertEqual(item["content"], content)
        self.assertFalse(item["content_truncated"])
        self.assertIsNone(item["next_start_index"])


class FakeSearchProvider(object):
    def __init__(self, name, rows):
        self.name = name
        self.kind = frozenset({"search"})
        self.rows = rows
        self.requests = []
        self.calls = 0

    def search(self, req, ctx):
        self.calls += 1
        self.requests.append(dict(req))
        return list(self.rows)


def _search_cfg(*providers):
    entries = []
    for idx, provider in enumerate(providers):
        entries.append({
            "name": provider.name, "enabled": True, "priority": 10 + idx,
            "fallback": True, "realm": None, "allowed_uids": None,
            "max_results": 5, "freshness": "", "timeout_ms": 20000,
        })
    return {"enabled": True, "inject_protocols": [],
            "endpoints": {"search": True, "fetch": True, "search_fetch": True},
            "search_providers": entries, "fetch_providers": [],
            "qps": 5, "web_search_mode": "multi"}


class DomainFilterAndExecuteToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="wb-p1-web-")
        self.prev_registry = gw._REGISTRY

    def tearDown(self):
        gw.install(self.prev_registry)
        self.tmp.cleanup()

    def test_registry_filters_allowed_and_blocked_domains_with_suffix_match(self):
        provider = FakeSearchProvider("primary", [
            ir.result_item("Good", "https://good.example/a"),
            ir.result_item("Sub", "https://sub.good.example/b"),
            ir.result_item("Evil", "https://evil.example/c"),
            ir.result_item("Lookalike", "https://notgood.example/d"),
        ])
        registry = Registry(accounts_dir=None)
        registry.register(provider)
        cfg = _search_cfg(provider)

        blocked = registry.search({"query": "abc", "blocked_domains": ["evil.example"]}, cfg)
        self.assertEqual([r["url"] for r in blocked["results"]], [
            "https://good.example/a", "https://sub.good.example/b",
            "https://notgood.example/d"])
        self.assertEqual(blocked["providers"], ["primary"])

        allowed = registry.search({"query": "abc", "allowed_domains": ["good.example"]}, cfg)
        self.assertEqual([r["url"] for r in allowed["results"]], [
            "https://good.example/a", "https://sub.good.example/b"])

        # Mixed provider output: disallowed rows are never returned.
        self.assertNotIn("evil.example", json.dumps(blocked["results"]))

    def test_registry_skips_provider_when_all_results_filtered(self):
        bad = FakeSearchProvider("bad", [ir.result_item("Evil", "https://blocked.example/x")])
        good = FakeSearchProvider("good", [ir.result_item("Good", "https://ok.example/y")])
        registry = Registry(accounts_dir=None)
        registry.register(bad)
        registry.register(good)
        cfg = _search_cfg(bad, good)
        result = registry.search({"query": "abc", "blocked_domains": ["blocked.example"]}, cfg)
        self.assertEqual(bad.calls, 1)
        self.assertEqual(good.calls, 1)
        self.assertEqual([r["url"] for r in result["results"]], ["https://ok.example/y"])
        self.assertEqual(result["providers"], ["good"])

    def test_local_engines_filters_blocked_domains_and_time_range_before_success(self):
        W.reset_state()
        now = time.time()
        old_date = email.utils.formatdate(now - 10 * 86400, usegmt=True)
        new_date = email.utils.formatdate(now - 3600, usegmt=True)

        def fake_run(name, query, n, timeout):
            if name == "duckduckgo":
                return {"state": "ok", "detail": "", "results": [
                    {"title": "Blocked", "url": "https://blocked.example/a", "snippet": "x"},
                    {"title": "Old", "url": "https://news.example/old", "snippet": "x",
                     "published_date": old_date},
                ]}
            return {"state": "ok", "detail": "", "results": [
                {"title": "New", "url": "https://news.example/new", "snippet": "x",
                 "published_date": new_date},
            ]}

        calls = []

        def wrapped(name, query, n, timeout):
            calls.append(name)
            return fake_run(name, query, n, timeout)

        with mock.patch.object(W, "_run_engine", side_effect=wrapped), \
                mock.patch.object(W, "CACHE_TTL", 0.0), \
                mock.patch.object(W, "MIN_INTERVAL", 0.0):
            out = W.web_search_results(
                "filter probe delta 99", 5,
                blocked_domains=["blocked.example"], time_range="week")
        self.assertTrue(out.get("ok"), out)
        self.assertEqual([r["url"] for r in out["results"]], ["https://news.example/new"])
        self.assertEqual(calls[:2], ["duckduckgo", "bing"])

    def test_agentic_provider_filters_domain_results(self):
        account = SimpleNamespace(uid="u1", domain="cn.test", proxy="",
                                  headers=lambda purpose="chat": {"Authorization": "Bearer t"})
        pool = SimpleNamespace(pick=mock.Mock(return_value=account))
        provider = agentic_provider.AgenticProvider()
        registry = SimpleNamespace(mark_account_cooling=mock.Mock())
        synthesis = ("See [Keep](https://keep.example/a) and "
                     "[Blocked](https://blocked.example/b)")
        sse = ("event: done\ndata: " + json.dumps(
            {"synthesis": {"content": synthesis}}) + "\n\n").encode()
        for req, expected in (
                ({"query": "cats", "blocked_domains": ["blocked.example"]},
                 ["https://keep.example/a"]),
                ({"query": "cats", "allowed_domains": ["keep.example"]},
                 ["https://keep.example/a"]),
        ):
            opener = mock.Mock()
            opener.open.return_value = SimpleNamespace(
                read=mock.Mock(side_effect=[sse, b""]), close=mock.Mock())
            with mock.patch.object(agentic_provider.urllib.request, "Request"), \
                    mock.patch.object(agentic_provider, "_opener_for_proxy", return_value=opener):
                rows = provider.search(req, {"pool": pool, "registry": registry,
                                             "entry": {"realm": "cn"}})
            self.assertEqual([r["url"] for r in rows], expected)

    def test_execute_tool_honors_anthropic_protocol_query_list_and_domains(self):
        provider = FakeSearchProvider("primary", [ir.result_item("T", "https://ok.example/a")])
        registry = Registry(accounts_dir=self.tmp.name)
        registry.register(provider)
        gw.install(registry)
        cfg = _search_cfg(provider)
        cfg["inject_protocols"] = ["anthropic"]
        cfg["web_search_mode"] = "multi"
        with mock.patch.object(gw, "_config", return_value=cfg), \
                mock.patch.object(W, "execute", side_effect=AssertionError("legacy path")), \
                mock.patch.object(wbp, "_opener_for_proxy", side_effect=AssertionError("no network")):
            text = gw.execute_tool(
                "web_search",
                {"queries": ["cats", "dogs"], "numResults": 3},
                {"protocol": "anthropic", "allowed_domains": ["ok.example"],
                 "blocked_domains": ["bad.example"]},
            )
        self.assertIsNotNone(text)
        self.assertIn("https://ok.example/a", text)
        self.assertEqual(provider.calls, 1)
        req = provider.requests[0]
        self.assertEqual(req["query"], "cats or dogs")
        self.assertEqual(req["max_results"], 3)
        self.assertEqual(req["allowed_domains"], ["ok.example"])
        self.assertEqual(req["blocked_domains"], ["bad.example"])

    def test_anthropic_multi_meta_domains_reach_registry_search(self):
        provider = FakeSearchProvider("primary", [ir.result_item("T", "https://ok.example/a")])
        registry = Registry(accounts_dir=self.tmp.name)
        registry.register(provider)
        gw.install(registry)
        cfg = _search_cfg(provider)
        cfg["inject_protocols"] = ["anthropic"]
        cfg["web_search_mode"] = "multi"
        payload = {
            "model": "claude-x",
            "messages": [{"role": "user", "content": "cats"}],
            "tools": [{
                "type": "web_search_20250305",
                "allowed_domains": ["ok.example"],
                "blocked_domains": ["bad.example"],
            }],
        }
        with mock.patch.object(gw, "_config", return_value=cfg):
            new_payload, meta = gw.prepare_anthropic(payload)
        self.assertEqual(meta["allowed_domains"], ["ok.example"])
        self.assertEqual(meta["blocked_domains"], ["bad.example"])
        ctx = {
            "protocol": "anthropic",
            "allowed_domains": meta.get("allowed_domains"),
            "blocked_domains": meta.get("blocked_domains"),
        }
        with mock.patch.object(gw, "_config", return_value=cfg):
            text = gw.execute_tool("web_search", {"query": "cats"}, ctx)
        self.assertIn("https://ok.example/a", text)
        req = provider.requests[0]
        self.assertEqual(req["allowed_domains"], ["ok.example"])
        self.assertEqual(req["blocked_domains"], ["bad.example"])


if __name__ == "__main__":
    unittest.main()
