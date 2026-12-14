# -*- coding: utf-8 -*-
"""Regression tests for WB_PROXY_CATALOG_REMOTE (PR #61 / Issue #60).

Verifies:
1. _catalog_remote_enabled() env parsing across off/0/false/no vs default/on/1/true.
2. read_archived_remote_catalog("intl") ingests wb_tiers, hydrates _catalog_raw,
   populates _intl_live_model_ids (so free intl models stay unaliased instead of
   falling back to paid -sg), and merge_catalog(..., source="archive") trusts
   archived multipliers just like source="remote".
3. curated_live_sources() and catalog_daily_pass() skip live upstream fetches when
   WB_PROXY_CATALOG_REMOTE is off, while manual refresh_catalog() still fetches.

Run with: python tests/_test_catalog_remote_switch.py
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import wb_proxy
import wb_tiers


class CatalogRemoteSwitchTests(unittest.TestCase):
    def setUp(self):
        self.orig_cache_dir = wb_proxy.CATALOG_CACHE_DIR
        self.orig_live_ids = wb_proxy._intl_live_model_ids
        self.orig_raw = dict(wb_proxy._catalog_raw)
        self.orig_refresh_at = dict(wb_proxy._catalog_refresh_at)
        self.orig_cache = {k: dict(v) for k, v in wb_proxy._models_cache.items()}
        self.orig_meta = {k: dict(v) for k, v in wb_proxy._catalog_meta.items()}

    def tearDown(self):
        wb_proxy.CATALOG_CACHE_DIR = self.orig_cache_dir
        wb_proxy._intl_live_model_ids = self.orig_live_ids
        wb_proxy._catalog_raw.clear()
        wb_proxy._catalog_raw.update(self.orig_raw)
        wb_proxy._catalog_refresh_at.clear()
        wb_proxy._catalog_refresh_at.update(self.orig_refresh_at)
        wb_proxy._models_cache.clear()
        wb_proxy._models_cache.update(self.orig_cache)
        wb_proxy._catalog_meta.clear()
        wb_proxy._catalog_meta.update(self.orig_meta)

    def test_env_gate_values(self):
        for off_val in ("0", "false", "FALSE", "no", "off", "OFF", " off "):
            with mock.patch.dict(os.environ, {"WB_PROXY_CATALOG_REMOTE": off_val}):
                self.assertFalse(wb_proxy._catalog_remote_enabled(), off_val)
        for on_val in ("", "1", "true", "yes", "on"):
            with mock.patch.dict(os.environ, {"WB_PROXY_CATALOG_REMOTE": on_val}):
                self.assertTrue(wb_proxy._catalog_remote_enabled(), on_val)

    def test_archive_replay_hydrates_intl_live_ids_and_trusts_multipliers(self):
        with tempfile.TemporaryDirectory() as d:
            wb_proxy.CATALOG_CACHE_DIR = d
            wb_proxy._intl_live_model_ids = None
            payload = {
                "code": 0,
                "data": {
                    "agents": [{"name": "cli", "models": ["deepseek-v4.1-flash"]}],
                    "products": [
                        {
                            "models": [
                                {
                                    "id": "deepseek-v4.1-flash",
                                    "name": "DeepSeek V4.1 Flash",
                                    "tags": ["PRO"],
                                    "credits": "x0.00",
                                }
                            ]
                        }
                    ],
                },
            }
            with open(wb_proxy.catalog_cache_path("intl"), "w", encoding="utf-8") as fh:
                json.dump(payload, fh)

            with mock.patch.dict(os.environ, {"WB_PROXY_CATALOG_REMOTE": "off"}):
                with mock.patch.object(wb_proxy, "fetch_remote_product_config") as live_fetch:
                    entries, extras, source = wb_proxy.curated_live_sources("intl")

            live_fetch.assert_not_called()
            self.assertEqual(source, "archive")
            self.assertTrue(extras)
            self.assertIsNotNone(wb_proxy._intl_live_model_ids)
            self.assertIn("deepseek-v4.1-flash", wb_proxy._intl_live_model_ids)
            self.assertEqual(
                wb_proxy.intl_model_alias("deepseek-v4.1-flash", "intl"),
                "deepseek-v4.1-flash",
            )
            merged = dict(wb_proxy.merge_catalog(entries, realm="intl", extras=extras, source=source))
            self.assertEqual(merged["deepseek-v4.1-flash"].get("credits"), "x0.00")

    def test_daily_pass_skipped_when_disabled_but_manual_refresh_allowed(self):
        with mock.patch.dict(os.environ, {"WB_PROXY_CATALOG_REMOTE": "off"}):
            with mock.patch.object(wb_proxy, "refresh_catalog") as refresh_spy:
                self.assertEqual(wb_proxy.catalog_daily_pass(now=1e12), [])
                refresh_spy.assert_not_called()

            wb_proxy._catalog_refresh_at.clear()
            sample_meta = {"claude-4.5-sonnet": {"name": "Claude 4.5 Sonnet"}}
            with mock.patch.object(
                wb_proxy,
                "fetch_remote_product_config",
                return_value=(["claude-4.5-sonnet"], sample_meta),
            ) as manual_fetch:
                res = wb_proxy.refresh_catalog("intl")
            manual_fetch.assert_called_once_with("intl")
            self.assertTrue(res["ok"])
            self.assertEqual(res["source"], "remote")


if __name__ == "__main__":
    unittest.main()
