"""别的出口的模型 id 不该被打成 400/502。

真实故障：客户端在 CodeArts 视图里拿到 ``deepseek-v4.1-flash-1017``，之后那把
Key 跟随面板出口落到国内版，仍然发这个名字；国内版上游不认识带批号的 id，回
400，网关照原样把它报成 502，客户端以为链路故障一直重试。

这里钉两件事：
  1. 统一模型表能反查：另一出口的真实 id → 本出口那一列；
  2. 上游 400 保持 400，不被包成 502。
"""
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

_TMP = tempfile.mkdtemp(prefix="wb-exit-model-")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "accounts")
os.environ["WB_PROXY_USAGE_DIR"] = _TMP
os.makedirs(os.environ["ACCOUNTS_DIR"], exist_ok=True)

import wb_settings

TABLE = {
    "deepseek-v4.1-flash": {
        "intl": "deepseek-v4.1-flash",
        "cn": "deepseek-v4.1-flash",
        "codearts": "deepseek-v4.1-flash-1017",
    },
    "kimi-k3-1": {"cn": "kimi-k3-1", "codearts": "kimi-k3"},
}


class ExitModelTranslationTests(unittest.TestCase):
    def setUp(self):
        wb_settings.set_unified_models(os.environ["ACCOUNTS_DIR"], TABLE)
        wb_settings.set_unified_models_enabled(os.environ["ACCOUNTS_DIR"], True)

    def test_codearts_id_translates_to_the_domestic_id(self):
        resolved, translated = wb_settings.resolve_exit_model(
            "deepseek-v4.1-flash-1017", "cn", os.environ["ACCOUNTS_DIR"])
        self.assertTrue(translated)
        self.assertEqual(resolved, "deepseek-v4.1-flash")

    def test_unified_name_still_resolves(self):
        resolved, translated = wb_settings.resolve_exit_model(
            "deepseek-v4.1-flash", "codearts", os.environ["ACCOUNTS_DIR"])
        self.assertTrue(translated)
        self.assertEqual(resolved, "deepseek-v4.1-flash-1017")

    def test_unknown_name_passes_through_untouched(self):
        resolved, translated = wb_settings.resolve_exit_model(
            "some-model-nobody-mapped", "cn", os.environ["ACCOUNTS_DIR"])
        self.assertFalse(translated)
        self.assertEqual(resolved, "some-model-nobody-mapped")

    def test_same_id_is_not_rewritten(self):
        resolved, translated = wb_settings.resolve_exit_model(
            "deepseek-v4.1-flash-1017", "codearts", os.environ["ACCOUNTS_DIR"])
        self.assertFalse(translated)
        self.assertEqual(resolved, "deepseek-v4.1-flash-1017")

    def test_switch_off_keeps_every_id_verbatim(self):
        wb_settings.set_unified_models_enabled(os.environ["ACCOUNTS_DIR"], False)
        resolved, translated = wb_settings.resolve_exit_model(
            "deepseek-v4.1-flash-1017", "cn", os.environ["ACCOUNTS_DIR"])
        self.assertFalse(translated)
        self.assertEqual(resolved, "deepseek-v4.1-flash-1017")


