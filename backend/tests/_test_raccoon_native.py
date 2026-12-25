# -*- coding: utf-8 -*-
"""商汤小浣熊原生模块 (wb_raccoon.py) 单元测试。

覆盖：
  - 默认关闭与配置读写 / 脱敏输出
  - 6 种凭证导入格式（回调 URL、裸 auth code、JSON、裸 JWT、IAM token、脏 RT==AT 清洗）
  - 本机桌面端 auth.json 只读扫描（脱敏）与导入
  - OAuth 环回流程（oauth_start -> oauth_callback_get -> oauth_poll）
  - 单飞续期 + 30 天 IAM 会话到顶检测（session_capped）
  - 可信设备绑定（正常绑定 + 100002 已绑定识别）
  - 模型目录刷新与隐藏模型开关
  - 对话请求规整（title 移至 X-RACCOON-Title、temperature 剥离、min_output_tokens）、SSE 转发、首帧报错拦截、max_tokens 范围自降重发
  - 生图与 multipart 改图（含尺寸夹紧）
  - 余额、账单明细、桌面/移动签到、保活与 wb_scheduler 钩子

Run with: python tests/_test_raccoon_native.py
"""
import base64
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "backend"))

from _isolated_dirs import isolated_data_dirs  # noqa: E402
_TMP = isolated_data_dirs("wb-raccoon-native-")

import wb_raccoon as R  # noqa: E402
import wb_scheduler  # noqa: E402
from _fake_raccoon import (  # noqa: E402
    SAMPLE_PNG_B64, make_jwt, patch_raccoon_module, start_server, stop_server,
)


