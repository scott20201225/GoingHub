# -*- coding: utf-8 -*-
"""Regression tests for P1/P2 peer-parity remediations."""
import base64
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND = os.path.join(ROOT, "backend")
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

import wb_accounts
import wb_classic_content
import wb_classic_limits
import wb_classic_tools
import wb_identity
import wb_proxy
import wb_rescue
import wb_scheduler
import wb_settings
import wb_tasks


def _jwt(sub, exp=None, extra=None):
    def _b64(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode("utf-8")).rstrip(b"=").decode("ascii")
    payload = {"sub": sub}
    if exp is not None:
        payload["exp"] = exp
    if extra:
        payload.update(extra)
    return "%s.%s.sig" % (_b64({"alg": "none", "typ": "JWT"}), _b64(payload))


class P1RemediationTests(unittest.TestCase):
    def setUp(self):
        wb_proxy.reset_session_revocation_state()
        wb_accounts.reset_login_rate_window()
        wb_rescue.reset_after_tools_memory()

    def test_checkin_security_block_trips_until_next_beijing_midnight(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "u-sec.json")
            acc = wb_accounts.Account({
                "uid": "u-sec", "realm": "cn", "accessToken": "tok", "refreshToken": "rt",
                "product": "workbuddy", "enabled": True,
            }, path=path)
            with mock.patch.object(wb_accounts, "http_json", return_value={
                "code": 10003, "msg": "blocked for security reasons, please try tomorrow"
            }):
                res = acc._checkin_upstream()
            self.assertFalse(res["ok"])
            self.assertEqual(res["state"], "blocked")
            self.assertGreater(acc.checkin_blocked_until, time.time() + 60)
            self.assertFalse(acc.can_checkin())
            # Survives reload
            with open(path, encoding="utf-8") as fh:
                reloaded = wb_accounts.Account(json.load(fh), path=path)
            self.assertEqual(reloaded.checkin_blocked_until, acc.checkin_blocked_until)
            self.assertFalse(reloaded.can_checkin())

    def test_note_success_and_revive_balance_respect_request_start_time(self):
        acc = wb_accounts.Account({"uid": "u-conc", "realm": "cn", "accessToken": "tok", "enabled": True})
        now = time.time()
        acc.note_error("rate limited", cooldown=60, model="deepseek-v4.1-flash")
        acc.note_error("account cool", cooldown=60)
        # Older request started 10s ago cannot clear failure recorded now
        acc.note_success(model="deepseek-v4.1-flash", request_started_at=now - 10)
        self.assertIn("deepseek-v4.1-flash", acc.model_cooldowns)
        self.assertGreater(acc.cooldown_until, now)
        # Newer request started 10s in the future clears them
        acc.note_success(model="deepseek-v4.1-flash", request_started_at=now + 10)
        self.assertNotIn("deepseek-v4.1-flash", acc.model_cooldowns)
        self.assertEqual(acc.cooldown_until, 0.0)

        acc.credits = {"remain": 100, "used": 0, "size": 100}
        acc.note_balance_cooled("402")
        self.assertFalse(acc.revive_balance_cooldown(credits_updated_at=time.time() - 5))
        self.assertTrue(acc.revive_balance_cooldown(credits_updated_at=time.time() + 5))

    def test_fetch_credits_and_probe_skip_banned_and_jwt_only_enterprise_streak(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool = wb_accounts.AccountPool(tmp)
            banned = wb_accounts.Account({
                "uid": "u-ban", "realm": "cn", "accessToken": "tok", "enabled": True,
                "accountBanned": True,
            }, path=os.path.join(tmp, "u-ban.json"))
            pool.add(banned)
            with mock.patch.object(banned, "_fetch_credits_raw", side_effect=AssertionError("must not fetch banned")):
                res = banned.fetch_credits()
            self.assertFalse(res["ok"])
            self.assertIn("封禁", res["error"])

            # JWT-only enterprise account skipped by run_streak_bonus
            ent_tok = _jwt("u-ent", time.time() + 3600, {"enterprise_id": "ent-jwt-1"})
            ent = wb_accounts.Account({
                "uid": "u-ent", "realm": "cn", "accessToken": ent_tok, "enabled": True,
            })
            ent.enterprise_id = ""
            self.assertTrue(ent.is_enterprise())
            self.assertFalse(bool(ent.enterprise_id))
            out = wb_tasks.run_streak_bonus(ent)
            self.assertTrue(out["ok"])
            self.assertIn("企业版", out["msg"])

    def test_after_tools_11153_repair_and_memory(self):
        payload = {"messages": [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "ok"},
            {"role": "user", "content": "next"},
        ]}
        fixed = wb_rescue.repair_after_tools_payload(payload)
        self.assertIsNotNone(fixed)
        self.assertEqual(fixed["messages"][2]["role"], "tool")
        self.assertEqual(fixed["messages"][3], {"role": "assistant", "content": ""})
        self.assertEqual(fixed["messages"][4]["role"], "user")
        # Original untouched
        self.assertEqual(len(payload["messages"]), 4)
        # Memory applies preemptively
        wb_rescue.remember_after_tools("u1", "deepseek-v4.1-flash")
        applied = wb_rescue.apply_remembered_after_tools("u1", "deepseek-v4.1-flash", payload)
        self.assertEqual(len(applied["messages"]), 5)

    def test_refresh_unsure_backoff_steps_and_exhaustion(self):
        self.assertEqual(wb_accounts.refresh_unsure_backoff_seconds(1), 60.0)
        self.assertEqual(wb_accounts.refresh_unsure_backoff_seconds(2), 120.0)
        self.assertEqual(wb_accounts.refresh_unsure_backoff_seconds(3), 240.0)
        self.assertEqual(wb_accounts.refresh_unsure_backoff_seconds(4), 480.0)
        self.assertEqual(wb_accounts.refresh_unsure_backoff_seconds(5), 960.0)
        self.assertEqual(wb_accounts.refresh_unsure_backoff_seconds(9), 960.0)

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "u-ru.json")
            acc = wb_accounts.Account({
                "uid": "u-ru", "realm": "cn", "accessToken": "at", "refreshToken": "rt",
                "expiresAt": time.time() + 3600,
            }, path=path)
            with mock.patch.object(wb_accounts, "http_json", side_effect=RuntimeError("HTTP 502 Bad Gateway")):
                self.assertFalse(acc.refresh())
            self.assertEqual(acc.refresh_unsure_streak, 1)
            self.assertEqual(acc.refresh_unsure_total, 1)
            self.assertGreater(acc._refresh_unsure_next_at, time.time() + 50)
            # prepare_refresh blocks while in backoff window
            with mock.patch.object(acc, "refresh", side_effect=AssertionError("must back off")):
                self.assertFalse(wb_accounts.prepare_refresh(acc)())
            # 5 more failures hit same-streak limit 6 -> exhausted
            for _ in range(5):
                acc._note_refresh_unsure("HTTP 502 Bad Gateway")
            self.assertTrue(acc.refresh_unsure_exhausted)
            acc.note_success()
            self.assertEqual(acc.refresh_unsure_streak, 0)
            self.assertFalse(acc.refresh_unsure_exhausted)

    def test_revocation_hold_blocks_background_and_stale_200_cannot_clear(self):
        now = time.time()
        wb_proxy.note_session_revocation("cn", "x1", "", now=now)
        wb_proxy.note_session_revocation("cn", "x2", "", now=now + 1)
        # Pre-trip response cannot clear the newer hold
        self.assertFalse(wb_proxy.clear_session_revocation_hold("cn", "", request_started_at=now - 5))
        self.assertGreater(wb_proxy.session_revocation_hold_remaining("cn", "", now=now + 2), 100)
        # Post-trip response clears it
        self.assertTrue(wb_proxy.clear_session_revocation_hold("cn", "", request_started_at=now + 5))
        self.assertEqual(wb_proxy.session_revocation_hold_remaining("cn", "", now=now + 5), 0.0)

    def test_login_rate_window_blocks_fourth_same_uid_without_force(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool = wb_accounts.AccountPool(tmp)
            with mock.patch.object(pool, "_start_login", return_value={"state": "s", "authUrl": "u"}):
                for _ in range(3):
                    pool.start_login(realm="cn", relogin_uid="u-hot")
                with self.assertRaises(RuntimeError) as ctx:
                    pool.start_login(realm="cn", relogin_uid="u-hot")
                self.assertIn("11140", str(ctx.exception))
                res = pool.start_login(realm="cn", relogin_uid="u-hot", force=True)
                self.assertEqual(res["state"], "s")

    def test_inline_tool_schemas_all_models_and_cn_auto_switch_no_cli(self):
        body = {
            "model": "deepseek-v4.1-flash",
            "tools": [{
                "type": "function",
                "function": {
                    "name": "lookup",
                    "parameters": {
                        "type": "object",
                        "$defs": {"Item": {"type": "object", "properties": {"id": {"type": "string"}}}},
                        "properties": {"item": {"$ref": "#/$defs/Item"}},
                    },
                },
            }],
        }
        out = wb_classic_tools.inline_tool_schemas(body)
        schema = out["tools"][0]["function"]["parameters"]
        self.assertNotIn("$defs", schema)
        self.assertEqual(schema["properties"]["item"]["type"], "object")

        with tempfile.TemporaryDirectory() as tmp:
            wb_settings.set_auto_switch_product(tmp, True)
            wb_settings.set_auto_switch_products(tmp, ["workbuddy", "vscode", "cli"])
            acct = wb_accounts.Account({"uid": "u-cn-sw", "realm": "cn", "accessToken": "tok",
                                        "product": "workbuddy", "enabled": True})
            seen_targets = []
            def _fake_set(target):
                seen_targets.append(target)
                return True
            acct.set_product = _fake_set
            with mock.patch.object(wb_proxy, "ACCOUNTS_DIR", tmp):
                self.assertTrue(wb_classic_limits._try_switch_product(acct, "deepseek-v4.1-flash"))
                seen_targets.clear()
                # Second switch must not land on CLI for CN
                self.assertTrue(wb_classic_limits._try_switch_product(acct, "deepseek-v4.1-flash"))
            self.assertNotIn("cli", seen_targets)

    def test_dsml_string_false_thinking_split_and_11128(self):
        calls, clean = wb_classic_tools.parse_dsml_tool_calls(
            '<||DSML|| calls><||DSML|| invoke name="run_code">'
            '<||DSML|| parameter name="code" string="true">x=1</||DSML|| parameter>'
            '<||DSML|| parameter name="timeout" string="false">30</||DSML|| parameter>'
            '<||DSML|| parameter name="dry" string="false">false</||DSML|| parameter>'
            '</||DSML|| invoke></||DSML|| calls>'
        )
        self.assertIsNotNone(calls)
        args = json.loads(calls[0]["arguments"])
        self.assertEqual(args["code"], "x=1")
        self.assertEqual(args["timeout"], 30)
        self.assertIs(args["dry"], False)

        msg = {"role": "assistant", "content": "<thinking>plan carefully</thinking>hello world"}
        self.assertTrue(wb_classic_tools.extract_thinking_from_message(msg))
        self.assertEqual(msg["reasoning_content"], "plan carefully")
        self.assertEqual(msg["content"], "hello world")

        splitter = wb_classic_tools.ThinkingStreamSplitter()
        out1 = splitter.feed("<think")
        out2 = splitter.feed("ing>abc</think")
        out3 = splitter.feed("ing>body")
        self.assertEqual(out1, [])
        self.assertEqual(out2, [("reasoning", "abc")])
        self.assertEqual(out3, [("text", "body")])

        cleaned = wb_classic_content.sanitize_text("system error 11128 happened", identity=True, billing=False)
        self.assertIn("11-128", cleaned)
        self.assertNotIn("11128", cleaned)

        echoed = wb_classic_content.strip_reasoning_echo("this is my reasoning text and final answer", "this is my reasoning text")
        self.assertEqual(echoed, "and final answer")

    def test_cn_linux_chat_and_refresh_headers(self):
        with tempfile.TemporaryDirectory() as tmp:
            wb_settings.set_upstream_config(tmp, {"client_platform": "linux"})
            acc = wb_accounts.Account({
                "uid": "u-lx", "realm": "cn", "accessToken": "at", "refreshToken": "rt",
                "product": "workbuddy", "enabled": True,
            })
            acc.accounts_dir = tmp
            h = acc.headers(purpose="chat")
            self.assertEqual(h["X-Client-Platform"], "linux")
            self.assertEqual(h["X-Private-Data"], "false")
            self.assertEqual(h["Accept"], "application/json")
            self.assertEqual(h["X-Agent-Runtime"], "local-agent")
            self.assertNotIn("Origin", h)
            self.assertIn("x-stainless-os", h)

            captured = {}
            def _fake_http(url, data=None, method="POST", headers=None, timeout=30, proxy=None):
                captured["url"] = url
                captured["headers"] = dict(headers or {})
                return {"code": 0, "data": {"accessToken": "new-at", "refreshToken": "new-rt"}}
            with mock.patch.dict(os.environ, {"WB_GO_PARENT": "0"}), \
                 mock.patch.object(wb_accounts, "http_json", side_effect=_fake_http):
                acc._refresh_locked()
            self.assertTrue(captured["url"].startswith("https://www.workbuddy.cn/"))
            rh = captured["headers"]
            self.assertEqual(rh["X-Domain"], "www.workbuddy.cn")
            self.assertIn("X-Request-ID", rh)
            self.assertNotIn("Origin", rh)
            self.assertNotIn("X-CodeBuddy-Request", rh)
            self.assertNotIn("traceparent", rh)


if __name__ == "__main__":
    unittest.main(verbosity=2)
