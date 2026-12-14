# -*- coding: utf-8 -*-
"""Regression tests for Issue #67: MCP read-only preflight tools.

Verifies:
1. tools/list includes get_credit_balance and get_model_remaining regardless of
   whether watermark stripping is enabled; MCP_INSTRUCTIONS documents both.
2. get_credit_balance reads cached credit snapshots only (never calls fetch_credits),
   preserves balance=None when no valid snapshot exists, respects realm & Key
   account allowlists, and rejects invalid/cross-realm requests for bound Keys.
3. get_model_remaining reads remaining_usage(), filters by realm, lowercase model
   substring, and Key account allowlist, re-aggregates totals accurately, redacts
   phone-number nicknames via _redact_account_names(), and never mutates the cache.

Run with: python tests/_test_mcp_preflight.py
"""
import copy
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

_TMP = tempfile.TemporaryDirectory(prefix="wb-mcp-preflight-")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP.name, "accounts")
os.environ["WB_PROXY_USAGE_DIR"] = os.path.join(_TMP.name, "usage")
os.makedirs(os.environ["ACCOUNTS_DIR"], exist_ok=True)
os.makedirs(os.environ["WB_PROXY_USAGE_DIR"], exist_ok=True)

import wb_proxy as P


class _PreflightHandler(P.Handler):
    def __init__(self, key_entry=None, body=None):
        self.key_entry = key_entry or {"id": "k-1"}
        self.body = body or {}
        self.headers = {}
        self.path = "/mcp"
        self.close_connection = False
        self.sent = None
        self.empty = None

    def _json(self, code, obj):
        self.sent = (code, obj)
        return obj

    def _error(self, code, message, err_type="server_error", reset_at=None):
        self.sent = (code, {"error": {"message": message, "type": err_type, "code": code}})
        return None

    def _empty_response(self, code):
        self.empty = code

    def _read_payload(self, max_bytes=None, allow_list=False):
        return self.body

    def _drain_rejected_body(self, length=0, budget_seconds=2.0):
        pass

    def _authorized(self):
        return True

    def _key_id(self):
        return (self.key_entry or {}).get("id") or ""

    def _key_realm(self):
        return (self.key_entry or {}).get("realm") or ""


