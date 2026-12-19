"""Regression tests for payload compatibility additions."""
import copy
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))
from _isolated_dirs import isolated_data_dirs  # noqa: E402

_TMP = isolated_data_dirs("wb-payload-compat-")

import wb_proxy as P  # noqa: E402
import wb_codearts  # noqa: E402
import wb_identity  # noqa: E402
import wb_raccoon  # noqa: E402


TOOL_FINGERPRINTS = (
    ("claude", "You are Claude Code, Anthropic's official CLI for Claude. "
               "Use this tool carefully."),
    ("codex", "You are a coding agent running in the Codex CLI tool. "
              "Inspect the repository before editing."),
    ("dsh", "You are an AI agent, powered by DeepSeek Harness. "
            "Use the available tools."),
)


def tool(name, description, parameters=None):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": parameters or {"type": "object", "properties": {}},
        },
    }


class ToolDescriptionSanitizationTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(
            os.environ, {"WB_PRESERVE_REQUEST_CONTRACT": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_normalize_tools_cleans_client_descriptions(self):
        for name, description in TOOL_FINGERPRINTS:
            with self.subTest(client=name):
                obj = {"tools": [tool("lookup", description)]}
                P.normalize_tools(obj)
                clean = obj["tools"][0]["function"]["description"]
                self.assertEqual(
                    clean, P.sanitize_text(description, identity=True))
                self.assertNotEqual(clean, description)
                self.assertFalse(P.has_fingerprint(clean, identity=True))

    def test_build_upstream_body_cleans_client_descriptions(self):
        tools = [tool("lookup_%d" % index, description)
                 for index, (_name, description) in enumerate(TOOL_FINGERPRINTS)]
        body = P.build_upstream_body({
            "model": "deepseek-v4.1-flash",
            "messages": [{"role": "user", "content": "hello"}],
            "tools": tools,
        })
        for index, (_name, description) in enumerate(TOOL_FINGERPRINTS):
            clean = body["tools"][index]["function"]["description"]
            self.assertEqual(
                clean, P.sanitize_text(description, identity=True))
            self.assertFalse(P.has_fingerprint(clean, identity=True))

    def test_preserve_contract_keeps_descriptions_exact(self):
        description = TOOL_FINGERPRINTS[0][1]
        with mock.patch.dict(
                os.environ, {"WB_PRESERVE_REQUEST_CONTRACT": "1"}):
            obj = {"tools": [tool("lookup", description)]}
            P.normalize_tools(obj)
            self.assertEqual(
                obj["tools"][0]["function"]["description"], description)

            body = P.build_upstream_body({
                "model": "deepseek-v4.1-flash",
                "messages": [{"role": "user", "content": "hello"}],
                "tools": [tool("lookup", description)],
            })
            self.assertEqual(
                body["tools"][0]["function"]["description"], description)


class ReasoningSanitizationTests(unittest.TestCase):
    FP = "Sisyphus-Junior - Focused executor from OhMyOpenCode"
    CLEAN = "Sisyphus-Junior - Focused executor"

    def test_sanitize_messages_cleans_reasoning_and_reasoning_content(self):
        messages = [{
            "role": "assistant",
            "content": "answer",
            "reasoning": "legacy " + self.FP,
            "reasoning_content": "current " + self.FP,
        }]
        out = P.sanitize_messages(messages)
        self.assertEqual(out[0]["reasoning"], "legacy " + self.CLEAN)
        self.assertEqual(
            out[0]["reasoning_content"], "current " + self.CLEAN)

    def test_backfill_uses_cleaned_reasoning_on_wire(self):
        body = P.build_upstream_body({
            "model": "deepseek-v4.1-flash",
            "messages": [
                {"role": "user", "content": "question"},
                {
                    "role": "assistant",
                    "content": "answer",
                    "reasoning": "legacy " + self.FP,
                },
                {"role": "user", "content": "follow-up"},
            ],
        })
        assistant = next(
            message for message in body["messages"]
            if message.get("role") == "assistant")
        self.assertEqual(assistant["reasoning"], "legacy " + self.CLEAN)
        self.assertEqual(
            assistant["reasoning_content"], "legacy " + self.CLEAN)
        self.assertNotIn("from OhMyOpenCode", assistant["reasoning_content"])


class KimiToolSchemaTests(unittest.TestCase):
    def build_tool(self, model, parameters):
        body = P.build_upstream_body({
            "model": model,
            "messages": [{"role": "user", "content": "hello"}],
            "tools": [tool("lookup", "Lookup data.", copy.deepcopy(parameters))],
        })
        return P.inline_kimi_tool_schemas(body)

    def test_literal_data_is_not_treated_as_schema(self):
        parameters = {"type": "object", "properties": {"arg": {
            "type": "object", "default": {"$ref": "literal-data"}}}}
        schema = self.build_tool("kimi-k3", parameters)["tools"][0]["function"]["parameters"]
        self.assertEqual(schema["properties"]["arg"]["default"], {"$ref": "literal-data"})

    def test_nested_defs_refs_and_schema_metadata_are_inlined(self):
        parameters = {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$defs": {
                "Address": {
                    "type": "object",
                    "properties": {"zip": {"type": "string"}},
                },
                "User": {
                    "type": "object",
                    "properties": {
                        "address": {"$ref": "#/$defs/Address"},
                    },
                },
            },
            "properties": {
                "user": {"$ref": "#/$defs/User"},
            },
            "required": ["user"],
        }
        body = self.build_tool("cn:kimi-k2.5", parameters)
        schema = body["tools"][0]["function"]["parameters"]
        self.assertNotIn("$defs", schema)
        self.assertNotIn("$schema", schema)
        self.assertNotIn("$ref", schema["properties"]["user"])
        address = schema["properties"]["user"]["properties"]["address"]
        self.assertEqual(
            address["properties"]["zip"]["type"], "string")

    def test_definitions_pointer_escapes_and_kimi_k3(self):
        parameters = {
            "type": "object",
            "definitions": {
                "A~B/C": {
                    "type": "object",
                    "properties": {"ok": {"type": "boolean"}},
                },
            },
            "properties": {
                "escaped": {"$ref": "#/definitions/A~0B~1C"},
            },
        }
        body = self.build_tool("kimi-k3", parameters)
        schema = body["tools"][0]["function"]["parameters"]
        self.assertNotIn("definitions", schema)
        self.assertEqual(
            schema["properties"]["escaped"]["properties"]["ok"]["type"],
            "boolean")

    def test_cycle_returns_empty_object_instead_of_looping(self):
        parameters = {
            "type": "object",
            "$defs": {
                "Node": {
                    "type": "object",
                    "properties": {
                        "next": {"$ref": "#/$defs/Node"},
                    },
                },
            },
            "properties": {
                "root": {"$ref": "#/$defs/Node"},
            },
        }
        body = self.build_tool("kimi-k2.5", parameters)
        schema = body["tools"][0]["function"]["parameters"]
        node = schema["properties"]["root"]
        self.assertEqual(node["type"], "object")
        self.assertEqual(node["properties"]["next"], {})

    def test_missing_definition_becomes_object(self):
        parameters = {
            "type": "object",
            "properties": {
                "missing": {"$ref": "#/$defs/NotThere"},
            },
        }
        body = self.build_tool("kimi-k2.5", parameters)
        missing = body["tools"][0]["function"]["parameters"]["properties"]["missing"]
        self.assertEqual(missing, {"type": "object", "properties": {}})

    def test_non_kimi_schema_is_untouched(self):
        parameters = {
            "type": "object",
            "$defs": {
                "Value": {
                    "type": "object",
                    "properties": {"name": {"type": "string"}},
                },
            },
            "properties": {
                "value": {"$ref": "#/$defs/Value"},
            },
        }
        body = self.build_tool("deepseek-v4.1-flash", parameters)
        schema = body["tools"][0]["function"]["parameters"]
        self.assertIn("$defs", schema)
        self.assertEqual(
            schema["properties"]["value"], {"$ref": "#/$defs/Value"})

    def test_node_budget_exhaustion_is_observable(self):
        budget = [1]
        result = P._inline_kimi_schema_node(
            {
                "type": "object",
                "properties": {"value": {"type": "string"}},
            },
            {},
            budget=budget,
        )
        self.assertEqual(result, {})
        self.assertLess(budget[0], 0)


class OutputBudgetTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(
            os.environ, {"WB_MIN_OUTPUT_BUDGET": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_floor_by_effort_and_model_cap(self):
        body = {
            "max_tokens": 128,
            "reasoning_effort": "high",
            "thinking": {"type": "enabled"},
        }
        with mock.patch.object(
                P, "model_default_max_output_tokens", return_value=32000):
            P.ensure_min_output_budget(body, "deepseek-v4.1-flash")
        self.assertEqual(body["max_tokens"], P.MIN_BUDGET_BY_EFFORT["high"])

        capped = {
            "max_tokens": 128,
            "reasoning_effort": "xhigh",
            "thinking": {"type": "enabled"},
        }
        with mock.patch.object(
                P, "model_default_max_output_tokens", return_value=4096):
            P.ensure_min_output_budget(capped, "fixture")
        self.assertEqual(capped["max_tokens"], 4096)

    def test_probe_disabled_and_none_are_unchanged(self):
        cases = (
            {
                "max_tokens": 1,
                "reasoning_effort": "high",
                "thinking": {"type": "enabled"},
            },
            {
                "max_tokens": 128,
                "reasoning_effort": "high",
                "thinking": {"type": "disabled"},
            },
            {
                "max_tokens": 128,
                "reasoning_effort": "none",
                "thinking": {"type": "enabled"},
            },
        )
        for body in cases:
            with self.subTest(body=body), mock.patch.object(
                    P, "model_default_max_output_tokens", return_value=32000):
                before = dict(body)
                P.ensure_min_output_budget(body, "fixture")
                self.assertEqual(body, before)

    def test_build_upstream_body_applies_floor_only_when_enabled(self):
        payload = {
            "model": "deepseek-v4.1-flash",
            "messages": [{"role": "user", "content": "hello"}],
            "max_tokens": 128,
            "reasoning_effort": "high",
        }
        with mock.patch.object(
                P, "model_default_max_output_tokens", return_value=32000):
            disabled = P.build_upstream_body(copy.deepcopy(payload))
            self.assertEqual(disabled["max_tokens"], 128)
            with mock.patch.dict(
                    os.environ, {"WB_MIN_OUTPUT_BUDGET": "1"}):
                enabled = P.build_upstream_body(copy.deepcopy(payload))
        self.assertEqual(
            enabled["max_tokens"], P.MIN_BUDGET_BY_EFFORT["high"])


class StarvedCompletionTests(unittest.TestCase):
    def test_is_starved_completion(self):
        self.assertTrue(P.is_starved_completion("", [], "length"))
        self.assertTrue(P.is_starved_completion(" \n\t", None, " LENGTH "))
        self.assertFalse(P.is_starved_completion("text", [], "length"))
        self.assertFalse(
            P.is_starved_completion("", [{"id": "call_1"}], "length"))
        self.assertFalse(P.is_starved_completion("", [], "stop"))

    def test_build_starved_retry_body_disables_thinking(self):
        body = {
            "model": "deepseek-v4.1-flash",
            "max_tokens": 128,
            "thinking": {"type": "enabled"},
            "reasoning_effort": "high",
            "reasoningEffort": "high",
            "messages": [{"role": "user", "content": "hello"}],
        }
        before = copy.deepcopy(body)
        out, ok = P.build_starved_retry_body(body, floor=8192)
        self.assertTrue(ok)
        self.assertEqual(out["thinking"], {"type": "disabled"})
        self.assertNotIn("reasoning_effort", out)
        self.assertNotIn("reasoningEffort", out)
        self.assertEqual(out["max_tokens"], 8192)
        self.assertEqual(body, before)

    def test_build_starved_retry_body_rejects_probes_and_disabled(self):
        for body in (
                {"max_tokens": 1, "messages": []},
                {"max_tokens": 15, "messages": []},
                {"max_tokens": 128, "thinking": {"type": "disabled"},
                 "messages": []},
        ):
            with self.subTest(body=body):
                self.assertEqual(P.build_starved_retry_body(body), (None, False))

    def test_build_starved_retry_body_without_floor_keeps_budget(self):
        out, ok = P.build_starved_retry_body(
            {"max_tokens": 128, "messages": []})
        self.assertTrue(ok)
        self.assertEqual(out["max_tokens"], 128)
        self.assertEqual(out["thinking"], {"type": "disabled"})


class ClientOnlyChatHintsTests(unittest.TestCase):
    def test_build_upstream_body_drops_client_only_hints(self):
        cases = (
            (False, "24h"),
            (True, "in_memory"),
            (None, "24h"),
        )
        for store_value, retention in cases:
            with self.subTest(store=store_value, retention=retention):
                payload = {
                    "model": "deepseek-v4.1-flash",
                    "messages": [{"role": "user", "content": "hello"}],
                    "stream": True,
                    "temperature": 0.4,
                    "store": store_value,
                    "prompt_cache_retention": retention,
                }
                before = copy.deepcopy(payload)
                body = P.build_upstream_body(payload)
                self.assertNotIn("store", body)
                self.assertNotIn("prompt_cache_retention", body)
                self.assertEqual(payload, before)
                self.assertEqual(body["model"], "deepseek-v4.1-flash")
                self.assertTrue(body["stream"])
                self.assertEqual(body["temperature"], 0.4)
                self.assertEqual(
                    body["messages"][-1], {"role": "user", "content": "hello"})
                self.assertEqual(P.build_upstream_body(body), body)

    def test_cli_body_drop_fields_include_client_only_hints(self):
        self.assertIsInstance(wb_identity.CLI_BODY_DROP_FIELDS, tuple)
        for field in (
            "metadata",
            "conversation_id",
            "previous_response_id",
            "store",
            "prompt_cache_retention",
        ):
            self.assertIn(field, wb_identity.CLI_BODY_DROP_FIELDS)

    def test_raccoon_build_chat_body_drops_client_only_hints(self):
        payload = {
            "model": "Raccoon-Pro",
            "messages": [{"role": "user", "content": "hello"}],
            "store": False,
            "prompt_cache_retention": "24h",
        }
        before = copy.deepcopy(payload)
        body, _title = wb_raccoon.build_chat_body(payload)
        self.assertNotIn("store", body)
        self.assertNotIn("prompt_cache_retention", body)
        self.assertEqual(payload, before)
        self.assertEqual(body["model"], "Raccoon-Pro")
        self.assertEqual(
            body["messages"], [{"role": "user", "content": "hello"}])

    def test_codearts_build_chat_body_drops_client_only_hints(self):
        payload = {
            "model": "GLM-5.2",
            "messages": [{"role": "user", "content": "hello"}],
            "store": False,
            "prompt_cache_retention": "24h",
        }
        before = copy.deepcopy(payload)
        body = wb_codearts.build_chat_body(payload)
        self.assertNotIn("store", body)
        self.assertNotIn("prompt_cache_retention", body)
        self.assertEqual(payload, before)
        self.assertEqual(body["model"], "GLM-5.2")


class CodexCatalogAndRedactTests(unittest.TestCase):
    def test_codex_models_payload_version_gate_and_media_skip(self):
        import wb_http_models

        entries = [
            {
                "id": "intl:gpt-5.4",
                "name": "GPT 5.4",
                "description_en": "Coding flagship",
                "context_length": 272000,
                "supports_vision": True,
                "reasoning_efforts": ["low", "medium", "high", "xhigh", "max", "disabled"],
                "default_reasoning_effort": "max",
            },
            {
                "id": "plain-text",
                "reasoning_efforts": ["off", "high"],
            },
            {"id": "img-gen", "mode": "image_generation"},
            {"id": "vid-gen", "type": "video_generation"},
        ]
        legacy = wb_http_models.build_codex_models_payload(entries, "0.137.9")["models"]
        self.assertEqual(len(legacy), 2)
        self.assertEqual(legacy[0]["slug"], "intl:gpt-5.4")
        self.assertEqual(legacy[0]["input_modalities"], ["text", "image"])
        self.assertNotIn("default_reasoning_level", legacy[0])
        self.assertEqual(
            [lvl["effort"] for lvl in legacy[0]["supported_reasoning_levels"]],
            ["low", "medium", "high", "xhigh", "none"],
        )
        self.assertNotIn("context_window", legacy[1])
        self.assertEqual(legacy[1]["input_modalities"], ["text"])

        modern = wb_http_models.build_codex_models_payload(entries, "0.145.0")["models"]
        self.assertEqual(modern[0]["default_reasoning_level"], "max")
        self.assertEqual(
            [lvl["effort"] for lvl in modern[0]["supported_reasoning_levels"]],
            ["low", "medium", "high", "xhigh", "max", "disabled"],
        )

    def test_redact_roundtrip_json_and_char_by_char_stream(self):
        import json as _json
        import wb_redact

        secret_word = 'val"with\\quote'
        session = wb_redact.RedactSession({
            "enabled": True,
            "words": ["InternalCodename", "ProjectPhoenix", secret_word],
            "allow": ["ProjectPhoenix"],
        })
        raw = (
            'key=sk-proj-1234567890abcdefghij auth=Bearer tok_1234567890abcdefghij '
            'db=postgres://user:superpass@host/db password="mysecret123" '
            'code=InternalCodename ok=ProjectPhoenix q=' + secret_word
        )
        r1 = session.redact_text(raw)
        r2 = session.redact_text(raw)
        self.assertEqual(r1, r2)
        for leak in ("sk-proj-1234567890abcdefghij", "tok_1234567890abcdefghij", "superpass", "mysecret123", "InternalCodename"):
            self.assertNotIn(leak, r1)
        self.assertIn("ProjectPhoenix", r1)
        self.assertEqual(session.restore_text(r1), raw)

        tok = session.redact_text(secret_word)
        msg = {
            "choices": [{
                "message": {
                    "content": "got " + tok,
                    "tool_calls": [{"function": {"name": "echo", "arguments": _json.dumps({"arg": tok})}}],
                }
            }]
        }
        session.restore_chat_response(msg)
        self.assertEqual(msg["choices"][0]["message"]["content"], "got " + secret_word)
        parsed = _json.loads(msg["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"])
        self.assertEqual(parsed["arg"], secret_word)

        stream_in = "a { b {{not_token}} " + tok + " end"
        sr = session.make_stream_restorer(json_escape=False)
        out = "".join(sr.feed(ch) for ch in stream_in) + sr.flush()
        self.assertEqual(out, "a { b {{not_token}} " + secret_word + " end")


if __name__ == "__main__":
    unittest.main()
