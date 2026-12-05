"""出口间限流回退（realm_fallback_chain）回归测试。

覆盖：
  1. 链解析（大小写、空白、自环、非法出口、中文逗号）；
  2. 默认空链 = 关闭：open_cross_upstream 原样调用原路径并返回四元组；
  3. cn>codearts：国内版限流后按统一模型表改写 id 并改走码力；
  4. codearts>cn：码力 Busy 后退回国内版；
  5. 设置读写与非法值拒绝。
"""
import os
import sys
import tempfile
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_TMP = tempfile.mkdtemp(prefix="wb-realm-fb-")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "accounts")
os.environ["WB_PROXY_USAGE_DIR"] = _TMP
os.makedirs(os.environ["ACCOUNTS_DIR"], exist_ok=True)

import wb_codearts
import wb_proxy
import wb_realm_fallback as rf
import wb_settings


def _acct(realm):
    return types.SimpleNamespace(realm=realm, uid="acct-" + realm)


class RealmFallbackTests(unittest.TestCase):
    def setUp(self):
        wb_settings.set_realm_fallback_chain(os.environ["ACCOUNTS_DIR"], "")
        wb_settings.set_unified_models(os.environ["ACCOUNTS_DIR"], {})
        wb_settings.set_unified_models_enabled(os.environ["ACCOUNTS_DIR"], False)
        rf.reset_cache()
        wb_proxy.CURRENT_REALM = "cn"

    def test_parse_chain_edges(self):
        self.assertEqual(rf.parse_chain("cn>codearts，codearts>cn"),
                         {"cn": ["codearts"], "codearts": ["cn"]})
        self.assertEqual(rf.parse_chain(" CN > CODEARTS "), {"cn": ["codearts"]})
        self.assertEqual(rf.parse_chain("cn>cn,cn>nowhere,>"), {})
        self.assertEqual(rf.parse_chain(""), {})
        self.assertEqual(rf.parse_chain(None), {})

    def test_disabled_passes_through(self):
        calls = []

        def fake_open(payload, session_key=None, target_realm=None,
                      allow_realm_fallback=True, **kw):
            calls.append((target_realm, allow_realm_fallback))
            return "WB", _acct("cn"), "high"

        orig = wb_proxy.open_upstream_with_fallback
        wb_proxy.open_upstream_with_fallback = fake_open
        try:
            stream, account, effort, served = rf.open_cross_upstream(
                {"model": "deepseek-v4.1-flash"}, target_realm="cn")
        finally:
            wb_proxy.open_upstream_with_fallback = orig
        self.assertEqual((stream, effort, served), ("WB", "high", "cn"))
        self.assertEqual(calls, [("cn", True)])

    def test_cn_to_codearts_translates_and_switches(self):
        wb_settings.set_realm_fallback_chain(os.environ["ACCOUNTS_DIR"], "cn>codearts")
        rf.reset_cache()
        seen = {}

        def fake_ca(payload, session_key=None, allowed=None):
            seen["model"] = payload.get("model")
            return "CA", _acct("codearts"), "max"

        def fake_open(*a, **kw):
            raise wb_proxy.RateLimited(None, "usage exceeds frequency limit", wait=5)

        orig_ca, orig_open = rf._open_codearts, wb_proxy.open_upstream_with_fallback
        orig_for = rf.model_for
        rf._open_codearts = fake_ca
        wb_proxy.open_upstream_with_fallback = fake_open
        rf.model_for = lambda model, target, allowed=None: "deepseek-v4.1-flash-1017"
        try:
            stream, account, effort, served = rf.open_cross_upstream(
                {"model": "deepseek-v4.1-flash"}, target_realm="cn")
        finally:
            rf._open_codearts, wb_proxy.open_upstream_with_fallback = orig_ca, orig_open
            rf.model_for = orig_for
        self.assertEqual((stream, served), ("CA", "codearts"))
        self.assertEqual(seen["model"], "deepseek-v4.1-flash-1017")

    def test_codearts_to_cn(self):
        wb_settings.set_realm_fallback_chain(os.environ["ACCOUNTS_DIR"], "codearts>cn")
        rf.reset_cache()

        def fake_ca(*a, **kw):
            raise wb_codearts.CodeArtsBusy("all accounts busy")

        def fake_open(payload, session_key=None, target_realm=None, **kw):
            return "WB", _acct("cn"), "high"

        orig_ca, orig_open = rf._open_codearts, wb_proxy.open_upstream_with_fallback
        orig_for = rf.model_for
        rf._open_codearts = fake_ca
        wb_proxy.open_upstream_with_fallback = fake_open
        rf.model_for = lambda model, target, allowed=None: "deepseek-v4.1-flash"
        try:
            stream, account, effort, served = rf.open_cross_upstream(
                {"model": "deepseek-v4.1-flash-1017"}, target_realm="codearts")
        finally:
            rf._open_codearts, wb_proxy.open_upstream_with_fallback = orig_ca, orig_open
            rf.model_for = orig_for
        self.assertEqual((stream, served), ("WB", "cn"))

    def test_model_for_uses_unified_mapping(self):
        wb_settings.set_unified_models(os.environ["ACCOUNTS_DIR"], {
            "deepseek-v4.1-flash": {"codearts": "deepseek-v4.1-flash-1017"}})
        wb_settings.set_unified_models_enabled(os.environ["ACCOUNTS_DIR"], True)
        orig = rf.serves
        rf.serves = lambda realm, model, allowed=None: model == "deepseek-v4.1-flash-1017"
        try:
            self.assertEqual(rf.model_for("deepseek-v4.1-flash", "codearts"),
                             "deepseek-v4.1-flash-1017")
            self.assertEqual(rf.model_for("unknown-model", "codearts"), "")
        finally:
            rf.serves = orig


    def test_allow_fallback_preference(self):
        # 默认 pin：显式指定（Key 绑出口）时不允许回退
        self.assertFalse(rf.allow_fallback(True))
        self.assertTrue(rf.allow_fallback(False))
        # 链路开启 + Key 绑定设为 preference 时，显式指定不再阻止回退
        wb_settings.set_realm_fallback_chain(os.environ["ACCOUNTS_DIR"], "cn>codearts")
        rf.reset_cache()
        import json, io
        path = os.path.join(os.environ["ACCOUNTS_DIR"], "settings.json")
        data = json.load(open(path, encoding="utf-8"))
        data["realm_fallback_key_realm"] = "preference"
        json.dump(data, open(path, "w", encoding="utf-8"), ensure_ascii=False)
        self.assertTrue(rf.allow_fallback(True))

    def test_settings_validation(self):
        self.assertEqual(wb_settings.realm_fallback_chain(os.environ["ACCOUNTS_DIR"]), "")
        self.assertEqual(
            wb_settings.set_realm_fallback_chain(os.environ["ACCOUNTS_DIR"], " cn>codearts "),
            "cn>codearts")
        with self.assertRaises(ValueError):
            wb_settings.set_realm_fallback_chain(os.environ["ACCOUNTS_DIR"], "cn>nowhere")
        with self.assertRaises(ValueError):
            wb_settings.set_realm_fallback_chain(os.environ["ACCOUNTS_DIR"], 123)

    def test_falls_back_to_proxy_accounts_dir_and_proxy_wires_explicit_flag(self):
        wb_settings.set_realm_fallback_chain(os.environ["ACCOUNTS_DIR"], "cn>codearts")
        rf.reset_cache()
        old_env = os.environ.pop("ACCOUNTS_DIR", None)
        old_attr = wb_proxy.ACCOUNTS_DIR
        wb_proxy.ACCOUNTS_DIR = old_env
        try:
            self.assertTrue(rf.enabled())
            self.assertEqual(rf.targets("cn"), ["codearts"])
        finally:
            wb_proxy.ACCOUNTS_DIR = old_attr
            if old_env is not None:
                os.environ["ACCOUNTS_DIR"] = old_env
            rf.reset_cache()
        proxy_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "wb_proxy.py",
        )
        with open(proxy_path, encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("allow_fallback(not ", src)
        self.assertIn("allow_fallback(explicit_realm)", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
