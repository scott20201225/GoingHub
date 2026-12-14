# -*- coding: utf-8 -*-
"""11-128 分级内容抢救与成功步骤记忆缓存测试。

Run with: python tests/_test_content_rescue.py
"""
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import wb_accounts
import wb_prompt
import wb_proxy as P
import wb_rescue
import wb_settings


class _DummyResp(object):
    def __init__(self, body=b'{"id":"ok"}'):
        self._body = body

    def read(self):
        return self._body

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


class ContentRescueUnitTests(unittest.TestCase):
    def test_rescue_key_sensitivity_and_stability(self):
        msgs_a = [
            {"role": "system", "content": "SYS A"},
            {"role": "user", "content": "hello 1"},
        ]
        msgs_b = [
            {"role": "system", "content": "SYS A"},
            {"role": "user", "content": "completely different user prompt"},
        ]
        msgs_c = [
            {"role": "system", "content": "SYS B"},
            {"role": "user", "content": "hello 1"},
        ]
        tools_1 = [{"type": "function", "function": {"name": "Read"}}]
        tools_2 = [{"type": "function", "function": {"name": "Write"}}]

        k1 = wb_rescue.rescue_key("intl", "deepseek-v4.1-flash", "passthrough", msgs_a, tools_1)
        k2 = wb_rescue.rescue_key("intl", "deepseek-v4.1-flash", "passthrough", msgs_b, tools_1)
        self.assertEqual(k1, k2, "user message edits must keep same rescue fingerprint")
        self.assertNotEqual(
            k1, wb_rescue.rescue_key("cn", "deepseek-v4.1-flash", "passthrough", msgs_a, tools_1))
        self.assertNotEqual(
            k1, wb_rescue.rescue_key("intl", "glm-5.3", "passthrough", msgs_a, tools_1))
        self.assertNotEqual(
            k1, wb_rescue.rescue_key("intl", "deepseek-v4.1-flash", "append", msgs_a, tools_1))
        self.assertNotEqual(
            k1, wb_rescue.rescue_key("intl", "deepseek-v4.1-flash", "passthrough", msgs_c, tools_1))
        self.assertNotEqual(
            k1, wb_rescue.rescue_key("intl", "deepseek-v4.1-flash", "passthrough", msgs_a, tools_2))

    def test_apply_rescue_stages_non_mutating(self):
        body = {
            "model": "deepseek-v4.1-flash",
            "messages": [
                {"role": "system", "content": "Custom template X"},
                {"role": "user", "content": "actual task"},
            ],
            "tools": [{
                "type": "function",
                "function": {"name": "Bash", "description": "x" * 200},
            }],
        }
        orig_msgs = list(body["messages"])

        s1 = wb_rescue.apply_rescue_stage(body, 1)
        self.assertEqual(s1["messages"][0]["role"], "system")
        self.assertEqual(s1["messages"][0]["content"], wb_prompt.DEGRADED_PROMPT)
        self.assertIn("[Context]\nCustom template X", s1["messages"][1]["content"])
        self.assertEqual(body["messages"], orig_msgs)

        s2 = wb_rescue.apply_rescue_stage(body, 2)
        self.assertEqual(len(s2["messages"]), 2)
        self.assertEqual(s2["messages"][0]["content"], wb_prompt.DEGRADED_PROMPT)
        self.assertEqual(s2["messages"][1]["content"], "actual task")

        s3 = wb_rescue.apply_rescue_stage(s1, 3)
        self.assertEqual(s3["messages"][0]["content"], wb_prompt.DEGRADED_PROMPT)
        self.assertEqual(s3["messages"][1]["content"], "actual task")
        self.assertLessEqual(len(s3["tools"][0]["function"]["description"]), 120)

    def test_memory_ttl_and_lru_eviction(self):
        mem = wb_rescue.ContentRescueMemory(ttl=30.0, max_entries=2)
        self.assertTrue(mem.is_empty())
        mem.remember("k1", 1, now=100.0)
        mem.remember("k2", 2, now=101.0)
        self.assertFalse(mem.is_empty())
        self.assertEqual(mem.get("k1", now=102.0), 1)  # promotes k1, k2 becomes LRU
        mem.remember("k3", 3, now=103.0)  # evicts k2
        self.assertEqual(mem.get("k2", now=104.0), 0)
        self.assertEqual(mem.get("k1", now=104.0), 1)
        self.assertEqual(mem.get("k3", now=104.0), 3)
        # Expire after 30s TTL
        self.assertEqual(mem.get("k1", now=135.0), 0)
        mem.invalidate("k3")
        self.assertEqual(mem.get("k3", now=105.0), 0)
        self.assertTrue(mem.is_empty())


class OpenUpstreamRescueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_accounts_dir = P.ACCOUNTS_DIR
        self._old_pool = P.POOL
        self._old_urlopen = wb_accounts.urlopen
        P.ACCOUNTS_DIR = self.tmp.name
        P.CONTENT_RESCUE.reset()
        P.PROMPT_DEGRADE.reset()
        wb_settings.set_model_fallback_config(
            self.tmp.name, {"enabled": False, "auto_chain": False, "chains": {}})

    def tearDown(self):
        P.CONTENT_RESCUE.reset()
        P.PROMPT_DEGRADE.reset()
        wb_accounts.urlopen = self._old_urlopen
        P.POOL = self._old_pool
        P.ACCOUNTS_DIR = self._old_accounts_dir
        self.tmp.cleanup()

    def _err_11_128(self, url, status=400):
        detail = json.dumps({"code": "11-128", "msg": "unapproved channel"}).encode()
        return urllib.error.HTTPError(url, status, "Bad Request", {}, io.BytesIO(detail))

    def test_empty_cache_skips_hashing_until_rescue_learns_then_replays(self):
        acc = wb_accounts.Account({"uid": "rescue-acc-1", "accessToken": "tok-1", "realm": "intl"})
        P.POOL = _StubPool([acc])
        sent_bodies = []

        def fake_urlopen(req, timeout=None, proxy=None):
            body = json.loads(req.data.decode("utf-8"))
            sent_bodies.append(body)
            sys_msg = body["messages"][0]["content"]
            if "FINGERPRINT-BAD" in sys_msg:
                raise self._err_11_128(req.full_url, 400)
            return _DummyResp()

        wb_accounts.urlopen = fake_urlopen
        payload = {
            "model": "deepseek-v4.1-flash",
            "messages": [
                {"role": "system", "content": "FINGERPRINT-BAD template"},
                {"role": "user", "content": "solve X"},
            ],
        }

        with mock.patch("wb_rescue.rescue_key", wraps=wb_rescue.rescue_key) as spy:
            resp, used_acc, _ = P.open_upstream(payload, target_realm="intl")
            resp.close()
            self.assertEqual(used_acc.uid, "rescue-acc-1")
            self.assertEqual(len(sent_bodies), 2)  # raw rejected, stage 1 succeeded
            self.assertEqual(spy.call_count, 1)  # computed once only when remembering success
            self.assertEqual(acc.fails, 0)

        # Second identical request replays stage 1 immediately on attempt 1!
        sent_bodies.clear()
        resp2, _, _ = P.open_upstream(payload, target_realm="intl")
        resp2.close()
        self.assertEqual(len(sent_bodies), 1)
        self.assertEqual(sent_bodies[0]["messages"][0]["content"], wb_prompt.DEGRADED_PROMPT)

    def test_cached_hit_failing_11_128_invalidates_and_retries_raw(self):
        acc = wb_accounts.Account({"uid": "rescue-acc-2", "accessToken": "tok-2", "realm": "intl"})
        P.POOL = _StubPool([acc])
        payload = {
            "model": "glm-5.3",
            "messages": [
                {"role": "system", "content": "RAW-OK template"},
                {"role": "user", "content": "hello"},
            ],
        }
        rkey = wb_rescue.rescue_key("intl", "glm-5.3", "passthrough", payload["messages"])
        P.CONTENT_RESCUE.remember(rkey, 1)

        sent_systems = []

        def fake_urlopen(req, timeout=None, proxy=None):
            body = json.loads(req.data.decode("utf-8"))
            sys_txt = body["messages"][0]["content"]
            sent_systems.append(sys_txt)
            if sys_txt == wb_prompt.DEGRADED_PROMPT:
                raise self._err_11_128(req.full_url, 400)
            return _DummyResp()

        wb_accounts.urlopen = fake_urlopen
        resp, _, _ = P.open_upstream(payload, target_realm="intl")
        resp.close()
        # First call used cached stage 1 (DEGRADED_PROMPT) -> 11-128 -> invalidated & retried raw!
        self.assertEqual(len(sent_systems), 2)
        self.assertEqual(sent_systems[0], wb_prompt.DEGRADED_PROMPT)
        self.assertIn("RAW-OK", sent_systems[1])
        self.assertTrue(P.CONTENT_RESCUE.is_empty())

    def test_custom_mode_opted_out_and_exhausted_rescue_releases_slot(self):
        wb_settings.set_account_max_concurrent(self.tmp.name, 1)
        wb_settings.set_prompt_config(self.tmp.name, {"mode": "custom", "text": "STRICT CUSTOM"})
        acc = wb_accounts.Account({"uid": "rescue-acc-3", "accessToken": "tok-3", "realm": "intl"})
        P.POOL = _StubPool([acc])
        calls = []

        def reject_always(req, timeout=None, proxy=None):
            calls.append(1)
            raise self._err_11_128(req.full_url, 400)

        wb_accounts.urlopen = reject_always
        payload = {
            "model": "deepseek-v4.1-flash",
            "messages": [{"role": "user", "content": "hi"}],
        }
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            P.open_upstream(payload, target_realm="intl")
        self.assertEqual(len(calls), 1, "custom mode must opt out of rescue retries")
        self.assertIn(b"11-128", P.read_http_error(ctx.exception, 512))
        ctx.exception.close()
        self.assertEqual(P.account_inflight_snapshot(), {})

        # In passthrough mode, exhausting all 3 stages calls 4 times (raw + 3 stages) and releases slot
        wb_settings.set_prompt_config(self.tmp.name, {"mode": "passthrough"})
        calls.clear()
        with self.assertRaises(urllib.error.HTTPError) as ctx2:
            P.open_upstream(payload, target_realm="intl")
        self.assertEqual(len(calls), 4)
        self.assertIn(b"11-128", P.read_http_error(ctx2.exception, 512))
        ctx2.exception.close()
        self.assertEqual(P.account_inflight_snapshot(), {})

    def test_model_fallback_does_not_write_original_model_rescue_memory(self):
        wb_settings.set_model_fallback_config(
            self.tmp.name,
            {"enabled": True, "auto_chain": False, "chains": {"deepseek-v4.1-flash": ["glm-5.3"]}},
        )
        acc = wb_accounts.Account({"uid": "rescue-acc-4", "accessToken": "tok-4", "realm": "intl"})
        P.POOL = _StubPool([acc])

        def fake_urlopen(req, timeout=None, proxy=None):
            body = json.loads(req.data.decode("utf-8"))
            if body["model"].startswith("deepseek-v4.1-flash"):
                raise urllib.error.HTTPError(
                    req.full_url, 429, "Too Many Requests", {},
                    io.BytesIO(b'{"code":6004,"msg":"usage exceeds frequency limit"}'))
            # fallback model glm-5.3 gets 11-128 once then succeeds on stage 1
            if "BAD-SYS" in body["messages"][0]["content"]:
                raise self._err_11_128(req.full_url, 400)
            return _DummyResp()

        wb_accounts.urlopen = fake_urlopen
        payload = {
            "model": "deepseek-v4.1-flash",
            "messages": [
                {"role": "system", "content": "BAD-SYS"},
                {"role": "user", "content": "hi"},
            ],
        }
        resp, _, _ = P.open_upstream(payload, target_realm="intl")
        self.assertEqual(getattr(resp, "_wb_billed_model", None), "glm-5.3")
        resp.close()
        orig_key = wb_rescue.rescue_key("intl", "deepseek-v4.1-flash-sg", "passthrough", payload["messages"])
        self.assertEqual(P.CONTENT_RESCUE.get(orig_key), 0)


if __name__ == "__main__":
    unittest.main()