class RaccoonNativeTests(unittest.TestCase):
    def setUp(self):
        R.invalidate_pool()
        self.accounts_dir = tempfile.mkdtemp(prefix="rac-acct-")
        self.srv, self.state, self.base = start_server()
        self.restore = patch_raccoon_module(R, self.base)

    def tearDown(self):
        for t in threading.enumerate():
            if t.name == "raccoon-auto-checkin" and t.is_alive():
                t.join(timeout=5.0)
        R.invalidate_pool(self.accounts_dir)
        self.restore()
        stop_server(self.srv)

    def test_01_default_config_and_save(self):
        cfg = R.load_config(self.accounts_dir)
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["max_concurrent"], 2)
        self.assertEqual(cfg["soft_cooldown_max_seconds"], 600.0)
        self.assertFalse(R.configured(self.accounts_dir))

        saved = R.save_config(self.accounts_dir, {
            "enabled": True,
            "max_concurrent": 3,
            "min_output_tokens": 1024,
            "soft_cooldown_seconds": 0,
            "soft_cooldown_max_seconds": 900,
        })
        self.assertTrue(saved["enabled"])
        self.assertEqual(saved["max_concurrent"], 3)
        self.assertEqual(saved["min_output_tokens"], 1024)
        self.assertEqual(saved["soft_cooldown_seconds"], 0.0)
        self.assertEqual(saved["soft_cooldown_max_seconds"], 900.0)
        self.assertTrue(R.configured(self.accounts_dir))
        masked = R.masked_config(self.accounts_dir)
        self.assertTrue(masked["configured"])
        self.assertNotIn("accounts_dir", masked)

    def test_client_version_non_ascii_rejected_without_persisting(self):
        import os as _os
        # Non-ASCII version (e.g. fullwidth dot from IME) must raise before writing settings.json.
        with self.assertRaises(ValueError):
            R.save_config(self.accounts_dir, {"enabled": True, "client_version": "1．3．2"})
        raw_path = _os.path.join(self.accounts_dir, "settings.json")
        raw = ""
        if _os.path.exists(raw_path):
            with open(raw_path, encoding="utf-8") as fh:
                raw = fh.read()
        self.assertNotIn("1．3．2", raw)
        # Valid ASCII version still saves normally (with v prefix normalization).
        saved = R.save_config(self.accounts_dir, {"client_version": "1.3.2"})
        self.assertEqual(saved["client_version"], "v1.3.2")
        R.save_config(self.accounts_dir, {"client_version": "v1.3.2"})
        self.assertEqual(R.load_config(self.accounts_dir)["client_version"], "v1.3.2")

    def test_client_version_disable_bypasses_stale_bad_version(self):
        import json
        import os as _os
        R.save_config(self.accounts_dir, {"enabled": True, "client_version": "v1.3.2"})
        raw_path = _os.path.join(self.accounts_dir, "settings.json")
        with open(raw_path, encoding="utf-8") as fh:
            data = json.load(fh)
        data["raccoon"]["client_version"] = "v1．3．2"
        with open(raw_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        # Still enabled with bad version -> 400 refusal, Go policy protected.
        with self.assertRaises(ValueError):
            R.save_config(self.accounts_dir, {"client_version": "v1．3．2"})
        # Partial disable patch inheriting stored bad version -> allowed self-rescue.
        saved = R.save_config(self.accounts_dir, {"enabled": False})
        self.assertFalse(saved["enabled"])
        self.assertFalse(R.load_config(self.accounts_dir)["enabled"])
        # Full panel payload disable carrying stale non-ASCII input -> also allowed.
        R.save_config(self.accounts_dir, {"enabled": True, "client_version": "v1.3.2"})
        with open(raw_path, encoding="utf-8") as fh:
            data = json.load(fh)
        data["raccoon"]["client_version"] = "v1．3．2"
        with open(raw_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        saved2 = R.save_config(self.accounts_dir, {"enabled": False, "client_version": "v1．3．2"})
        self.assertFalse(saved2["enabled"])

    def test_02_import_formats_iam_and_dirty_rt_cleanup(self):
        cfg = R.save_config(self.accounts_dir, {"enabled": True, "credits_auto_claim": False})

        # 1) 回调 URL 导入
        res1 = R.import_credentials(
            cfg, "office-raccoon://auth/callback?code=ac_cb1")
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["account"]["uid"], "10086")

        # 2) 脏 RT == AT 时自动剥离 RT
        at_jwt = make_jwt("20001", exp_offset=7200)
        res2 = R.import_credentials(cfg, {
            "uid": "20001",
            "access_token": at_jwt,
            "refresh_token": at_jwt,
        })
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["account"]["uid"], "20001")
        pool = R.pool_for(self.accounts_dir, trigger_auto=False)
        acct2 = pool.get("20001")
        self.assertIsNotNone(acct2)
        self.assertEqual(acct2.auth.get("refresh_token", ""), "")

        # 3) IAM token 自动 /iam/confirm + /user_info 解析出数字 UID
        self.state.uid = "30009"
        self.state.iam_confirm_required = True
        self.state.iam_confirmed = False
        iam_jwt = make_jwt(
            "pu-temp-user",
            exp_offset=7200,
            iss="https://sso.sensetime.com/iam",
        )
        res3 = R.import_credentials(cfg, {"input": iam_jwt})
        self.assertTrue(res3["ok"])
        self.assertTrue(self.state.iam_confirmed)
        self.assertEqual(res3["account"]["uid"], "30009")

        # 4) JSON 文件格式：嵌套 auth/account、JSON 数组与 {"accounts": [...]} 批量导入
        orig_user_info = R.get_user_info
        R.get_user_info = lambda *a, **k: (_ for _ in ()).throw(R.RaccoonError("offline"))
        try:
            nested_jwt = make_jwt("40001", exp_offset=7200)
            res_nested = R.import_credentials(cfg, {
                "input": json.dumps({
                    "account": {"uid": "40001", "nickname": "嵌套JSON"},
                    "auth": {"access_token": nested_jwt, "refresh_token": "rt-40001"},
                })
            })
            self.assertTrue(res_nested["ok"])
            self.assertEqual(res_nested["account"]["uid"], "40001")
            self.assertEqual(res_nested["account"]["nickname"], "嵌套JSON")

            arr_a = make_jwt("40002", exp_offset=7200)
            arr_b = make_jwt("40003", exp_offset=7200)
            res_arr = R.import_credentials(cfg, {
                "input": json.dumps([
                    {"uid": "40002", "nickname": "批量A", "access_token": arr_a},
                    {"uid": "40003", "nickname": "批量B", "access_token": arr_b},
                ])
            })
            self.assertTrue(res_arr["ok"])
            self.assertEqual(res_arr["imported"], 2)
            self.assertEqual({a["uid"] for a in res_arr["accounts"]}, {"40002", "40003"})

            wrap_jwt = make_jwt("40004", exp_offset=7200)
            res_wrap = R.import_credentials(cfg, {
                "input": json.dumps({"accounts": [{"uid": "40004", "access_token": wrap_jwt}]})
            })
            self.assertTrue(res_wrap["ok"])
            self.assertEqual(res_wrap["imported"], 1)
            self.assertEqual(res_wrap["account"]["uid"], "40004")
        finally:
            R.get_user_info = orig_user_info

    def test_03_desktop_scan_and_import(self):
        desk_dir = tempfile.mkdtemp(prefix="rac-desktop-")
        auth_file = os.path.join(desk_dir, "auth.json")
        desk_jwt = make_jwt("55555", exp_offset=7200)
        with open(auth_file, "w", encoding="utf-8") as fh:
            json.dump({
                "uid": "55555",
                "nickname": "桌面小浣熊",
                "access_token": desk_jwt,
                "refresh_token": "rac-desk-rt",
            }, fh)

        cfg = R.save_config(self.accounts_dir, {
            "enabled": True,
            "client_dirs": [desk_dir],
        })
        orig_locs = R.desktop_locations
        try:
            R.desktop_locations = lambda extra_dirs=None: [{
                "path": auth_file,
                "source": "test",
                "exists": True,
                "size": os.path.getsize(auth_file),
            }]
            scanned = R.desktop_scan(cfg)
            cands = scanned["candidates"]
            self.assertEqual(len(cands), 1)
            self.assertEqual(cands[0]["uid"], "55555")
            self.assertNotIn(desk_jwt, cands[0]["token_masked"])
            self.assertTrue(cands[0]["has_refresh"])

            imp = R.desktop_import(cfg, [auth_file])
            self.assertTrue(imp["ok"])
            self.assertEqual(len(imp["imported"]), 1)
            pool = R.pool_for(self.accounts_dir, trigger_auto=False)
            self.assertIsNotNone(pool.get("55555"))
        finally:
            R.desktop_locations = orig_locs

    def test_04_oauth_loopback_flow(self):
        cfg = R.save_config(self.accounts_dir, {"enabled": True, "credits_auto_claim": False})
        started = R.oauth_start(cfg, port=8788)
        sid = started["session_id"]
        self.assertIn("desktop_callback=loopback", started["auth_url"])

        pending = R.oauth_poll(cfg, sid)
        self.assertEqual(pending["status"], "pending")

        self.state.uid = "77777"
        cb_status, cb_html = R.oauth_callback_get(cfg, {"code": ["ac_loop"], "state": [sid]})
        self.assertEqual(cb_status, 200)
        self.assertIn("授权成功", cb_html)

        polled = R.oauth_poll(cfg, sid)
        self.assertEqual(polled["status"], "done")
        self.assertTrue(polled["ok"])
        self.assertEqual(polled["account"]["uid"], "77777")

    def test_05_refresh_rotation_and_session_cap(self):
        cfg = R.save_config(self.accounts_dir, {"enabled": True, "credits_auto_claim": False})
        # 先导入一个快过期（剩余 60s）且有 RT 的账号
        soon_jwt = make_jwt("88888", exp_offset=60)
        R.import_credentials(cfg, {
            "uid": "88888",
            "access_token": soon_jwt,
            "refresh_token": "rt-initial",
        })
        pool = R.pool_for(self.accounts_dir, trigger_auto=False)
        acct = pool.get("88888")

        # 续期返回 < 300s 短票 -> 触发 30 天 IAM 会话到顶标记
        self.state.uid = "88888"
        self.state.oauth_refresh_cap = True
        R.keepalive(cfg)
        self.assertTrue(acct.auth.get("session_capped"))

        # 再用健康长票恢复
        self.state.oauth_refresh_cap = False
        long_jwt = make_jwt("88888", exp_offset=7200)
        R.import_credentials(cfg, {
            "uid": "88888",
            "access_token": long_jwt,
            "refresh_token": "rt-fresh",
        })
        self.assertFalse(acct.auth.get("session_capped"))

    def test_06_device_bind_and_already_bound(self):
        cfg = R.save_config(self.accounts_dir, {"enabled": True, "credits_auto_claim": False})
        R.import_credentials(cfg, {
            "uid": "10086",
            "access_token": make_jwt("10086"),
            "refresh_token": "rt-1",
        })
        b1 = R.bind_device(cfg, "10086")
        self.assertTrue(b1["ok"])
        self.assertEqual(b1["device_bound"], "bound")

        self.state.device_already_bound_error = True
        b2 = R.bind_device(cfg, "10086")
        self.assertTrue(b2["ok"])
        self.assertEqual(b2["device_bound"], "bound")

    def test_07_models_chat_stream_peek_and_max_tokens_clamp(self):
        cfg = R.save_config(self.accounts_dir, {"enabled": True, "credits_auto_claim": False})
        R.import_credentials(cfg, {
            "uid": "10086",
            "access_token": make_jwt("10086"),
            "refresh_token": "rt-1",
        })
        models_ref = R.refresh_models(cfg)
        self.assertGreaterEqual(models_ref["models"], 3)
        ids = {m["id"] for m in R.model_entries(cfg)}
        self.assertIn("raccoon-8c4485", ids)
        self.assertIn("sn-kimi-k3", ids)
        catalog_path = os.path.join(self.accounts_dir, "raccoon", "provider-catalog.json")
        self.assertTrue(os.path.exists(catalog_path), catalog_path)
        with open(catalog_path, encoding="utf-8") as fh:
            persisted = json.load(fh)
        routed = persisted["accounts"]["10086"]["models"]
        self.assertIn("raccoon-8c4485", routed)
        self.assertIn("sn-kimi-k3", routed)
        self.assertNotIn("raccoon-image-gen", routed)

        parsed = R._parse_catalog({
            "categories": [{
                "type": "chat",
                "default_model": "sn-glm-5-3",
                "models": [{
                    "name": "sn-glm-5-3",
                    "description": "GLM-5.3",
                    "display_description": "适合复杂办公任务、代码开发和调试等任务",
                    "tags": ["code", "reasoning"],
                }],
            }],
        })
        self.assertEqual(len(parsed), 1)
        fmt_entry = R._format_model_entry(parsed[0], 0)
        self.assertEqual(fmt_entry["name"], "GLM-5.3")
        self.assertEqual(fmt_entry["description"], "适合复杂办公任务、代码开发和调试等任务")
        self.assertTrue(fmt_entry["is_default"])

        cfg_no_hidden = R.save_config(self.accounts_dir, {"include_upstream_hidden": False})
        ids_vis = {m["id"] for m in R.model_entries(cfg_no_hidden)}
        self.assertNotIn("sn-kimi-k3", ids_vis)
        cfg = R.save_config(self.accounts_dir, {"include_upstream_hidden": True})

        # build_chat_body: title 剥出，temperature != 1 被剥离，min_output_tokens 生效
        clean_body, title = R.build_chat_body({
            "model": "sn-kimi-k3",
            "title": "测试标题",
            "temperature": 0.7,
            "max_tokens": 500,
            "messages": [{"role": "user", "content": "hi"}],
        }, cfg)
        self.assertEqual(title, "测试标题")
        self.assertNotIn("title", clean_body)
        self.assertNotIn("temperature", clean_body)
        self.assertEqual(clean_body["max_tokens"], 2048)

        # Responses 扁平工具 & 裸服务端工具清洗为标准 Chat Completions tools.function
        tool_body, _ = R.build_chat_body({
            "model": "sn-kimi-k3",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [
                {
                    "type": "function",
                    "name": "read_file",
                    "description": "Read",
                    "parameters": {"type": "object", "properties": {}},
                },
                {"type": "web_search"},
            ],
            "tool_choice": {"type": "function", "name": "read_file"},
        }, cfg)
        self.assertEqual(len(tool_body["tools"]), 1)
        self.assertEqual(tool_body["tools"][0]["type"], "function")
        self.assertEqual(tool_body["tools"][0]["function"]["name"], "read_file")
        self.assertEqual(tool_body["tool_choice"], {"type": "function", "function": {"name": "read_file"}})

        # 首帧 SSE 内嵌报错 -> 自动切到第二个账号后成功
        R.import_credentials(cfg, {
            "uid": "10087",
            "access_token": make_jwt("10087"),
            "refresh_token": "rt-2",
        })
        self.state.sse_first_frame_error = {"error": {"message": "temporary glitch"}}
        stream1, _a1, _m1 = R.open_chat(cfg, clean_body, turn_title=title)
        try:
            raw1 = b"".join(stream1).decode("utf-8")
        finally:
            stream1.close()
        self.assertIn("我是小浣熊", raw1)
        lower_hdrs = {k.lower(): v for k, v in (self.state.last_chat_headers or {}).items()}
        self.assertTrue(bool(lower_hdrs.get("x-raccoon-title")), self.state.last_chat_headers)

        # max_tokens 超范围 [1, 4096] 自动夹紧重发
        self.state.max_tokens_range_once = True
        big_body = {
            "model": "raccoon-8c4485",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 8192,
            "stream": True,
        }
        stream2, _a2, _m2 = R.open_chat(cfg, big_body)
        try:
            raw2 = b"".join(stream2).decode("utf-8")
        finally:
            stream2.close()
        self.assertIn("我是小浣熊", raw2)
        self.assertLessEqual(self.state.last_body.get("max_tokens", 0), 4096)

    def test_08_images_gen_edit_and_size_clamp(self):
        clamped, changed = R.clamp_image_size("7680x4320")
        self.assertTrue(changed)
        w, h = [int(x) for x in clamped.split("x")]
        self.assertLessEqual(max(w, h), R.MAX_IMAGE_EDGE)
        self.assertLessEqual(w * h, R.MAX_IMAGE_PIXELS)

        cfg = R.save_config(self.accounts_dir, {"enabled": True, "credits_auto_claim": False})
        R.import_credentials(cfg, {
            "uid": "10086",
            "access_token": make_jwt("10086"),
            "refresh_token": "rt-1",
        })
        gen, _acct_gen = R.generate_image(cfg, {"prompt": "画一只小浣熊", "size": "1024x1024"})
        self.assertEqual(gen["data"][0]["b64_json"], SAMPLE_PNG_B64)

        data_url = "data:image/png;base64," + SAMPLE_PNG_B64
        edited, _acct_edit = R.edit_image(cfg, {"prompt": "加上墨镜", "image": [data_url]})
        self.assertEqual(edited["data"][0]["b64_json"], SAMPLE_PNG_B64)

    def test_09_credits_checkin_account_ops_and_scheduler(self):
        cfg = R.save_config(self.accounts_dir, {
            "enabled": True,
            "credits_auto_claim": True,
        })
        R.import_credentials(cfg, {
            "uid": "10086",
            "access_token": make_jwt("10086", exp_offset=60),
            "refresh_token": "rt-1",
        })

        detail = R.credit_detail(cfg, "10086")
        self.assertTrue(detail["ok"])
        self.assertEqual(detail["balance"]["remain"], 1234.5)
        self.assertGreater(len(detail["sources"]), 0)

        # 旧账单模式仍是主判定；新版状态与首登奖励都不能干扰它。
        self.state.income_items[0]["created_at"] = R._beijing_iso()
        chk = R.checkin(cfg, "10086")
        self.assertTrue(chk["ok"], chk)
        self.assertEqual(chk["status"], "already")
        self.assertFalse(any("/login/points/grant" in path for _, path in self.state.requests))

        R.set_note(cfg, "10086", "测试备注")
        R.set_tasks_enabled(cfg, "10086", False)
        R.disable(cfg, "10086", reason="testing")
        ov = R.overview(cfg)
        self.assertEqual(ov["accounts"][0]["note"], "测试备注")
        self.assertTrue(ov["accounts"][0]["disabled"])
        self.assertFalse(ov["accounts"][0]["tasks_enabled"])
        R.enable(cfg, "10086")
        R.clear_cooldown(cfg, "10086")
        R.set_proxy_slot(cfg, "10086", "slot-1")
        pool = R.pool_for(self.accounts_dir, trigger_auto=False)
        self.assertEqual(pool.get("10086").proxy_slot, "slot-1")
        R.drop_missing_bindings(self.accounts_dir, [])
        self.assertEqual(pool.get("10086").proxy_slot, "")

        # wb_scheduler 钩子（导入一个临期账号，验证保活巡检能识别并刷新它）
        R.import_credentials(cfg, {
            "uid": "10088",
            "access_token": make_jwt("10088", exp_offset=60),
            "refresh_token": "rt-expiring",
        })
        sched = wb_scheduler.Scheduler(types.SimpleNamespace(dir=self.accounts_dir))
        sched.log = lambda *a, **kw: None
        self.assertTrue(sched._raccoon_keepalive_pending(True))
        self.assertEqual(sched._run_raccoon_keepalive(True), 1)
        self.assertIsInstance(sched._raccoon_checkin_pending(True), bool)
        self.assertGreaterEqual(sched._run_raccoon_checkin(True), 0)

        rem = R.remove(cfg, "10086")
        self.assertTrue(rem["ok"])
        self.assertIsNone(pool.get("10086"))

        # 批量 set_all & uids 范围过滤
        R.import_credentials(cfg, {
            "uid": "10091",
            "access_token": make_jwt("10091", exp_offset=7200),
            "refresh_token": "rt-91",
        })
        R.import_credentials(cfg, {
            "uid": "10092",
            "access_token": make_jwt("10092", exp_offset=7200),
            "refresh_token": "rt-92",
        })
        res_dis = R.set_all(cfg, False, uids=["10091"])
        self.assertEqual(res_dis["updated"], 1)
        self.assertTrue(pool.get("10091").disabled)
        self.assertFalse(pool.get("10092").disabled)
        res_en = R.set_all(cfg, True, uids=["10091"])
        self.assertEqual(res_en["updated"], 1)
        self.assertFalse(pool.get("10091").disabled)

        ref_scoped = R.refresh_credits(cfg, uids=["10091"])
        self.assertEqual(ref_scoped["refreshed"], 1)
        chk_scoped = R.checkin(cfg, uids=["10091"])
        self.assertEqual(chk_scoped["total"], 1)
        ka_scoped = R.keepalive(cfg, uids=["10091"])
        self.assertIn("已检查 1 个账号", ka_scoped["message"])

    def test_09b_daily_claim_probe_never_claims_first_login_rewards(self):
        cfg = R.save_config(self.accounts_dir, {
            "enabled": True,
            "credits_auto_claim": True,
        })
        R.import_credentials(cfg, {
            "uid": "10086",
            "access_token": make_jwt("10086", exp_offset=7200),
        })
        self.state.income_items = []
        self.state.recent_items = []
        self.state.device_state = "bound"
        self.state.daily_claim = {
            "enabled": True, "status": "claimable", "points": 300,
        }
        pending = R.checkin(cfg, "10086")
        self.assertFalse(pending["ok"])
        self.assertEqual(pending["status"], "claimable")
        self.assertIn("人机验证", pending["message"])
        self.assertFalse(any("/login/points/grant" in path for _, path in self.state.requests))
        self.assertFalse(any("/daily-claim" in path for _, path in self.state.requests))

        self.state.daily_claim["status"] = "claimed"
        claimed = R.checkin(cfg, "10086")
        self.assertTrue(claimed["ok"])
        self.assertEqual(claimed["status"], "already")
        self.assertIn("客户端状态确认", claimed["message"])
        self.assertFalse(any("/login/points/grant" in path for _, path in self.state.requests))

        # 旧账单模式不变；非布尔 enabled 不得被当成新版状态。
        self.state.daily_claim = {"enabled": "true", "status": "claimable"}
        self.state.income_items = [{
            "biz_type": "daily_grant", "points": 300,
            "created_at": R._beijing_iso(),
        }]
        billed = R.checkin(cfg, "10086")
        self.assertTrue(billed["ok"])
        self.assertEqual(billed["status"], "already")
        self.assertNotIn("daily_claim", billed)
        self.assertFalse(any("/login/points/grant" in path for _, path in self.state.requests))

    def test_10_dynamic_distribution_and_429_backoff(self):
        from unittest import mock

        cfg = R.save_config(self.accounts_dir, {
            "enabled": True,
            "credits_auto_claim": False,
            "max_concurrent": 2,
            "soft_cooldown_seconds": 10.0,
            "soft_cooldown_max_seconds": 30.0,
        })
        for uid, credit in (("u-high", 1000.0), ("u-low", 200.0), ("u-zero", 0.0)):
            R.import_credentials(cfg, {
                "uid": uid,
                "access_token": make_jwt(uid, exp_offset=7200),
                "refresh_token": "rt-" + uid,
                "credit": credit,
            })
        pool = R.pool_for(self.accounts_dir, trigger_auto=False)
        a_high = pool.get("u-high")
        a_low = pool.get("u-low")
        a_zero = pool.get("u-zero")
        a_high.auth["credit"] = 1000.0
        a_low.auth["credit"] = 200.0
        a_zero.auth["credit"] = 0.0

        # 1) Sticky Affinity 必须保持原样：即使 u-low 积分远低于 u-high，绑定后优先走 u-low
        pool.bind_session("sess-sticky", "u-low")
        self.assertIs(pool.pick(model="Raccoon-Work", session_key="sess-sticky"), a_low)

        # 2) 动态权重分布：高积分优先，随着 1 分钟请求次数增多动态分流，0 积分垫底
        picked_first = pool.pick(model="Raccoon-Work")
        self.assertIs(picked_first, a_high)
        counts = {"u-high": 0, "u-low": 0, "u-zero": 0}
        for _ in range(10):
            acct = pool.pick(model="Raccoon-Work")
            self.assertTrue(pool.acquire(acct))
            counts[acct.uid] += 1
            pool.release(acct)
        self.assertGreater(counts["u-high"], counts["u-low"])
        self.assertGreater(counts["u-low"], 0)
        self.assertEqual(counts["u-zero"], 0)

        # 3) 首次 429 只冷却当前模型；连续二次 429 指数升级到整号冷却并封顶
        with mock.patch("wb_raccoon.random.uniform", return_value=1.0):
            d1 = pool.note_rate_limit(a_high, "HTTP 429", model="Raccoon-Work")
        self.assertAlmostEqual(d1, 10.0, places=3)
        self.assertTrue(a_high.healthy())
        self.assertFalse(a_high.model_usable("Raccoon-Work"))
        self.assertTrue(a_high.model_usable("GLM-5.3"))

        with mock.patch("wb_raccoon.random.uniform", return_value=1.0):
            d2 = pool.note_rate_limit(a_high, "HTTP 429", model="GLM-5.3")
            d3 = pool.note_rate_limit(a_high, "HTTP 429", model="GLM-5.3")
        self.assertAlmostEqual(d2, 20.0, places=3)
        self.assertAlmostEqual(d3, 30.0, places=3)
        self.assertFalse(a_high.healthy())

        # 4) 冷却到期后 anti-ping-pong：即使 u-high 的 last_used 更旧，干净账号 u-low 仍优先
        a_high.cool_until = 0.0
        a_high.clear_model_cooldown()
        a_high.last_used = 1.0
        a_low.last_used = time.time()
        self.assertIs(pool.pick(model="Raccoon-Work"), a_low)

        # 5) view() 暴露 1m RPM、近期 429 与模型冷却映射
        v_high = a_high.view()
        self.assertGreater(v_high["rpm_1m"], 0)
        self.assertGreater(v_high["recent_429"], 0)
        self.assertEqual(v_high["model_cooldowns"], {})

        # 6) open_chat 遇到 429 换号前短退避，并能顺延到下一个健康账号成功返回
        pool.clear_cooldown("u-high")
        pool.clear_cooldown("u-low")
        pool.clear_cooldown("u-zero")
        a_low.auth["credit"] = 1000.0
        a_high.auth["credit"] = 1000.0
        calls = []

        def fake_chat_once(acct, body, c, requested_model, turn_title=""):
            calls.append(acct.uid)
            if len(calls) == 1:
                raise R.RaccoonUpstreamError("HTTP 429 rate limit", status=429, code="RATE_LIMIT")
            return types.SimpleNamespace(close=lambda: None)

        sleeps = []
        with mock.patch.object(R, "_ensure_token"), \
                mock.patch.object(R, "_client_chat_once", side_effect=fake_chat_once), \
                mock.patch("wb_raccoon.time.sleep", side_effect=sleeps.append):
            _stream, used_acct, _m = R.open_chat(
                cfg, {"model": "Raccoon-Work", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0], calls[1])
        self.assertEqual(len(sleeps), 1)
        self.assertGreater(sleeps[0], 0.0)
        self.assertLessEqual(sleeps[0], 2.5)
        pool.release(used_acct)

    def test_11_parity_fields_dispatch_bulk_export_and_slots(self):
        import http.client
        import threading
        import wb_settings
        import wb_proxy as P

        cfg = R.save_config(self.accounts_dir, {
            "enabled": True,
            "credits_auto_claim": False,
            "max_concurrent": 2,
        })
        wb_settings.set_proxy_slots(self.accounts_dir, [
            {"id": "slot-a", "name": "HK", "url": "http://127.0.0.1:17890", "enabled": True},
            {"id": "slot-b", "name": "US", "url": "http://127.0.0.1:17891", "enabled": True},
        ])
        for uid, nick in (("rc-101", "Alpha"), ("rc-102", "Beta"), ("rc-103", "Gamma")):
            R.import_credentials(cfg, {
                "uid": uid,
                "nickname": nick,
                "access_token": make_jwt(uid, exp_offset=7200),
                "refresh_token": "rt-" + uid,
            })

        # Set group / weight / reserve_credits / disabled_models and verify pool reload persistence.
        R.set_group(cfg, "rc-101", "team-a")
        R.set_group(cfg, "rc-102", "team-a")
        R.set_group(cfg, "rc-103", "team-b")
        R.set_weight(cfg, "rc-102", 8)
        R.set_reserve_credits(cfg, "rc-101", 500)
        R.set_disabled_models(cfg, "rc-102", ["Raccoon-Work"])

        R.invalidate_pool(self.accounts_dir)
        pool = R.pool_for(self.accounts_dir, trigger_auto=False)
        a1 = pool.get("rc-101")
        a2 = pool.get("rc-102")
        a3 = pool.get("rc-103")
        a1.auth["credit"] = 300.0   # below reserve 500 -> reserve_hit!
        a2.auth["credit"] = 1000.0
        a3.auth["credit"] = 1000.0

        self.assertEqual(a1.group, "team-a")
        self.assertTrue(a1.reserve_hit())
        self.assertFalse(a1.healthy())
        self.assertEqual(a2.weight, 8)
        self.assertEqual(a2.disabled_models, ["raccoon-work"])
        self.assertFalse(a2.model_usable("Raccoon-Work"))
        self.assertTrue(a2.model_usable("GLM-5.3"))

        # Pick for Raccoon-Work skips reserve_hit rc-101 and disabled_model rc-102 -> picks rc-103!
        self.assertIs(pool.pick(model="Raccoon-Work"), a3)
        # Pick for GLM-5.3 prefers higher-weight rc-102 over rc-103!
        self.assertIs(pool.pick(model="GLM-5.3"), a2)

        # view() exposes parity fields
        v1 = a1.view()
        self.assertEqual(v1["group"], "team-a")
        self.assertTrue(v1["reserve_hit"])
        self.assertEqual(a2.view()["disabled_models"], ["raccoon-work"])

        # Group-scoped set_all
        grp_off = R.set_all(cfg, False, group="team-a")
        self.assertEqual(grp_off["updated"], 2)
        self.assertTrue(pool.get("rc-101").disabled)
        self.assertTrue(pool.get("rc-102").disabled)
        self.assertFalse(pool.get("rc-103").disabled)
        R.set_all(cfg, True, group="team-a")

        # Auto-assign slots distributes across slot-a / slot-b for enabled unbound accounts
        assigned = R.auto_assign_slots(cfg)
        self.assertEqual(assigned["assigned"], 3)
        slots_seen = {pool.get(u).proxy_slot for u in ("rc-101", "rc-102", "rc-103")}
        self.assertTrue(slots_seen.issubset({"slot-a", "slot-b"}))
        self.assertEqual(len(slots_seen), 2)
        for u in ("rc-101", "rc-102", "rc-103"):
            R.set_proxy_slot(cfg, u, "")

        # Export & round-trip import preserves metadata without proxy fields
        R.set_proxy_slot(cfg, "rc-102", "slot-a")
        exp = R.export_accounts(cfg, uids=["rc-102"])
        R.set_proxy_slot(cfg, "rc-102", "")
        self.assertEqual(exp["count"], 1)
        self.assertEqual(exp["accounts"][0]["group"], "team-a")
        self.assertEqual(exp["accounts"][0]["weight"], 8)
        self.assertEqual(exp["accounts"][0]["disabled_models"], ["raccoon-work"])
        self.assertNotIn("proxy_slot", exp["accounts"][0])
        self.assertNotIn("proxy", exp["accounts"][0])

        # HTTP parity routes
        from unittest import mock
        with mock.patch.object(P, "ACCOUNTS_DIR", self.accounts_dir), \
             mock.patch.object(P.Handler, "_panel_ok", return_value=True), \
             mock.patch.object(P.Handler, "_authorized", return_value=True):
            srv = P.ThreadingHTTPServer(("127.0.0.1", 0), P.Handler)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            self.addCleanup(th.join, 2)
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            port = srv.server_address[1]

            def call(method, path, body=None):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                hdrs = {"Content-Type": "application/json"} if body is not None else {}
                conn.request(method, path, body=(json.dumps(body) if body is not None else None), headers=hdrs)
                resp = conn.getresponse()
                data = json.loads(resp.read().decode("utf-8"))
                conn.close()
                return resp.status, data

            st, res = call("GET", "/raccoon/accounts/export?uid=rc-102")
            self.assertEqual(st, 200)
            self.assertEqual(res["count"], 1)

            st, res = call("POST", "/raccoon/accounts/weight", {"uid": "rc-103", "weight": 5})
            self.assertEqual(st, 200)
            self.assertEqual(res["weight"], 5)

            st, res = call("POST", "/raccoon/accounts/reserve-credits", {"uid": "rc-103", "reserve_credits": 120})
            self.assertEqual(st, 200)
            self.assertEqual(res["reserve_credits"], 120.0)

            st, res = call("POST", "/raccoon/accounts/test-all", {"uids": ["rc-102", "rc-103"]})
            self.assertEqual(st, 200)
            self.assertEqual(res["passed"], 2)

            st, res = call("POST", "/raccoon/accounts/delete-batch", {"uids": ["rc-101", "rc-103"]})
            self.assertEqual(st, 200)
            self.assertEqual(res["deleted"], 2)
            self.assertIsNone(pool.get("rc-101"))
            self.assertIsNotNone(pool.get("rc-102"))

            # Re-import exported rc-102 JSON cleanly restores fields and ignores proxy fields
            R.remove(cfg, "rc-102")
            exp_with_proxy = json.loads(json.dumps(exp))
            exp_with_proxy["accounts"][0]["proxy_slot"] = "slot-a"
            exp_with_proxy["accounts"][0]["proxySlot"] = "slot-a"
            exp_with_proxy["accounts"][0]["proxy"] = "http://127.0.0.1:8080"
            R.import_credentials(cfg, {"input": json.dumps(exp_with_proxy)})
            re_a2 = R.pool_for(self.accounts_dir, trigger_auto=False).get("rc-102")
            self.assertEqual(re_a2.group, "team-a")
            self.assertEqual(re_a2.weight, 8)
            self.assertEqual(re_a2.disabled_models, ["raccoon-work"])
            self.assertEqual(re_a2.proxy_slot, "")
            self.assertEqual(re_a2.proxy, "")

    def test_12_admin_auth_error_returns_502_not_401(self):
        import http.client
        from unittest import mock
        import wb_proxy as P

        cfg = R.save_config(self.accounts_dir, {
            "enabled": True,
            "credits_auto_claim": False,
        })
        self.assertTrue(cfg["enabled"])
        with mock.patch.object(P, "ACCOUNTS_DIR", self.accounts_dir), \
             mock.patch.object(P.Handler, "_panel_ok", return_value=True), \
             mock.patch.object(R, "checkin", side_effect=R.RaccoonAuthError("upstream token expired")):
            srv = P.ThreadingHTTPServer(("127.0.0.1", 0), P.Handler)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            self.addCleanup(th.join, 2)
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)

            conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
            conn.request(
                "POST",
                "/raccoon/accounts/checkin",
                body=json.dumps({"uid": "10086"}),
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
            conn.close()

            self.assertEqual(resp.status, 502)
            self.assertNotEqual(resp.status, 401)
            self.assertIn("upstream token expired", data["error"]["message"])

    def test_desktop_user_agent_no_hub_signature(self):
        self.assertNotIn("workbuddy2api", R.USER_AGENT.lower())
        self.assertIn("Mozilla/5.0", R.USER_AGENT)
        self.assertIn("Electron/", R.USER_AGENT)

    def test_chat_full_sdk_fingerprint_and_session_ids(self):
        """chat 必须带官方桌面端三组指纹：SDK、桌面身份、Session/Turn。"""
        cfg = R.save_config(self.accounts_dir, {"enabled": True})
        h = R._sdk_client_headers(cfg)
        self.assertEqual(h["User-Agent"], "AsyncOpenAI/Python 2.8.0")
        self.assertEqual(h["X-Stainless-Lang"], "python")
        self.assertEqual(h["X-Stainless-Package-Version"], "2.8.0")
        self.assertEqual(h["x-client-name"], "@raccoon/office-desktop")
        self.assertEqual(h["x-client-channel"], "official")
        self.assertNotIn("X-Client-Device-ID", h)

        body = {"messages": [{"role": "user", "content": "same-conversation"}]}
        s1 = R._conversation_session_id("u1", body)
        s2 = R._conversation_session_id("u1", body)
        self.assertEqual(s1, s2)
        self.assertTrue(s1.startswith("sess-0-"))
        s3 = R._conversation_session_id("u1", {"messages": [{"role": "user", "content": "another"}]})
        self.assertNotEqual(s1, s3)
        s4 = R._conversation_session_id("u2", body)
        self.assertNotEqual(s1, s4)

    def test_risk_control_cooldown_and_keepalive_skip(self):
        """200109 整号冷却 >=4h，200108 >=12h，普通 429 不受影响。"""
        cfg = R.save_config(self.accounts_dir, {"enabled": True, "credits_auto_claim": False})
        R.import_credentials(cfg, {"input": json.dumps({"uid": "rc-risk", "access_token": make_jwt("rc-risk", exp_offset=7200)})})
        pool = R.pool_for(cfg["accounts_dir"], trigger_auto=False)
        acct = pool.accounts[0]
        acct.cool_until = 0.0
        delay = pool.note_rate_limit(acct, "检测到异常调用或非官方客户端访问，账号已临时限制使用 [200109]")
        self.assertGreaterEqual(delay, 4 * 3600)
        self.assertGreaterEqual(acct.cool_until, time.time() + 4 * 3600 - 5)
        other = pool.accounts[0]
        other.cool_until = 0.0
        delay = pool.note_rate_limit(other, "存在异常调用 [200108]")
        self.assertGreaterEqual(delay, 12 * 3600)
        # keepalive 冷却期内不发起网络动作
        result = R.keepalive(cfg)
        self.assertEqual(result["refreshed"], 0)
        from unittest import mock
        with mock.patch.object(R.threading, "Thread") as thread:
            R._maybe_auto_checkin(pool)
        thread.assert_not_called()

    def test_risk_control_code_classifier(self):
        self.assertEqual(R._risk_control_code('{"code":200109,"message":"x"}'), "200109")
        self.assertEqual(R._risk_control_code('{"error":{"code":"200108"}}'), "200108")
        self.assertEqual(R._risk_control_code("检测到异常调用或非官方客户端访问"), "200109")
        self.assertEqual(R._risk_control_code("user_model_rate_limited"), "")
        self.assertEqual(R._risk_control_code("普通文本提到 code 200999"), "")

    def test_catalog_parses_raccoon_thinking_and_persists_metadata(self):
        import wb_provider_catalog
        parsed = R._parse_catalog({
            "models": [{
                "name": "sn-deepseek-v4-1-flash-1214",
                "display_name": "DeepSeek V4.1 Flash",
                "tags": [],
                "params": {
                    "context_window": 180000,
                    "max_tokens": 80000,
                    "raccoon_thinking": {
                        "managed": True,
                        "supported": True,
                        "can_disable": True,
                        "default_level": "off",
                        "display_levels": [
                            {"value": "level_1", "label": "Minimal"},
                            {"value": "level_3", "label": "Medium"},
                            {"value": "level_5", "label": "Max"},
                        ],
                    },
                },
            }],
        })
        self.assertEqual(len(parsed), 1)
        self.assertTrue(parsed[0]["reasoning"])
        self.assertEqual(parsed[0]["reasoning_efforts"], ["low", "medium", "max"])
        self.assertTrue(parsed[0]["reasoning_can_disable"])
        entry = R._format_model_entry(parsed[0], 1700000000)
        self.assertTrue(entry["supports_reasoning"])
        self.assertEqual(entry["reasoning_efforts"], ["low", "medium", "max"])
        self.assertTrue(entry["reasoning_can_disable"])

        with tempfile.TemporaryDirectory() as folder:
            ok = wb_provider_catalog.save_models(
                folder, "rc1", ["sn-deepseek-v4-1-flash-1214"],
                metadata={
                    "sn-deepseek-v4-1-flash-1214": {
                        "supportsReasoning": True,
                        "reasoning": {"supportedEfforts": ["low", "medium", "max"], "canDisableThinking": True},
                    }
                },
            )
            self.assertTrue(ok)
            with open(os.path.join(folder, wb_provider_catalog.CATALOG_FILE), encoding="utf-8") as fh:
                doc = json.load(fh)
            self.assertEqual(doc["accounts"]["rc1"]["models"], ["sn-deepseek-v4-1-flash-1214"])
            self.assertEqual(doc["metadata"]["sn-deepseek-v4-1-flash-1214"]["reasoning"]["supportedEfforts"], ["low", "medium", "max"])

    def test_build_chat_body_maps_reasoning_effort_to_raccoon_thinking_level(self):
        cfg = R.save_config(self.accounts_dir, {"enabled": True})
        for effort, want in (("minimal", "level_1"), ("low", "level_1"), ("medium", "level_3"), ("high", "level_5"), ("max", "level_5"), ("none", "off")):
            body, _ = R.build_chat_body({
                "model": "sn-deepseek-v4-1-flash-1214",
                "messages": [{"role": "user", "content": "hi"}],
                "reasoning_effort": effort,
            }, config=cfg)
            self.assertEqual(body.get("raccoon_thinking_level"), want)
            self.assertNotIn("reasoning_effort", body)

        explicit, _ = R.build_chat_body({
            "model": "sn-deepseek-v4-1-flash-1214",
            "messages": [{"role": "user", "content": "hi"}],
            "reasoning_effort": "max",
            "raccoon_thinking_level": "level_2",
        }, config=cfg)
        self.assertEqual(explicit.get("raccoon_thinking_level"), "level_2")
        self.assertNotIn("reasoning_effort", explicit)

    def test_raccoon_no_disable_and_level_4_mapping(self):
        import wb_provider_catalog
        cfg = R.save_config(self.accounts_dir, {"enabled": True})
        # Known can_disable=false model must fall back to lowest non-off level (level_1).
        for effort in ("off", "none"):
            body, _ = R.build_chat_body({
                "model": "sn-minimax-m4",
                "messages": [{"role": "user", "content": "hi"}],
                "reasoning_effort": effort,
            }, config=cfg)
            self.assertEqual(body.get("raccoon_thinking_level"), "level_1")
        glm_disabled, _ = R.build_chat_body({
            "model": "sn-glm-5-4",
            "messages": [{"role": "user", "content": "hi"}],
            "thinking": {"type": "disabled"},
        }, config=cfg)
        self.assertEqual(glm_disabled.get("raccoon_thinking_level"), "level_1")

        # Catalog metadata with rawLevels containing level_4 and level_5 maps high->level_4, max->level_5.
        wb_provider_catalog.save_models(
            os.path.join(self.accounts_dir, "raccoon"),
            "rc-meta",
            ["sn-minimax-m4"],
            metadata={
                "sn-minimax-m4": {
                    "supportsReasoning": True,
                    "reasoning": {
                        "canDisableThinking": False,
                        "supportedEfforts": ["low", "medium", "high", "max"],
                        "rawLevels": ["level_1", "level_3", "level_4", "level_5"],
                    },
                }
            },
        )
        b_high, _ = R.build_chat_body({
            "model": "sn-minimax-m4",
            "messages": [{"role": "user", "content": "hi"}],
            "reasoning_effort": "high",
        }, config=cfg)
        self.assertEqual(b_high.get("raccoon_thinking_level"), "level_4")
        b_max, _ = R.build_chat_body({
            "model": "sn-minimax-m4",
            "messages": [{"role": "user", "content": "hi"}],
            "reasoning_effort": "max",
        }, config=cfg)
        self.assertEqual(b_max.get("raccoon_thinking_level"), "level_5")
        b_exp_off, _ = R.build_chat_body({
            "model": "sn-minimax-m4",
            "messages": [{"role": "user", "content": "hi"}],
            "raccoon_thinking_level": "off",
        }, config=cfg)
        self.assertEqual(b_exp_off.get("raccoon_thinking_level"), "level_1")

    def test_raccoon_sampling_constraints_and_signals(self):
        # Kimi-K3 sampling constraints only rewrite explicitly provided values.
        body, _ = R.build_chat_body({
            "model": "sn-kimi-k3-1-pro",
            "messages": [{"role": "user", "content": "hi"}],
            "top_p": 0.7,
            "presence_penalty": 0.4,
            "frequency_penalty": -0.3,
        })
        self.assertEqual(body.get("top_p"), 0.95)
        self.assertEqual(body.get("presence_penalty"), 0)
        self.assertEqual(body.get("frequency_penalty"), 0)
        # Omitted parameters must not be injected.
        minimal, _ = R.build_chat_body({
            "model": "sn-kimi-k3-1-pro",
            "messages": [{"role": "user", "content": "hi"}],
        })
        self.assertNotIn("top_p", minimal)
        self.assertNotIn("presence_penalty", minimal)
        self.assertNotIn("frequency_penalty", minimal)
        # Other models are untouched.
        other, _ = R.build_chat_body({
            "model": "sn-glm-5-4",
            "messages": [{"role": "user", "content": "hi"}],
            "top_p": 0.7,
        })
        self.assertEqual(other.get("top_p"), 0.7)

        # New signal classification and daily grant handling.
        self.assertTrue(R._quota_signal("code=1000007 insufficient balance"))
        self.assertTrue(R._session_dead_signal("error code 200009"))
        self.assertTrue(R._content_filter_signal("common_sensitive_words"))
        self.assertTrue(R._content_filter_signal("code 1026 sensitive"))
        self.assertEqual(R._classify_error(400, '{"code":"100041","message":"common_sensitive_words"}'), "content_blocked")
        self.assertEqual(R._classify_stream_text('{"error":"sensitive_words_error"}'), "content_blocked")
        today_ok, ever_ok = R._check_daily_grant([
            {"biz_type": "daily_grant", "points": 0, "created_at": "2026-12-19T01:00:00"},
        ])
        self.assertFalse(today_ok)
        self.assertFalse(ever_ok)
        today_ok, ever_ok = R._check_daily_grant([
            {"biz_type": "daily_grant", "points": 10, "created_at": R._beijing_today() + "T01:00:00", "grant_at": "2020-01-01"},
        ])
        self.assertTrue(today_ok)
        self.assertTrue(ever_ok)


if __name__ == "__main__":
    unittest.main(verbosity=2)
