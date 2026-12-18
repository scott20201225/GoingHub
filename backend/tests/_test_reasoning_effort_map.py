"""Reasoning-effort mapping: unsupported levels become the model default.

The catalog tells the gateway which levels a model accepts. Clients with a
fixed picker keep sending levels the model does not declare, and the upstream
rejects the whole request instead of choosing one. The mapping is on by default
and only rewrites the value; the setting turns it off for a byte-faithful
passthrough.
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

_startup_dir = tempfile.TemporaryDirectory(prefix="effort-map-")
os.environ["ACCOUNTS_DIR"] = _startup_dir.name
os.environ["WB_PROXY_USAGE_DIR"] = _startup_dir.name
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import wb_proxy
import wb_settings
import wb_codearts
import wb_raccoon

SPECS = {
    "levels": {
        "supportedEfforts": ["low", "medium", "high"],
        "defaultEffort": "medium",
        "canDisableThinking": False,
    },
    "levels_can_disable": {
        "supportedEfforts": ["low", "high"],
        "defaultEffort": "high",
        "canDisableThinking": True,
    },
    "pinned": {"effort": "high"},
    "unknown": {},
}


def reasoning_for(model):
    return SPECS.get(model, {})


class EffortMapTests(unittest.TestCase):
    def setUp(self):
        self._patches = [
            mock.patch.object(wb_proxy, "model_reasoning_meta",
                              side_effect=reasoning_for),
        ]
        for patcher in self._patches:
            patcher.start()
        wb_settings.set_reasoning_effort_map(wb_proxy.ACCOUNTS_DIR, True)

    def tearDown(self):
        for patcher in reversed(self._patches):
            patcher.stop()

    def mapped(self, model, effort, key="reasoning_effort"):
        body = {"model": model, key: effort, "messages": []}
        return wb_proxy.map_reasoning_effort(body, model)[key]

    def test_supported_level_is_kept_verbatim(self):
        self.assertEqual(self.mapped("levels", "low"), "low")
        self.assertEqual(self.mapped("levels", "HIGH"), "HIGH")

    def test_unsupported_level_uses_the_catalog_default(self):
        self.assertEqual(self.mapped("levels", "xhigh"), "medium")

    def test_default_falls_back_to_the_first_supported_level(self):
        with mock.patch.object(wb_proxy, "model_reasoning_meta",
                               return_value={"supportedEfforts": ["low", "high"]}):
            self.assertEqual(self.mapped("levels", "medium"), "low")

    def test_pinned_model_accepts_only_its_level(self):
        self.assertEqual(self.mapped("pinned", "high"), "high")
        self.assertEqual(self.mapped("pinned", "low"), "high")

    def test_thinking_off_is_kept_only_when_the_model_allows_it(self):
        self.assertEqual(self.mapped("levels", "none"), "medium")
        self.assertEqual(self.mapped("levels", "off"), "medium")
        self.assertEqual(self.mapped("levels_can_disable", "none"), "none")

    def test_thinking_off_is_kept_when_the_flag_is_absent(self):
        # deepseek-v4.1-flash declares levels but no canDisableThinking, and
        # "none" has always been a valid opt-out for it.
        with mock.patch.object(
                wb_proxy, "model_reasoning_meta",
                return_value={"supportedEfforts": ["low", "high"],
                              "defaultEffort": "high"}):
            self.assertEqual(self.mapped("levels", "none"), "none")

    def test_camel_case_key_keeps_its_spelling(self):
        body = {"model": "levels", "reasoningEffort": "xhigh", "messages": []}
        out = wb_proxy.map_reasoning_effort(body, "levels")
        self.assertEqual(out["reasoningEffort"], "medium")
        self.assertNotIn("reasoning_effort", out)

    def test_unknown_catalog_metadata_is_passed_through(self):
        self.assertEqual(self.mapped("unknown", "xhigh"), "xhigh")
        self.assertEqual(self.mapped("missing", "xhigh"), "xhigh")

    def test_non_string_and_empty_values_are_passed_through(self):
        self.assertEqual(self.mapped("levels", 3), 3)
        self.assertEqual(self.mapped("levels", "  "), "  ")

    def test_setting_off_keeps_the_request_verbatim(self):
        wb_settings.set_reasoning_effort_map(wb_proxy.ACCOUNTS_DIR, False)
        self.assertEqual(self.mapped("levels", "xhigh"), "xhigh")

    def test_setting_defaults_to_on(self):
        wb_settings.set_reasoning_effort_map(wb_proxy.ACCOUNTS_DIR, True)
        data = wb_settings.load(wb_proxy.ACCOUNTS_DIR)
        data.pop("reasoning_effort_map", None)
        wb_settings.save(wb_proxy.ACCOUNTS_DIR, data)
        self.assertTrue(wb_settings.reasoning_effort_map(wb_proxy.ACCOUNTS_DIR))

    def test_build_upstream_body_applies_the_mapping(self):
        payload = {
            "model": "levels",
            "reasoning_effort": "xhigh",
            "messages": [{"role": "user", "content": "hi"}],
        }
        body = wb_proxy.build_upstream_body(payload)
        self.assertEqual(body["reasoning_effort"], "medium")
        # The caller's payload is not mutated.
        self.assertEqual(payload["reasoning_effort"], "xhigh")


class ExplicitEffortTests(unittest.TestCase):
    """glm-5.1 is refused (400 / 11150) unless the body carries a level."""

    CATALOG = {"glm-5.1": {"effort": "medium"}, "glm-5.3": {}}

    def setUp(self):
        self._patch = mock.patch.object(
            wb_proxy, "model_reasoning_meta",
            side_effect=lambda m: dict(self.CATALOG.get(m, {})))
        self._patch.start()

    def tearDown(self):
        self._patch.stop()

    def ensured(self, body, model="glm-5.1"):
        return wb_proxy.ensure_explicit_effort(dict(body), model)

    def test_missing_level_gets_the_catalog_level(self):
        self.assertEqual(self.ensured({})["reasoning_effort"], "medium")

    def test_client_level_is_kept(self):
        self.assertEqual(self.ensured({"reasoning_effort": "high"})["reasoning_effort"], "high")
        self.assertEqual(self.ensured({"reasoningEffort": "low"})["reasoningEffort"], "low")

    def test_off_values_and_blank_are_replaced(self):
        for value in ("none", "off", "disabled", "", "  ", None):
            self.assertEqual(self.ensured({"reasoning_effort": value})["reasoning_effort"],
                             "medium", value)

    def test_thinking_disabled_is_dropped(self):
        out = self.ensured({"thinking": {"type": "disabled"}})
        self.assertNotIn("thinking", out)
        self.assertEqual(out["reasoning_effort"], "medium")
        kept = self.ensured({"thinking": {"type": "enabled"}, "reasoning_effort": "max"})
        self.assertEqual(kept["thinking"], {"type": "enabled"})
        self.assertEqual(kept["reasoning_effort"], "max")

    def test_camel_case_key_keeps_its_spelling(self):
        out = self.ensured({"reasoningEffort": "none"})
        self.assertEqual(out["reasoningEffort"], "medium")
        self.assertNotIn("reasoning_effort", out)

    def test_model_name_is_case_insensitive(self):
        self.assertEqual(self.ensured({}, "GLM-5.1")["reasoning_effort"], "medium")

    def test_catalog_level_wins_and_medium_is_the_last_resort(self):
        with mock.patch.object(wb_proxy, "model_reasoning_meta",
                               return_value={"effort": "high"}):
            self.assertEqual(self.ensured({})["reasoning_effort"], "high")
        with mock.patch.object(wb_proxy, "model_reasoning_meta", return_value={}):
            self.assertEqual(self.ensured({})["reasoning_effort"], "medium")

    def test_other_models_are_left_alone(self):
        for model in ("glm-5.3", "kimi-k2.6", "minimax-m3", "", None):
            self.assertEqual(self.ensured({"model": model}, model), {"model": model})

    def test_build_upstream_body_fills_only_glm51(self):
        msgs = [{"role": "user", "content": "hi"}]
        body = wb_proxy.build_upstream_body({"model": "glm-5.1", "messages": msgs})
        self.assertEqual(body["reasoning_effort"], "medium")
        body = wb_proxy.build_upstream_body(
            {"model": "glm-5.1", "messages": msgs, "thinking": {"type": "disabled"}})
        self.assertEqual(body["reasoning_effort"], "medium")
        self.assertNotIn("thinking", body)
        other = wb_proxy.build_upstream_body({"model": "glm-5.3", "messages": msgs})
        self.assertNotIn("reasoning_effort", other)


class ModelReasoningRuleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="model-effort-")
        self.addCleanup(directory.cleanup)
        self.accounts_dir = directory.name
        patch = mock.patch.object(wb_proxy, "ACCOUNTS_DIR", self.accounts_dir)
        patch.start()
        self.addCleanup(patch.stop)

    def rule(self, model, effort, override=False):
        return wb_settings.set_model_reasoning_efforts(
            self.accounts_dir, {model: {"effort": effort, "override": override}})

    def body(self, model, **params):
        payload = {"model": model, "messages": [{"role": "user", "content": "hi"}]}
        return wb_proxy.build_upstream_body(dict(payload, **params))

    def test_model_rules_are_cleaned_merged_and_backed_up(self):
        self.assertEqual(wb_settings.model_reasoning_efforts(self.accounts_dir), {})
        self.assertEqual(self.rule(" MODEL ", " HIGH "),
                         {"model": {"effort": "high", "override": False}})
        self.rule("other", "low")
        self.assertEqual(set(self.rule("MODEL", "")), {"other"})
        path = wb_settings.settings_path(self.accounts_dir)
        with open(path + ".bak", encoding="utf-8") as backup:
            self.assertIn("model", json.load(backup)["model_reasoning_efforts"])
        for raw in ([], {"a": {}}, {"a": {"effort": "off"}},
                    {"a": {"effort": "high", "override": "false"}},
                    {"a": {"effort": "high"}, "A": {"effort": "low"}}):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                wb_settings.set_model_reasoning_efforts(self.accounts_dir, raw)
        self.assertEqual(set(wb_settings.model_reasoning_efforts(self.accounts_dir)), {"other"})
        with open(path, "w", encoding="utf-8") as settings:
            settings.write("{broken")
        with self.assertRaises(wb_settings.SettingsCorrupt):
            self.rule("model", "high")

    def test_default_and_forced_priority(self):
        self.rule("model", "high")
        self.assertEqual(self.body("model")["reasoning_effort"], "high")
        for params in ({"reasoning_effort": "low"}, {"reasoningEffort": "low"},
                       {"thinking": {"type": "disabled"}}, {"enable_thinking": False}):
            body = self.body("model", **params)
            for key, value in params.items():
                self.assertEqual(body[key], value)
            self.assertNotEqual(body.get("reasoning_effort"), "high")
        self.rule("model", "high", True)
        body = self.body("model", reasoning_effort="low", reasoningEffort="medium",
                         thinking={"type": "disabled"}, enable_thinking=False)
        self.assertEqual(wb_proxy.upstream_effort_of(body, "model"), "high")
        self.assertTrue({"reasoningEffort", "thinking", "enable_thinking"}.isdisjoint(body))

    def test_deepseek_backfill_and_budget_use_final_effort(self):
        model = "deepseek-v4.1-flash"
        messages = [{"role": "assistant", "content": "prior"},
                    {"role": "user", "content": "hi"}]
        self.rule(model, "none")
        with mock.patch.object(wb_proxy, "backfill_reasoning_content",
                               wraps=wb_proxy.backfill_reasoning_content) as backfill:
            body = self.body(model, messages=messages)
            backfill.assert_not_called()
        self.assertEqual(body["thinking"], {"type": "disabled"})
        self.assertEqual(wb_proxy.upstream_effort_of(body, model), "none")
        self.rule(model, "max")
        with mock.patch.object(wb_proxy, "min_output_budget_enabled", return_value=True):
            body = self.body(model, messages=messages, max_tokens=64)
        self.assertEqual(body["reasoning_effort"], "max")
        self.assertGreater(body["max_tokens"], 64)
        self.assertIn("reasoning_content", body["messages"][1])

    def test_always_thinking_workbuddy_models(self):
        with mock.patch.object(wb_proxy, "model_reasoning_meta", side_effect=reasoning_for):
            for model in ("levels", "glm-5.1"):
                self.rule(model, "none", True)
                body = self.body(model)
                self.assertNotEqual(body["reasoning_effort"], "none")
                self.assertNotIn("thinking", body)

    def test_responses_and_messages_converted_requests(self):
        model = "model"
        cases = (
            (wb_proxy.responses_to_chat, {"model": model, "input": "hi"},
             {"reasoning": {"effort": "low"}}),
            (wb_proxy.messages_to_chat,
             {"model": model, "messages": [{"role": "user", "content": "hi"}]},
             {"output_config": {"effort": "low"}}),
        )
        for convert, request, explicit in cases:
            with self.subTest(protocol=convert.__name__):
                self.rule(model, "high")
                self.assertEqual(wb_proxy.build_upstream_body(convert(request))
                                 ["reasoning_effort"], "high")
                self.assertEqual(wb_proxy.build_upstream_body(convert(dict(request, **explicit)))
                                 ["reasoning_effort"], "low")
                self.rule(model, "high", True)
                self.assertEqual(wb_proxy.build_upstream_body(convert(dict(request, **explicit)))
                                 ["reasoning_effort"], "high")

    def test_codearts_uses_gateway_settings_and_native_levels(self):
        model = "glm-5.3-flash"
        request = {"model": model, "messages": [{"role": "user", "content": "hi"}]}
        with mock.patch.dict(os.environ):
            os.environ.pop("ACCOUNTS_DIR", None)
            self.rule(model, "none")
            self.assertEqual(wb_codearts.build_chat_body(request)["reasoning_effort"], "low")
            self.assertEqual(wb_codearts.build_chat_body(dict(request, reasoningEffort="max"))
                             ["reasoning_effort"], "max")
            with self.assertRaises(wb_codearts.CodeArtsBadRequest):
                wb_codearts.build_chat_body(dict(request, reasoning_effort="medium"))
            self.rule(model, "medium", True)
            self.assertEqual(wb_codearts.build_chat_body(dict(request, reasoning_effort="max"))
                             ["reasoning_effort"], "low")

    def test_raccoon_applies_model_rule_and_strips_private_markers(self):
        model = "raccoon-8c4485"
        request = {"model": model, "messages": [{"role": "user", "content": "hi"}]}
        cfg = {"accounts_dir": self.accounts_dir, "strip_temperature": True, "min_output_tokens": 2048}
        self.rule(model, "high")
        body, _ = wb_raccoon.build_chat_body(request, cfg)
        self.assertEqual(body["raccoon_thinking_level"], "level_5")
        self.assertNotIn("reasoning_effort", body)
        body_explicit, _ = wb_raccoon.build_chat_body(
            dict(request, reasoning_effort="low", _explicit_reasoning=True), cfg)
        self.assertEqual(body_explicit["raccoon_thinking_level"], "level_1")
        self.assertNotIn("_explicit_reasoning", body_explicit)
        self.assertNotIn("reasoning_effort", body_explicit)
        self.rule(model, "max", True)
        body_forced, _ = wb_raccoon.build_chat_body(dict(request, reasoning_effort="low"), cfg)
        self.assertEqual(body_forced["raccoon_thinking_level"], "level_5")
        self.assertNotIn("reasoning_effort", body_forced)

    def test_unconfigured_bodies_are_byte_identical(self):
        request = {"model": "deepseek-v4.1-flash", "reasoningEffort": "high",
                   "messages": [{"role": "user", "content": "hi"}]}
        for build in (wb_proxy.build_upstream_body, wb_codearts.build_chat_body):
            with mock.patch.object(wb_settings, "apply_model_reasoning_effort", return_value=None):
                baseline = json.dumps(build(request)).encode("utf-8")
            self.assertEqual(json.dumps(build(request)).encode("utf-8"), baseline)
            self.rule("another-model", "max", True)
            self.assertEqual(json.dumps(build(request)).encode("utf-8"), baseline)
        rac_cfg = {"accounts_dir": self.accounts_dir, "strip_temperature": True, "min_output_tokens": 2048}
        with mock.patch.object(wb_settings, "apply_model_reasoning_effort", return_value=None):
            rac_baseline = json.dumps(wb_raccoon.build_chat_body(request, rac_cfg)[0]).encode("utf-8")
        self.assertEqual(json.dumps(wb_raccoon.build_chat_body(request, rac_cfg)[0]).encode("utf-8"), rac_baseline)


if __name__ == "__main__":
    unittest.main(verbosity=2)
