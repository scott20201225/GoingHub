# -*- coding: utf-8 -*-
"""Regression tests for two P1 fixes:

1. Pricing markup changes must invalidate captured pricing inputs, row-cost
   memoization, usage snapshot/analytics caches, stats cache keys, and the
   persisted "used prices" fingerprint.
2. read_cached_remote_catalog() must be a pure read (no mutation of wb_tiers,
   _catalog_raw, or _intl_live_model_ids); only curated_live_sources() ingests
   the desktop cache payload when it is the selected authoritative source.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "backend"))

from _isolated_dirs import isolated_data_dirs

_TMP = isolated_data_dirs("wb-p1-catalog-pricing-")

import wb_pricing
import wb_proxy as P
import wb_settings
import wb_tiers


T0 = 1700000000.0
MODEL = "p1-markup-model"


def _bump(path):
    try:
        st = os.stat(path)
        stamp = st.st_mtime + 3600.0
    except OSError:
        stamp = T0 + 5000.0
    os.utime(path, (stamp, stamp))


def _write_json(path, payload):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    _bump(path)
    wb_pricing._file_key_cache.clear()
    wb_pricing._file_cache.update({"key": None, "data": None})
    wb_pricing._markup_cache.update({"key": None, "data": {}})


class MarkupInvalidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wb-p1-markup-")
        self.accounts = os.path.join(self.tmp, "accounts")
        os.makedirs(self.accounts, exist_ok=True)
        self._prev_data = wb_pricing.data_dir()
        self._prev_settings = wb_pricing._settings_dir_override
        self._prev_log = P.USAGE_LOG
        self._prev_accounts = P.ACCOUNTS_DIR
        wb_pricing.set_data_dir(self.tmp)
        wb_pricing.set_settings_dir(self.accounts)
        P.ACCOUNTS_DIR = self.accounts

        pricing_doc = {
            "meta": {"usd_cny": 7.1},
            "models": {
                MODEL: {
                    "unit": 1000000,
                    "currency": "USD",
                    "flat": {"input_cache_hit": 0.1,
                             "input_cache_miss": 1.0, "output": 2.0},
                },
            },
        }
        self.pricing_file = os.path.join(self.tmp, "pricing.json")
        _write_json(self.pricing_file, pricing_doc)
        self._prev_pricing_env = os.environ.get("WB_PRICING_FILE")
        os.environ["WB_PRICING_FILE"] = self.pricing_file

        self.row = {
            "at": T0, "model": MODEL, "realm": "intl", "account": "u1",
            "outcome": "completed", "prompt_tokens": 1000000,
            "cached_tokens": 0, "completion_tokens": 1000000,
            "total_tokens": 2000000,
        }
        self.log_path = os.path.join(self.tmp, "usage.jsonl")
        with open(self.log_path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(self.row) + "\n")
        P.USAGE_LOG = self.log_path
        P._usage_snap_state.clear()
        P._analytics_state.clear()
        P._snap_cache.clear()
        P._analytics_cache.clear()
        P._perf_cache.clear()
        P._row_cost_memo.clear()
        P._row_cost_gen = None
        P._pricing_inputs_memo.clear()
        wb_settings.set_pricing_enabled(self.accounts, True)

    def tearDown(self):
        if self._prev_pricing_env is None:
            os.environ.pop("WB_PRICING_FILE", None)
        else:
            os.environ["WB_PRICING_FILE"] = self._prev_pricing_env
        P.USAGE_LOG = self._prev_log
        P.ACCOUNTS_DIR = self._prev_accounts
        wb_pricing.set_data_dir(self._prev_data)
        wb_pricing.set_settings_dir(self._prev_settings)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_markup(self, payload):
        _write_json(os.path.join(self.tmp, "pricing-markup.json"), payload)

    def test_markup_change_invalidates_inputs_memo_and_folded_costs(self):
        before = P._pricing_inputs(True)
        self.assertEqual(len(before), 8)
        self.assertEqual(before[7], {})
        base_cost = wb_pricing.cost_for_row(
            dict(self.row), details=False, enabled=True, tables=P._pricing_tables(before))
        self.assertAlmostEqual(base_cost["cny"], 3.0 * 7.1, places=6)

        # A scan that captured `before` keeps using its captured markup table
        # even after the file changes; a fresh scan picks up the new factor.
        self._write_markup({MODEL: 2.5})
        stale = P._row_cost(dict(self.row), before, True)
        self.assertAlmostEqual(stale["cny"], 3.0 * 7.1, places=6)

        after = P._pricing_inputs(True)
        self.assertEqual(after[7], {MODEL: 2.5})
        self.assertFalse(P._pricing_unchanged(before, after))
        self.assertNotEqual(P._pricing_stats_key(before), P._pricing_stats_key(after))

        fresh = P._row_cost(dict(self.row), after, True)
        self.assertAlmostEqual(fresh["cny"], 3.0 * 7.1 * 2.5, places=6)

    def test_markup_change_invalidates_used_price_fingerprint(self):
        P.usage_snapshot(range="all", ttl=0)
        state = next(iter(P._usage_snap_state.values()))
        record = state["pricing"]
        self.assertIsNotNone(record.get("markup"))
        first_cost = state["snap"]["cost_cny"]
        self.assertAlmostEqual(first_cost, 3.0 * 7.1, places=6)

        old_pricing = P._pricing_inputs(True)
        self.assertTrue(P._pricing_used_unchanged(record, old_pricing))

        self._write_markup({MODEL: 2.5})
        new_pricing = P._pricing_inputs(True)
        self.assertFalse(P._pricing_used_unchanged(record, new_pricing))

        snap = P.usage_snapshot(range="all", ttl=0)
        self.assertAlmostEqual(snap["cost_cny"], 3.0 * 7.1 * 2.5, places=6)
        state = next(iter(P._usage_snap_state.values()))
        self.assertTrue(P._pricing_used_unchanged(
            state["pricing"], P._pricing_inputs(True)))

    def test_markup_change_changes_cache_scope_and_analytics_payload(self):
        stats_before = P._stats_settings()
        scope_before = P._usage_snapshot_scope(None, "all", None, None, stats_before)
        perf_before = P._perf_stats_scope(10, None, "all", None, None, stats_before)
        snap_before = P.usage_snapshot(range="all", ttl=0)
        analytics_before = P._compute_usage_analytics_uncached()
        self.assertAlmostEqual(snap_before["cost_cny"], 3.0 * 7.1, places=6)
        self.assertAlmostEqual(
            analytics_before["summary"]["all_time"]["cost_cny"], 3.0 * 7.1, places=6)

        self._write_markup({MODEL: 2.0})
        stats_after = P._stats_settings()
        self.assertNotEqual(stats_before["key"], stats_after["key"])
        self.assertNotEqual(scope_before[3],
                            P._usage_snapshot_scope(None, "all", None, None, stats_after)[3])
        self.assertNotEqual(perf_before[3],
                            P._perf_stats_scope(10, None, "all", None, None, stats_after)[3])

        snap_after = P.usage_snapshot(range="all", ttl=0)
        analytics_after = P._compute_usage_analytics_uncached()
        self.assertAlmostEqual(snap_after["cost_cny"], 3.0 * 7.1 * 2.0, places=6)
        self.assertAlmostEqual(
            analytics_after["summary"]["all_time"]["cost_cny"], 3.0 * 7.1 * 2.0, places=6)

    def test_markup_affects_codearts_estimate_input_signature(self):
        wb_settings.set_codearts_pricing_estimate_enabled(self.accounts, True)
        P._pricing_inputs_memo.clear()
        before = P._pricing_inputs(True)
        self.assertEqual(len(before), 8)
        self._write_markup({MODEL: 3.0})
        after = P._pricing_inputs(True)
        self.assertNotEqual(before[6], after[6])


class CachedCatalogPurityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wb-p1-catalog-")
        self.payload = {
            "code": 0,
            "data": {
                "agents": [{"name": "cli", "models": ["p1-cache-model"]}],
                "modelTiers": [{
                    "modelIds": ["p1-cache-model"],
                    "requiredUserType": "personal_paid_user",
                }],
                "products": [{"models": [{
                    "id": "p1-cache-model",
                    "credits": "x0.00",
                }]}],
            },
        }
        self.cache_file = os.path.join(self.tmp, "acc-product-config-v3.json")
        with open(self.cache_file, "w", encoding="utf-8") as fh:
            json.dump(self.payload, fh)
        self._orig_product_config_path = P.product_config_path
        self._orig_fetch_remote = P.fetch_remote_product_config
        self._orig_read_cached = P.read_cached_remote_catalog
        self._orig_raw = dict(P._catalog_raw)
        self._orig_live_ids = P._intl_live_model_ids
        self._orig_tiers = dict(wb_tiers._tiers)
        self._orig_tier_stamps = dict(wb_tiers._ingested_at)
        P.product_config_path = lambda realm: self.cache_file
        P._catalog_raw.clear()
        P._intl_live_model_ids = None
        wb_tiers.reset()

    def tearDown(self):
        P.product_config_path = self._orig_product_config_path
        P.fetch_remote_product_config = self._orig_fetch_remote
        P.read_cached_remote_catalog = self._orig_read_cached
        P._catalog_raw.clear()
        P._catalog_raw.update(self._orig_raw)
        P._intl_live_model_ids = self._orig_live_ids
        wb_tiers._tiers.clear()
        wb_tiers._tiers.update(self._orig_tiers)
        wb_tiers._ingested_at.clear()
        wb_tiers._ingested_at.update(self._orig_tier_stamps)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_read_cached_remote_catalog_is_pure(self):
        ids, meta = P.read_cached_remote_catalog("intl")
        self.assertEqual(ids, ["p1-cache-model"])
        self.assertEqual(meta["p1-cache-model"]["credits"], "x0.00")
        self.assertEqual(P._catalog_raw, {})
        self.assertIsNone(P._intl_live_model_ids)
        self.assertEqual(wb_tiers.snapshot("intl"), {})
        self.assertIsNone(wb_tiers.ingested_at("intl"))

    def test_curated_live_sources_cache_branch_still_ingests(self):
        P.fetch_remote_product_config = lambda realm: None
        entries, extras, source = P.curated_live_sources("intl")
        self.assertEqual(source, "cache")
        self.assertTrue(extras)
        self.assertEqual([mid for mid, _ in entries], ["p1-cache-model"])
        self.assertEqual(P._catalog_raw.get("intl"), self.payload)
        self.assertEqual(P._intl_live_model_ids, frozenset({"p1-cache-model"}))
        self.assertTrue(wb_tiers.requires_pro("p1-cache-model", "intl"))


if __name__ == "__main__":
    unittest.main()