class UpstreamStatusMappingTests(unittest.TestCase):
    """上游 400 是「请求不对」，不该被改写成 502 让客户端盲重试。"""

    def setUp(self):
        import wb_proxy
        self.proxy = wb_proxy

    def _handler(self, captured):
        class Handler(object):
            def _error(self, code, message, err_type=None):
                captured.update(code=code, message=message, type=err_type)
                return ("error", code)
        return Handler()

    def test_upstream_400_stays_400(self):
        import urllib.error
        import io
        captured = {}
        exc = urllib.error.HTTPError(
            "https://example.test", 400, "Bad Request", {},
            io.BytesIO(json.dumps({"error": {"message": "model not found"}}).encode()))
        self.proxy.upstream_failure_response(
            self._handler(captured), "m", exc, 0.0, key_id="k1")
        self.assertEqual(captured["code"], 400)
        self.assertEqual(captured["type"], "invalid_request_error")
        self.assertIn("model not found", captured["message"])

    def test_pool_empty_stays_503_and_other_errors_stay_502(self):
        captured = {}
        self.proxy.upstream_failure_response(
            self._handler(captured), "m", RuntimeError("no usable account for realm 'cn'"),
            0.0, key_id="k1")
        self.assertEqual(captured["code"], 503)
        captured = {}
        self.proxy.upstream_failure_response(
            self._handler(captured), "m", RuntimeError("connection reset"), 0.0, key_id="k1")
        self.assertEqual(captured["code"], 502)


class ExitTranslationAmbiguityTests(unittest.TestCase):
    """同一个 id 撞上多条映射时不能按 settings.json 的键顺序静默换模型。"""

    def setUp(self):
        self.dir = os.environ["ACCOUNTS_DIR"]

    def test_conflicting_rows_are_not_guessed(self):
        # 同一个 id 同时是 A 行的 CodeArts 值与 B 行的国际版值，两行都给了
        # cn 列：命中两个不同的目标，必须拒绝翻译而不是按键顺序挑一个。
        wb_settings.set_unified_models(self.dir, {
            "row-a": {"cn": "alpha", "codearts": "shared-id"},
            "row-b": {"cn": "beta", "intl": "shared-id"},
        })
        wb_settings.set_unified_models_enabled(self.dir, True)
        resolved, translated = wb_settings.resolve_exit_model("shared-id", "cn", self.dir)
        self.assertFalse(translated)
        self.assertEqual(resolved, "shared-id")

    def test_own_exit_id_wins_over_a_peer_column(self):
        """本出口自己就有这个 id 时不能被别的行改写成另一个模型。"""
        wb_settings.set_unified_models(self.dir, {
            "row-a": {"cn": "alpha", "codearts": "shared-id"},
            "row-b": {"cn": "shared-id", "intl": "zzz"},
        })
        wb_settings.set_unified_models_enabled(self.dir, True)
        self.assertEqual(wb_settings.resolve_exit_model("shared-id", "cn", self.dir),
                         ("shared-id", False))

    def test_ambiguous_reverse_is_resolved_by_the_target_catalog(self):
        """两条行都映射到 CA 的 kimi-k3 时，回退到 cn 要能用目录挑对名字。"""
        wb_settings.set_unified_models(self.dir, {
            "kimi-k3-1": {"cn": "kimi-k3-1", "codearts": "kimi-k3"},
            "kimi-k3.1-pro": {"cn": "kimi-k3.1-pro", "codearts": "kimi-k3"},
        })
        wb_settings.set_unified_models_enabled(self.dir, True)
        candidates = wb_settings.reverse_exit_candidates("kimi-k3", "cn", self.dir)
        self.assertEqual(sorted(candidates), ["kimi-k3-1", "kimi-k3.1-pro"])
        # 入口改写仍然拒绝猜测（那里没有目录上下文）。
        self.assertEqual(wb_settings.resolve_exit_model("kimi-k3", "cn", self.dir),
                         ("kimi-k3", False))

    def test_case_only_difference_is_normalized(self):
        wb_settings.set_unified_models(self.dir, {
            "glm-flash": {"cn": "GLM-5.2", "intl": "glm-5.2"},
        })
        wb_settings.set_unified_models_enabled(self.dir, True)
        resolved, translated = wb_settings.resolve_exit_model("glm-5.2", "cn", self.dir)
        self.assertTrue(translated)
        self.assertEqual(resolved, "GLM-5.2")


