# -*- coding: utf-8 -*-
"""Tests for 5.13.x client extras, truncated tool_call JSON validation, and task sweep."""

import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import wb_classic_sse
import wb_identity
import wb_management_tasks
import wb_tasks


class ClientExtrasTests(unittest.TestCase):
    def test_fills_missing_extras_without_overwriting_or_mutating(self):
        orig = {
            "model": "deepseek-v4.1-flash",
            "reasoning_effort": "high",
            "messages": [{"role": "user", "content": "hi"}],
        }
        out = wb_identity.inject_client_extras(
            orig, cli_version="2.185.0", conv_id="conv-abc", turn_request_id="turn-1"
        )
        self.assertIsNot(out, orig)
        self.assertNotIn("cache_retention", orig)
        self.assertEqual(out["cache_retention"], "long")
        self.assertEqual(out["reasoning_summary"], "auto")
        ev = out["extra_vars"]
        self.assertEqual(ev["initiator"], "user")
        self.assertEqual(ev["interactionType"], "chat")
        hm = json.loads(ev["harnessMetadata"])
        self.assertEqual(hm["schemaVersion"], 1)
        self.assertEqual(hm["harnessVersion"], "2.185.0")
        self.assertEqual(hm["stepIndex"], 0)
        self.assertEqual(hm["agent"], {"depth": 0})
        self.assertEqual(hm["contextWindowId"].split("-")[2][0], "7")

        out2 = wb_identity.inject_client_extras(
            orig, cli_version="2.185.0", conv_id="conv-abc", turn_request_id="turn-2"
        )
        self.assertEqual(
            json.loads(out2["extra_vars"]["harnessMetadata"])["contextWindowId"],
            hm["contextWindowId"],
        )

    def test_disabled_thinking_omits_summary_and_existing_keys_win(self):
        body = {
            "messages": [{"role": "tool", "content": "ok"}],
            "thinking": {"type": "disabled"},
            "cache_retention": "short",
            "extra_vars": {"initiator": "custom"},
        }
        out = wb_identity.inject_client_extras(body, conv_id="c1")
        self.assertEqual(out["cache_retention"], "short")
        self.assertNotIn("reasoning_summary", out)
        self.assertEqual(out["extra_vars"], {"initiator": "custom"})

        agent_body = {"messages": [{"role": "tool", "content": "ok"}]}
        out_agent = wb_identity.inject_client_extras(agent_body, conv_id="c2")
        self.assertEqual(out_agent["extra_vars"]["initiator"], "agent")


class StreamToolCallValidatorTests(unittest.TestCase):
    def test_valid_and_empty_tool_calls_pass(self):
        v = wb_classic_sse.StreamToolCallValidator()
        v.observe_chunk({"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "c1", "function": {"name": "search", "arguments": '{"q":'}},
        ]}}]})
        v.observe_chunk({"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": '"hi"}'}},
            {"index": 1, "id": "c2", "function": {"name": "ping", "arguments": ""}},
        ]}}]})
        self.assertIsNone(v.truncated_call())

    def test_truncated_tool_call_detected(self):
        v = wb_classic_sse.StreamToolCallValidator()
        v.observe_chunk({"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "c1", "function": {"name": "write_file", "arguments": '{"path":"a.py","content":"x'}},
        ]}}]})
        res = v.truncated_call()
        self.assertIsNotNone(res)
        self.assertEqual(res[0], "write_file")