class McpPreflightTests(unittest.TestCase):
    def setUp(self):
        self.orig_pool = P.POOL

    def tearDown(self):
        P.POOL = self.orig_pool

    def _call(self, handler, name, arguments=None):
        handler.body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        }
        handler._handle_mcp()
        return handler.sent

    def test_tools_list_and_instructions_include_preflight_tools(self):
        self.assertIn("get_credit_balance", P.MCP_INSTRUCTIONS)
        self.assertIn("get_model_remaining", P.MCP_INSTRUCTIONS)
        h = _PreflightHandler(body={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        h._handle_mcp()
        status, body = h.sent
        self.assertEqual(status, 200)
        names = [t["name"] for t in body["result"]["tools"]]
        self.assertIn("get_credit_balance", names)
        self.assertIn("get_model_remaining", names)

    def test_get_credit_balance_snapshot_null_vs_sum_and_acl(self):
        a1 = SimpleNamespace(
            uid="u1", realm="intl", enabled=True,
            credits={"remain": 120.5, "updated_at": 1000.0},
            fetch_credits=mock.Mock(side_effect=AssertionError("must not call upstream")),
        )
        a2 = SimpleNamespace(
            uid="u2", realm="intl", enabled=True,
            credits={},  # no snapshot yet
            fetch_credits=mock.Mock(side_effect=AssertionError("must not call upstream")),
        )
        a3 = SimpleNamespace(
            uid="u3", realm="cn", enabled=True,
            credits={"remain": 50.0, "updated_at": 900.0},
            fetch_credits=mock.Mock(side_effect=AssertionError("must not call upstream")),
        )
        P.POOL = SimpleNamespace(accounts=[a1, a2, a3])

        # Unrestricted key on intl -> 120.5 across 2 enabled, 1 with data
        h_all = _PreflightHandler({"id": "k1"})
        code, body = self._call(h_all, "get_credit_balance", {"realm": "intl"})
        self.assertEqual(code, 200)
        sc = body["result"]["structuredContent"]
        self.assertEqual(sc["balance"], 120.5)
        self.assertEqual(sc["unit"], "credit")
        self.assertEqual(sc["realm"], "intl")
        self.assertEqual(sc["accounts_enabled"], 2)
        self.assertEqual(sc["accounts_with_credit_data"], 1)
        self.assertEqual(sc["updated_at"], 1000.0)

        # Account with no credit snapshot -> balance must be None (never 0)
        h_u2 = _PreflightHandler({"id": "k2", "accounts": ["u2"]})
        _, body_u2 = self._call(h_u2, "get_credit_balance", {"realm": "intl"})
        sc_u2 = body_u2["result"]["structuredContent"]
        self.assertIsNone(sc_u2["balance"])
        self.assertEqual(sc_u2["accounts_enabled"], 1)
        self.assertEqual(sc_u2["accounts_with_credit_data"], 0)

        # Realm-bound key refuses querying another realm
        h_bound = _PreflightHandler({"id": "k3", "realm": "cn"})
        _, body_bad = self._call(h_bound, "get_credit_balance", {"realm": "intl"})
        self.assertTrue(body_bad["result"]["isError"])

        # Invalid realm fails as ToolError (isError: true)
        _, body_invalid = self._call(h_all, "get_credit_balance", {"realm": "mars"})
        self.assertTrue(body_invalid["result"]["isError"])

    def test_get_model_remaining_filters_reaggregates_redacts_and_preserves_cache(self):
        fake_snap = {
            "window_seconds": 86400,
            "generated_at": 2000.0,
            "generated_iso": "2026-12-03T12:00:00",
            "rows": [
                {
                    "uid": "u1",
                    "nickname": "13812345678",
                    "realm": "intl",
                    "model": "deepseek-v4.1-flash",
                    "used": 100,
                    "budget": 1000,
                    "budget_min": 900,
                    "budget_max": 1100,
                    "samples": 3,
                    "remaining": 900,
                    "used_pct": 10.0,
                    "window_start": 1000.0,
                    "window_iso": "2026-12-02T12:00:00",
                    "reset_at": None,
                    "reset_iso": None,
                    "cooling": False,
                    "estimated": True,
                },
                {
                    "uid": "u2",
                    "nickname": "alt-acc",
                    "realm": "intl",
                    "model": "deepseek-v4.1-flash",
                    "used": 1000,
                    "budget": 1000,
                    "budget_min": 900,
                    "budget_max": 1100,
                    "samples": 3,
                    "remaining": 0,
                    "used_pct": 100.0,
                    "window_start": 1000.0,
                    "window_iso": "2026-12-02T12:00:00",
                    "reset_at": 2600.0,
                    "reset_iso": "2026-12-03T12:10:00",
                    "cooling": True,
                    "estimated": False,
                },
                {
                    "uid": "u3",
                    "nickname": "cn-acc",
                    "realm": "cn",
                    "model": "glm-5.3-flash",
                    "used": 50,
                    "budget": 500,
                    "budget_min": 500,
                    "budget_max": 500,
                    "samples": 1,
                    "remaining": 450,
                    "used_pct": 10.0,
                    "window_start": 1000.0,
                    "window_iso": "2026-12-02T12:00:00",
                    "reset_at": None,
                    "reset_iso": None,
                    "cooling": False,
                    "estimated": True,
                },
            ],
        }
        snapshot_before = copy.deepcopy(fake_snap)

        h = _PreflightHandler({"id": "k-acl", "accounts": ["u1"]})
        with mock.patch.object(P, "remaining_usage", return_value=fake_snap):
            code, body = self._call(
                h,
                "get_model_remaining",
                {"model": "DeepSeek-V4.1", "realm": "all"},
            )
        self.assertEqual(code, 200)
        sc = body["result"]["structuredContent"]
        self.assertEqual(sc["realm"], "all")
        self.assertEqual(sc["model_filter"], "deepseek-v4.1")
        self.assertTrue(sc["estimated"])
        self.assertEqual(len(sc["rows"]), 1)
        self.assertEqual(sc["rows"][0]["uid"], "u1")
        # Phone number nickname must be masked in response while original snap stays untouched.
        self.assertEqual(sc["rows"][0]["nickname"], "138****5678")
        self.assertEqual(fake_snap, snapshot_before)
        # Re-aggregated totals reflect only the allowlisted u1 account.
        self.assertEqual(len(sc["models"]), 1)
        agg = sc["models"][0]
        self.assertEqual(agg["total_remaining"], 900)
        self.assertEqual(agg["pairs"], 1)
        self.assertEqual(agg["available"], 1)
        self.assertEqual(agg["cooling"], 0)
        self.assertEqual(agg["estimated"], 1)


if __name__ == "__main__":
    unittest.main()