class PayloadRewriteTests(unittest.TestCase):
    """生产路径：入口函数必须真的改写 payload['model']。"""

    def setUp(self):
        import wb_proxy
        self.proxy = wb_proxy
        self.dir = os.environ["ACCOUNTS_DIR"]
        self.old = self.proxy.ACCOUNTS_DIR
        self.proxy.ACCOUNTS_DIR = self.dir
        wb_settings.set_unified_models(self.dir, TABLE)
        wb_settings.set_unified_models_enabled(self.dir, True)

    def tearDown(self):
        self.proxy.ACCOUNTS_DIR = self.old

    def test_payload_rewrites_foreign_exit_id(self):
        payload = {"model": "deepseek-v4.1-flash-1017"}
        self.proxy.resolve_unified_model_in_payload(payload, "cn")
        self.assertEqual(payload["model"], "deepseek-v4.1-flash")

    def test_payload_keeps_unified_name_mapping(self):
        payload = {"model": "kimi-k3-1"}
        self.proxy.resolve_unified_model_in_payload(payload, "codearts")
        self.assertEqual(payload["model"], "kimi-k3")

    def test_payload_untouched_when_switch_off(self):
        wb_settings.set_unified_models_enabled(self.dir, False)
        payload = {"model": "deepseek-v4.1-flash-1017"}
        self.proxy.resolve_unified_model_in_payload(payload, "cn")
        self.assertEqual(payload["model"], "deepseek-v4.1-flash-1017")


class FallbackModelResolutionTests(unittest.TestCase):
    """回退到别的出口时，没把握的 id 必须跳过，不能拿原 id 去撞上游 400。"""

    def setUp(self):
        import wb_proxy
        import wb_realm_fallback as rf
        self.proxy, self.rf = wb_proxy, rf
        self.dir = os.environ["ACCOUNTS_DIR"]
        self.old = self.proxy.ACCOUNTS_DIR
        self.proxy.ACCOUNTS_DIR = self.dir
        wb_settings.set_unified_models(self.dir, TABLE)
        wb_settings.set_unified_models_enabled(self.dir, True)
        self._serves = rf.serves
        self._allowed = self.proxy.is_model_banned

    def tearDown(self):
        self.rf.serves = self._serves
        self.proxy.is_model_banned = self._allowed
        self.proxy.ACCOUNTS_DIR = self.old

    def test_codearts_only_id_translates_before_serving(self):
        seen = []
        self.rf.serves = lambda realm, model, allowed=None, **kw: (seen.append(model) or True)
        got = self.rf.model_for("deepseek-v4.1-flash-1017", "cn")
        self.assertEqual(got, "deepseek-v4.1-flash")
        self.assertIn("deepseek-v4.1-flash", seen)
        self.assertNotIn("deepseek-v4.1-flash-1017", seen)

    def test_ambiguous_reverse_tries_every_catalog_candidate(self):
        """kimi-k3 在 cn 侧有两个可能名字，目录里只有其中一个时选它。"""
        wb_settings.set_unified_models(self.dir, {
            "kimi-k3-1": {"cn": "kimi-k3-1", "codearts": "kimi-k3"},
            "kimi-k3.1-pro": {"cn": "kimi-k3.1-pro", "codearts": "kimi-k3"},
        })
        wb_settings.set_unified_models_enabled(self.dir, True)
        seen = []

        def only_dotted(realm, model, allowed=None, **kw):
            seen.append(model)
            return model == "kimi-k3.1-pro"

        self.rf.serves = only_dotted
        self.assertEqual(self.rf.model_for("kimi-k3", "cn"), "kimi-k3.1-pro")
        self.assertIn("kimi-k3.1-pro", seen)

    def test_catalog_proof_is_preferred_before_trusting_the_mapping(self):
        """同一个候选先按「目录证明」试，再退到「显式映射可信」。"""
        wb_settings.set_unified_models(self.dir, {
            "deepseek-v4.1-flash": {"cn": "deepseek-v4.1-flash",
                                    "codearts": "deepseek-v4.1-flash-1017"},
        })
        wb_settings.set_unified_models_enabled(self.dir, True)
        seen = []

        def strict_then_lenient(realm, model, allowed=None, **kw):
            seen.append((model, bool(kw.get("allow_unknown"))))
            return kw.get("allow_unknown") is True

        self.rf.serves = strict_then_lenient
        self.assertEqual(self.rf.model_for("deepseek-v4.1-flash-1017", "cn"),
                         "deepseek-v4.1-flash")
        self.assertEqual(seen[0], ("deepseek-v4.1-flash", False))
        self.assertIn(("deepseek-v4.1-flash", True), seen)

    def test_unknown_id_is_not_guessed(self):
        self.rf.serves = lambda realm, model, allowed=None, **kw: False
        self.assertEqual(self.rf.model_for("totally-unknown-xyz", "cn"), "")


