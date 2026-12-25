# -*- coding: utf-8 -*-
"""模型 6004 逐级降级链与限流映射测试。

Run with: python tests/_test_model_fallback.py
"""
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import wb_accounts
import wb_model_fallback
import wb_proxy as P
import wb_settings


class _DummyResp(object):
    def read(self):
        return b'{"id":"ok"}'

    def close(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _StubPool(object):
    def __init__(self, accounts):
        self.accounts = list(accounts)
        self.affinity = wb_accounts.SessionAffinity()

    def count_ready(self, realm, model=None, allowed=None):
        return sum(
            1 for a in self.accounts
            if a.realm == realm
            and (allowed is None or a.uid in allowed)
            and a.ready(model=model)
        )

    def pick_for_session(self, realm=None, session_key=None, exclude=(),
                         model=None, page=None, allowed=None):
        for a in self.accounts:
            if a.realm != realm or a.uid in exclude:
                continue
            if allowed is not None and a.uid not in allowed:
                continue
            if a.ready(model=model):
                return a
        return None

    def apply_remaining_weights(self, weights=None):
        return None


class ModelFallbackUnitTests(unittest.TestCase):
    def test_alias_filtering_precedence_and_cycle_prevention(self):
        chains = wb_model_fallback.normalize_chains({
            "claude-sonnet-4-5": ["auto", "deep-model", "glm-5.3", "claude-sonnet-4-5", "glm-5.3", "minimax-m2.5"],
            "auto": ["glm-5.3"],
        })
        self.assertEqual(chains, {"claude-sonnet-4-5": ["glm-5.3", "minimax-m2.5"]})

        cands = wb_model_fallback.resolve_candidates(
            "claude-sonnet-4-5",
            chains,
            auto_chain=True,
            free_models=["balanced-model", "hy4flash-free", "glm-5.3"],
            available_models=["gpt-5.6-sol", "hy4flash-free", "auto-chat"],
            visited={"minimax-m2.5"},
        )
        # Manual chain comes first (minimax-m2.5 skipped because visited), then auto free, then paid; aliases filtered.
        self.assertEqual(cands, ["glm-5.3", "hy4flash-free", "gpt-5.6-sol"])

    def test_settings_validation_and_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg0 = wb_settings.model_fallback_config(tmp)
            self.assertEqual(cfg0, {"enabled": False, "auto_chain": False, "chains": {}})

            with self.assertRaises(ValueError):
                wb_settings.set_model_fallback_config(tmp, {"enabled": "yes"})
            with self.assertRaises(ValueError):
                wb_settings.set_model_fallback_config(tmp, {"chains": {"auto": ["glm-5.3"]}})
            with self.assertRaises(ValueError):
                wb_settings.set_model_fallback_config(tmp, {"chains": {"glm-5.3": "not-a-list"}})

            saved = wb_settings.set_model_fallback_config(tmp, {
                "enabled": True,
                "auto_chain": True,
                "chains": {"deepseek-v4.1-flash": ["glm-5.3", "hy4flash-free"]},
            })
            self.assertTrue(saved["enabled"])
            self.assertTrue(saved["auto_chain"])
            self.assertEqual(saved["chains"], {"deepseek-v4.1-flash": ["glm-5.3", "hy4flash-free"]})

    def test_chains_case_variant_duplicate_keys_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            wb_settings.set_model_fallback_config(tmp, {
                "chains": {"deepseek-v4.1-flash": ["glm-5.3"]},
            })
            with self.assertRaises(ValueError):
                wb_settings.set_model_fallback_config(tmp, {
                    "chains": {"GLM-5.4": ["glm-5.3"], "glm-5.4": ["deepseek-v4.1-flash"]},
                })
            # Failed validation must not persist the ambiguous chains to settings.json.
            saved = wb_settings.load(tmp).get("model_fallback") or {}
            self.assertEqual(saved.get("chains"), {"deepseek-v4.1-flash": ["glm-5.3"]})
            # Single uppercase key remains valid and keeps its spelling.
            ok_cfg = wb_settings.set_model_fallback_config(tmp, {
                "chains": {"GLM-5.4": ["glm-5.3"]},
            })
            self.assertEqual(ok_cfg["chains"], {"GLM-5.4": ["glm-5.3"]})


class OpenUpstreamFallbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_accounts_dir = P.ACCOUNTS_DIR
        self._old_pool = P.POOL
        self._old_urlopen = wb_accounts.urlopen
        P.ACCOUNTS_DIR = self.tmp.name
        P.CONTENT_RESCUE.reset()
        P.PROMPT_DEGRADE.reset()

    def tearDown(self):
        P.CONTENT_RESCUE.reset()
        P.PROMPT_DEGRADE.reset()
        wb_accounts.urlopen = self._old_urlopen
        P.POOL = self._old_pool
        P.ACCOUNTS_DIR = self._old_accounts_dir
        self.tmp.cleanup()

    def test_disabled_by_default_raises_rate_limited_on_6004(self):
        acc = wb_accounts.Account({"uid": "fb-acc-1", "accessToken": "tok-1", "realm": "intl"})
        P.POOL = _StubPool([acc])

        def err_6004(req, timeout=None, proxy=None):
            raise urllib.error.HTTPError(
                req.full_url, 429, "Too Many Requests", {},
                io.BytesIO(b'{"code":6004,"msg":"usage exceeds frequency limit"}'))

        wb_accounts.urlopen = err_6004
        with self.assertRaises(P.RateLimited):
            P.open_upstream(
                {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
                target_realm="intl",
            )

    def test_6004_multihop_fallback_and_billed_model(self):
        wb_settings.set_model_fallback_config(self.tmp.name, {
            "enabled": True,
            "auto_chain": False,
            "chains": {
                "deepseek-v4.1-flash": ["glm-5.3", "hy4flash-free"],
                "glm-5.3": ["hy4flash-free"],
            },
        })
        acc = wb_accounts.Account({"uid": "fb-acc-2", "accessToken": "tok-2", "realm": "intl"})
        P.POOL = _StubPool([acc])
        tried_models = []

        def fake_urlopen(req, timeout=None, proxy=None):
            body = json.loads(req.data.decode("utf-8"))
            tried_models.append(body["model"])
            if body["model"] in ("deepseek-v4.1-flash-sg", "glm-5.3"):
                raise urllib.error.HTTPError(
                    req.full_url, 429, "Too Many Requests", {},
                    io.BytesIO(b'{"code":6004,"msg":"usage exceeds frequency limit"}'))
            return _DummyResp()

        wb_accounts.urlopen = fake_urlopen
        resp, _, _ = P.open_upstream(
            {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
            target_realm="intl",
        )
        resp.close()
        self.assertEqual(tried_models, ["deepseek-v4.1-flash-sg", "glm-5.3", "hy4flash-free"])
        self.assertEqual(getattr(resp, "_wb_billed_model", None), "hy4flash-free")
        self.assertEqual(getattr(resp, "_wb_fallback_from", None), "deepseek-v4.1-flash-sg")

    def test_respects_allowed_models_and_skips_disallowed_fallback(self):
        wb_settings.set_model_fallback_config(self.tmp.name, {
            "enabled": True,
            "auto_chain": False,
            "chains": {"deepseek-v4.1-flash": ["glm-5.3", "hy4flash-free"]},
        })
        acc = wb_accounts.Account({"uid": "fb-acc-3", "accessToken": "tok-3", "realm": "intl"})
        P.POOL = _StubPool([acc])
        tried_models = []

        def fake_urlopen(req, timeout=None, proxy=None):
            body = json.loads(req.data.decode("utf-8"))
            tried_models.append(body["model"])
            if body["model"] == "deepseek-v4.1-flash-sg":
                raise urllib.error.HTTPError(
                    req.full_url, 429, "Too Many Requests", {},
                    io.BytesIO(b'{"code":6004,"msg":"usage exceeds frequency limit"}'))
            return _DummyResp()

        wb_accounts.urlopen = fake_urlopen
        resp, _, _ = P.open_upstream(
            {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
            target_realm="intl",
            allowed_models=["deepseek-v4.1-flash", "hy4flash-free"],
        )
        resp.close()
        # glm-5.3 skipped because Key does not allow it!
        self.assertEqual(tried_models, ["deepseek-v4.1-flash-sg", "hy4flash-free"])

    def test_does_not_fallback_on_401_or_11140(self):
        wb_settings.set_model_fallback_config(self.tmp.name, {
            "enabled": True,
            "auto_chain": False,
            "chains": {"deepseek-v4.1-flash": ["glm-5.3"]},
        })
        acc = wb_accounts.Account({"uid": "fb-acc-4", "accessToken": "tok-4", "realm": "intl"})
        P.POOL = _StubPool([acc])
        tried_models = []

        def fake_11140(req, timeout=None, proxy=None):
            body = json.loads(req.data.decode("utf-8"))
            tried_models.append(body["model"])
            raise urllib.error.HTTPError(
                req.full_url, 403, "Forbidden", {},
                io.BytesIO(b'{"code":"11140","msg":"account restricted"}'))

        wb_accounts.urlopen = fake_11140
        with self.assertRaises(P.ContentRejected):
            P.open_upstream(
                {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
                target_realm="intl",
            )
        self.assertEqual(tried_models, ["deepseek-v4.1-flash-sg"])


if __name__ == "__main__":
    unittest.main()