class TaskSweepTests(unittest.TestCase):
    def _acct(self, uid="cn-1"):
        return SimpleNamespace(
            uid=uid, nickname="测试号", realm="cn",
            is_api_key=False, account_banned=False,
            refresh_revocation_confirmed=False,
            is_enterprise=lambda: False,
        )

    def test_sweep_accepts_and_claims_only_without_reporting(self):
        acc = self._acct("sweep-u1")
        tasks_default = [
            {"task_code": "t_new", "status": "not_accepted", "current": 0, "target": 1},
            {"task_code": "t_done", "status": "completed", "current": 1, "target": 1},
            {"task_code": "t_prog", "status": "accepted", "current": 2, "target": 2},
            {"task_code": "t_claimed", "status": "claimed", "current": 1, "target": 1},
            {"task_code": "black_cat", "status": "not_accepted", "current": 0, "target": 1},
        ]
        with mock.patch.object(wb_tasks, "fetch_growth_tasks", side_effect=[tasks_default, []]), \
                mock.patch.object(wb_tasks, "accept_tasks", return_value={"ok": True, "accepted": ["t_new"], "failed": []}) as m_accept, \
                mock.patch.object(wb_tasks, "claim_task", side_effect=[
                    {"ok": True, "credit": 30},
                    {"ok": True, "credit": 20},
                ]) as m_claim, \
                mock.patch.object(wb_tasks, "report_events") as m_report:
            res = wb_tasks.sweep_growth_tasks(acc, gap=0)

        self.assertTrue(res["ok"])
        self.assertEqual(res["accepted"], 1)
        self.assertEqual(res["claimed"], 2)
        self.assertEqual(res["credit_added"], 50)
        m_accept.assert_called_once_with(acc, ["t_new"], mp=False)
        self.assertEqual(m_claim.call_count, 2)
        m_report.assert_not_called()

    def test_sweep_lock_prevents_concurrent_overlap(self):
        acc = self._acct("sweep-lock")
        lock = wb_tasks._get_sweep_lock(acc.uid)
        self.assertTrue(lock.acquire(blocking=False))
        try:
            res = wb_tasks.sweep_growth_tasks(acc, gap=0)
            self.assertTrue(res.get("busy"))
        finally:
            lock.release()

    def test_management_tasks_sweep_single_and_batch(self):
        a1 = self._acct("u1")
        pool = SimpleNamespace(
            get=lambda u: a1 if u == "u1" else None,
            task_accounts=lambda realm: [a1] if realm == "cn" else [],
        )
        app = SimpleNamespace(
            POOL=pool,
            invalidate_tasks_cache=mock.Mock(),
            add_log_entry=mock.Mock(),
        )
        fake_res = {"ok": True, "uid": "u1", "nickname": "测试号", "accepted": 1, "claimed": 1,
                    "credit_added": 25, "failed": 0, "logs": ["ok"], "msg": "清扫完成"}
        with mock.patch.object(wb_tasks, "sweep_growth_tasks", return_value=fake_res):
            r_single = wb_management_tasks.tasks_sweep(app, {"uid": "u1"})
            self.assertTrue(r_single["ok"])
            self.assertEqual(r_single["claimed"], 1)
            r_batch = wb_management_tasks.tasks_sweep(app, {})
            self.assertEqual(r_batch["credit_added"], 25)

    def test_sweep_skips_accept_for_auto_tasks_and_claims_completed_auto(self):
        acc = self._acct("sweep-auto")
        tasks = [
            {"task_code": "auto_todo", "task_type": "auto", "status": "not_accepted", "current": 0, "target": 1},
            {"task_code": "auto_done", "task_type": "auto", "status": "not_accepted", "current": 1, "target": 1},
        ]
        with mock.patch.object(wb_tasks, "fetch_growth_tasks", side_effect=[tasks, []]), \
             mock.patch.object(wb_tasks, "accept_tasks") as m_accept, \
             mock.patch.object(wb_tasks, "claim_task", return_value={"ok": True, "credit": 30}) as m_claim:
            res = wb_tasks.sweep_growth_tasks(acc, gap=0)
        self.assertTrue(res["ok"])
        m_accept.assert_not_called()
        m_claim.assert_called_once_with(acc, "auto_done", mp=False)

    def test_stream_validator_merges_indexless_continuations(self):
        v = wb_classic_sse.StreamToolCallValidator()
        v.observe_chunk({"choices": [{"delta": {"tool_calls": [
            {"id": "call_1", "function": {"name": "read", "arguments": '{"a":'}}
        ]}}]})
        v.observe_chunk({"choices": [{"delta": {"tool_calls": [
            {"function": {"arguments": "1}"}}
        ]}}]})
        self.assertIsNone(v.truncated_call())

    def test_reasoning_requested_skips_disabled_values(self):
        self.assertFalse(wb_identity._reasoning_requested({"reasoning_effort": "none"}))
        self.assertFalse(wb_identity._reasoning_requested({"reasoning_effort": ""}))
        self.assertFalse(wb_identity._reasoning_requested({"reasoning_effort": "off"}))
        self.assertFalse(wb_identity._reasoning_requested({"thinking": {"type": "disabled"}, "reasoning_effort": "high"}))
        self.assertTrue(wb_identity._reasoning_requested({"reasoning_effort": "medium"}))


if __name__ == "__main__":
    unittest.main()