class ServesCatalogGateTests(unittest.TestCase):
    """目录门禁本身：只读内存目录、内置快照算证据、显式映射可越过。"""

    def setUp(self):
        import wb_proxy
        import wb_realm_fallback as rf
        self.proxy, self.rf = wb_proxy, rf
        self.dir = os.environ["ACCOUNTS_DIR"]
        self.old_dir = self.proxy.ACCOUNTS_DIR
        self.proxy.ACCOUNTS_DIR = self.dir

        class ReadyTexts(object):
            def count_ready(self, realm=None, model=None, allowed=None, **kw):
                return 1

        self._pools = self.proxy._ensure_pools
        self.proxy._ensure_pools = lambda: (ReadyTexts(), None)
        self._cache = self.proxy._models_cache
        self._meta = self.proxy._catalog_meta

    def tearDown(self):
        self.proxy._ensure_pools = self._pools
        self.proxy._models_cache = self._cache
        self.proxy._catalog_meta = self._meta
        self.proxy.ACCOUNTS_DIR = self.old_dir

    def _catalog(self, source, ids):
        self.proxy._models_cache = {"cn": {"at": 0.0,
                                           "data": [(mid, {}) for mid in ids]}}
        self.proxy._catalog_meta = {"cn": {"source": source}}

    def test_foreign_id_is_refused_without_explicit_mapping(self):
        self._catalog("remote", ["deepseek-v4.1-flash", "glm-5.2"])
        self.assertFalse(self.rf.serves("cn", "deepseek-v4.1-flash-1017"))
        self.assertTrue(self.rf.serves("cn", "deepseek-v4.1-flash"))
        self.assertTrue(self.rf.serves("cn", "deepseek-v4.1-flash-1017",
                                       allow_unknown=True))

    def test_bundled_catalog_never_vetoes(self):
        # 只有内置快照时不能否决：那只是「宣传清单」，漏掉真实模型。
        self._catalog("bundled", ["deepseek-v4.1-flash"])
        self.assertTrue(self.rf.serves("cn", "deepseek-v4-flash"))
        # 换成压根不在任何目录里的 id：证明上面的断言不是空转（这个 id 在
        # armed 分支里一定会被拒）。
        self.assertTrue(self.rf.serves("cn", "not-in-any-catalog-xyz"))
        self._catalog("remote", ["deepseek-v4.1-flash"])
        self.assertFalse(self.rf.serves("cn", "not-in-any-catalog-xyz"))

    def test_malformed_cache_shape_fails_open(self):
        """缓存形状变了要 fail-open（不否决），不能静默变成误拒。"""
        saved = getattr(self.proxy.wb_catalog, "STATIC_CN_MODELS", None)
        # 清空内置快照，单独观察缓存形状这一路。
        self.proxy.wb_catalog.STATIC_CN_MODELS = []
        self.proxy._catalog_meta = {"cn": {"source": "remote"}}
        try:
            self.proxy._models_cache = {"cn": {"at": 0.0,
                                               "data": ["not-a-pair-element"]}}
            self.assertTrue(self.rf.serves("cn", "deepseek-v4.1-flash-1017"))
            self.proxy._models_cache = {"cn": ["shape-drifted"]}
            self.assertTrue(self.rf.serves("cn", "deepseek-v4.1-flash-1017"))
            # 形状正确且确实不含它时，仍然要拦。
            self.proxy._models_cache = {"cn": {"at": 0.0,
                                               "data": [("deepseek-v4.1-flash", {})]}}
            self.assertFalse(self.rf.serves("cn", "deepseek-v4.1-flash-1017"))
        finally:
            if saved is None:
                delattr(self.proxy.wb_catalog, "STATIC_CN_MODELS")
            else:
                self.proxy.wb_catalog.STATIC_CN_MODELS = saved

    def test_static_snapshot_counts_as_evidence(self):
        static = getattr(self.proxy.wb_catalog, "STATIC_CN_MODELS", ()) or ()
        ids = []
        for item in static:
            if isinstance(item, tuple):
                mid = item[0] if item else None
            elif isinstance(item, dict):
                mid = item.get("id")
            else:
                mid = item
            if mid:
                ids.append(mid)
        self.assertTrue(ids, "内置 cn 快照为空，测试失去意义")
        self._catalog("remote", ["deepseek-v4.1-flash"])
        self.assertTrue(self.rf.serves("cn", ids[0]))

    def test_tuple_shaped_static_entries_are_parsed(self):
        """内置快照的条目是 ("id", meta) 元组时同样算证据。"""
        marker = "tuple-shaped-model-xyz"
        saved = getattr(self.proxy.wb_catalog, "STATIC_CN_MODELS", None)
        self.proxy.wb_catalog.STATIC_CN_MODELS = [(marker, {"name": "x"})]
        try:
            self._catalog("remote", ["deepseek-v4.1-flash"])
            self.assertTrue(self.rf.serves("cn", marker))
        finally:
            if saved is None:
                delattr(self.proxy.wb_catalog, "STATIC_CN_MODELS")
            else:
                self.proxy.wb_catalog.STATIC_CN_MODELS = saved

    def test_serves_never_calls_fetch_models(self):
        calls = []
        original = getattr(self.proxy, "fetch_models")
        self.proxy.fetch_models = lambda *a, **kw: calls.append(a) or []
        try:
            self._catalog("remote", ["deepseek-v4.1-flash"])
            self.rf.serves("cn", "deepseek-v4.1-flash")
            self.rf.serves("cn", "glm-5.2")
        finally:
            self.proxy.fetch_models = original
        self.assertEqual(calls, [], "回退判定不该在请求线程里联网拉目录")


