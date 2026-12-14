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
import threading
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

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

    def test_disabled_passes_through_with_allowlist(self):
        calls = []

        def fake_open(payload, session_key=None, target_realm=None,
                      allow_realm_fallback=True, **kw):
            calls.append((target_realm, allow_realm_fallback, kw.get("allowed_accounts")))
            return "WB", _acct("cn"), "high"

        orig = wb_proxy.open_upstream_with_fallback
        wb_proxy.open_upstream_with_fallback = fake_open
        try:
            stream, account, effort, served = rf.open_cross_upstream(
                {"model": "deepseek-v4.1-flash"}, target_realm="cn",
                allowed_accounts={"acct-only"})
        finally:
            wb_proxy.open_upstream_with_fallback = orig
        self.assertEqual((stream, effort, served), ("WB", "high", "cn"))
        self.assertEqual(calls, [("cn", True, {"acct-only"})])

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
        rf.model_for = lambda model, target, allowed=None, **kwargs: "deepseek-v4.1-flash-1017"
        try:
            stream, account, effort, served = rf.open_cross_upstream(
                {"model": "deepseek-v4.1-flash"}, target_realm="cn")
        finally:
            rf._open_codearts, wb_proxy.open_upstream_with_fallback = orig_ca, orig_open
            rf.model_for = orig_for
        self.assertEqual((stream, served), ("CA", "codearts"))
        self.assertEqual(seen["model"], "deepseek-v4.1-flash-1017")

    def test_legacy_intl_fallback_preserved_when_chain_lacks_target(self):
        wb_settings.set_realm_fallback_chain(os.environ["ACCOUNTS_DIR"], "codearts>cn")
        rf.reset_cache()
        seen = {}

        def fake_open(payload, session_key=None, target_realm=None,
                      allow_realm_fallback=True, **kw):
            seen["allow"] = allow_realm_fallback
            return "WB", _acct("intl"), "high"

        orig = wb_proxy.open_upstream_with_fallback
        wb_proxy.open_upstream_with_fallback = fake_open
        try:
            rf.open_cross_upstream({"model": "deepseek-v4.1-flash"}, target_realm="intl")
        finally:
            wb_proxy.open_upstream_with_fallback = orig
        self.assertTrue(seen["allow"])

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
        rf.model_for = lambda model, target, allowed=None, **kwargs: "deepseek-v4.1-flash"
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
        rf.serves = lambda realm, model, allowed=None, **kwargs: model == "deepseek-v4.1-flash-1017"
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
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        data["realm_fallback_key_realm"] = "preference"
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        self.assertTrue(rf.allow_fallback(True))
        key_handler = types.SimpleNamespace(
            headers={}, path="/v1/chat/completions",
            _key_realm=lambda: "cn", _request_realm=lambda: "cn")
        header_handler = types.SimpleNamespace(
            headers={"X-Realm": "codearts"}, path="/v1/chat/completions",
            _key_realm=lambda: "cn", _request_realm=lambda: "codearts")
        query_handler = types.SimpleNamespace(
            headers={}, path="/v1/chat/completions?realm=codearts",
            _key_realm=lambda: "cn", _request_realm=lambda: "codearts")
        self.assertTrue(rf.allow_fallback_for(key_handler))
        self.assertFalse(rf.allow_fallback_for(header_handler))
        self.assertFalse(rf.allow_fallback_for(query_handler))

    def test_explicit_chain_never_mixes_legacy_or_repeats_target(self):
        wb_settings.set_realm_fallback_chain(os.environ["ACCOUNTS_DIR"], "intl>cn")
        seen = []

        def fake_open(payload, session_key=None, target_realm=None, **kw):
            seen.append(target_realm)
            if target_realm == "intl":
                raise wb_proxy.RateLimited(None, "usage exceeds frequency limit", wait=5)
            return "WB", _acct(target_realm), "high"

        orig_open, orig_serves = wb_proxy.open_upstream, rf.serves
        wb_proxy.open_upstream = fake_open
        rf.serves = lambda realm, model, allowed=None, **kwargs: True
        try:
            stream, account, effort, served = rf.open_cross_upstream(
                {"model": "deepseek-v4.1-flash"}, target_realm="intl")
            self.assertEqual(seen, ["intl", "cn"])
            self.assertEqual(served, "cn")

            wb_settings.set_realm_fallback_chain(os.environ["ACCOUNTS_DIR"], "intl>codearts")
            seen[:] = []
            original_ca = rf._open_codearts
            rf._open_codearts = lambda *a, **kw: ("CA", _acct("codearts"), "max")
            try:
                stream, account, effort, served = rf.open_cross_upstream(
                    {"model": "deepseek-v4.1-flash"}, target_realm="intl")
            finally:
                rf._open_codearts = original_ca
            self.assertEqual(seen, ["intl"])
            self.assertEqual(served, "codearts")
        finally:
            wb_proxy.open_upstream = orig_open
            rf.serves = orig_serves

    def test_target_model_policy_and_prebuilt_body(self):
        wb_settings.set_unified_models(os.environ["ACCOUNTS_DIR"], {
            "shared": {"codearts": "ca-model"}})
        wb_settings.set_unified_models_enabled(os.environ["ACCOUNTS_DIR"], True)
        orig_serves, orig_banned = rf.serves, wb_proxy.is_model_banned
        rf.serves = lambda realm, model, allowed=None, **kwargs: True
        wb_proxy.is_model_banned = lambda model: model == "blocked"
        try:
            self.assertEqual(rf.model_for("blocked", "cn"), "")
            self.assertEqual(rf.model_for("shared", "codearts", allowed_models=["shared"]),
                             "ca-model")
            self.assertEqual(rf.model_for("shared", "codearts", allowed_models=["other"]), "")
        finally:
            rf.serves, wb_proxy.is_model_banned = orig_serves, orig_banned

        wb_settings.set_realm_fallback_chain(os.environ["ACCOUNTS_DIR"], "cn>intl")
        calls = []

        def fake_open(payload, session_key=None, target_realm=None, **kw):
            calls.append((target_realm, "prebuilt_body" in kw))
            if len(calls) == 1:
                raise wb_proxy.RateLimited(None, "usage exceeds frequency limit", wait=5)
            return "WB", _acct("intl"), "high"

        orig = wb_proxy.open_upstream_with_fallback
        orig_model_for = rf.model_for
        wb_proxy.open_upstream_with_fallback = fake_open
        rf.model_for = lambda model, target, allowed=None, **kwargs: model
        try:
            rf.open_cross_upstream({"model": "deepseek-v4.1-flash"}, target_realm="cn",
                                   prebuilt_body={"model": "deepseek-v4.1-flash"})
        finally:
            wb_proxy.open_upstream_with_fallback = orig
            rf.model_for = orig_model_for
        self.assertEqual(calls, [("cn", True), ("intl", False)])

    def test_explicit_mapping_survives_cold_codearts_catalog(self):
        account = types.SimpleNamespace(
            uid="ca-account", models=[], healthy=lambda: True,
            has_model=lambda model: True, model_usable=lambda model: True)
        pool = types.SimpleNamespace(accounts=[account], _lock=threading.Lock())
        codearts = types.SimpleNamespace(
            load_config=lambda directory: {"accounts_dir": "codearts"},
            configured_config=lambda config: True,
            pool_for=lambda directory, trigger_auto=False: pool)
        proxy = types.SimpleNamespace(wb_codearts=codearts, ACCOUNTS_DIR="accounts")
        original_proxy = rf._proxy
        rf._proxy = lambda: proxy
        try:
            self.assertFalse(rf.serves("codearts", "kimi-k3"))
            self.assertTrue(rf.serves("codearts", "kimi-k3", allow_unknown=True))
        finally:
            rf._proxy = original_proxy

        wb_settings.set_unified_models(os.environ["ACCOUNTS_DIR"], {
            "kimi-k3.1-pro": {"cn": "kimi-k3.1-pro", "codearts": "kimi-k3"}})
        wb_settings.set_unified_models_enabled(os.environ["ACCOUNTS_DIR"], True)
        seen = []
        original_serves = rf.serves
        rf.serves = lambda realm, model, allowed=None, **kwargs: (
            seen.append((model, kwargs.get("allow_unknown"))) or True)
        try:
            self.assertEqual(rf.model_for("kimi-k3.1-pro", "codearts",
                                          allowed_models=["kimi-k3.1-pro"]), "kimi-k3")
            # 先按「目录证明」（allow_unknown=False）试，通过了就不再退到宽松模式。
            self.assertIn(("kimi-k3", False), seen)
        finally:
            rf.serves = original_serves

    def test_settings_validation(self):
        self.assertEqual(wb_settings.realm_fallback_chain(os.environ["ACCOUNTS_DIR"]), "")
        self.assertEqual(
            wb_settings.set_realm_fallback_chain(os.environ["ACCOUNTS_DIR"], " cn>codearts "),
            "cn>codearts")
        with self.assertRaises(ValueError):
            wb_settings.set_realm_fallback_chain(os.environ["ACCOUNTS_DIR"], "cn>nowhere")
        with self.assertRaises(ValueError):
            wb_settings.set_realm_fallback_chain(
                os.environ["ACCOUNTS_DIR"], "cn>codearts,cn>nowhere")
        self.assertEqual(wb_settings.realm_fallback_chain(os.environ["ACCOUNTS_DIR"]),
                         "cn>codearts")
        self.assertEqual(wb_settings.set_realm_fallback_chain(
            os.environ["ACCOUNTS_DIR"], "cn>codearts，codearts>cn"),
                         "cn>codearts，codearts>cn")
        with self.assertRaises(ValueError):
            wb_settings.set_realm_fallback_chain(os.environ["ACCOUNTS_DIR"], 123)

    def test_panel_settings_roundtrip(self):
        directory = os.environ["ACCOUNTS_DIR"]
        self.assertEqual(wb_settings.set_realm_fallback_chain(
            directory, "intl>codearts,cn>codearts"), "intl>codearts,cn>codearts")
        self.assertEqual(wb_settings.set_realm_fallback_key_realm(directory, "preference"),
                         "preference")
        self.assertTrue(wb_settings.realm_fallback_key_is_preference(directory))
        self.assertEqual(wb_settings.set_stats_model_aliases(directory, {
            "deepseek-v4.1-flash-1017": "deepseek-v4.1-flash"}),
                         {"deepseek-v4.1-flash-1017": "deepseek-v4.1-flash"})
        self.assertTrue(wb_settings.set_codearts_pricing_estimate_enabled(directory, True))
        self.assertTrue(wb_settings.codearts_pricing_estimate_enabled(directory))
        with self.assertRaises(ValueError):
            wb_settings.set_realm_fallback_key_realm(directory, "sometimes")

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
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "backend", "wb_proxy.py"), encoding="utf-8") as fh:
            self.assertNotIn("allow_fallback(not ", fh.read())
        for module in ("wb_classic_chat.py", "wb_classic_messages_http.py",
                       "wb_classic_responses_http.py", "wb_classic_web.py"):
            with self.subTest(module=module):
                with open(os.path.join(root, "backend", module), encoding="utf-8") as fh:
                    src = fh.read()
                self.assertNotIn("allow_fallback(not ", src)
                self.assertIn("allow_fallback(explicit_realm)", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