class CodeartsStatusTests(unittest.TestCase):
    """CodeArts 自身 422（参数/模型被拒）要归 4xx，不是 502。"""

    def _handler(self, captured):
        handler = object.__new__(self.proxy.Handler)
        handler._key_id = lambda: "k1"
        handler._json = lambda code, body: captured.update(code=code, body=body) or code
        return handler

    def setUp(self):
        import wb_codearts
        import wb_proxy
        self.proxy, self.codearts = wb_proxy, wb_codearts

    def test_messages_422_becomes_400(self):
        captured = {}
        exc = self.codearts.CodeArtsError("upstream said no", status=422)
        self.proxy.Handler._codearts_anthropic_error(
            self._handler(captured), "m", exc, time.time(), "codearts")
        self.assertEqual(captured["code"], 400, captured)


class SseStatusTests(unittest.TestCase):
    def test_request_scoped_codes_stay_400(self):
        import wb_proxy
        for code in ("11102", "11103", "11152"):
            self.assertEqual(wb_proxy._sse_error_status(code), 400, code)

    def test_transport_errors_stay_502(self):
        import wb_proxy
        self.assertEqual(wb_proxy._sse_error_status("upstream_stream_error"), 502)


if __name__ == "__main__":
    unittest.main(verbosity=2)
