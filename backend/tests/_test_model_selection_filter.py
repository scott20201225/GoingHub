# -*- coding: utf-8 -*-
"""离线验证：「网关模型清单」勾选作为 /v1/models 与 /codex/models 的发现白名单。

覆盖：
  1. filter_models_by_selection（None / [] / 纯空白 = 不限制全量；非空取交集）
  2. 单出口 /v1/models：API 客户端只拿到勾选项，面板（有效 X-Panel-Token）仍看全量
  3. realm=all 合并目录同样过滤，面板旁路
  4. 未保存过选择或空列表 [] 均视为不限制，保持全量
"""
import os
import sys
import tempfile
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))
_TMP = tempfile.mkdtemp(prefix="wb-model-selection-")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "accounts")
os.environ["WB_PROXY_USAGE_DIR"] = _TMP
os.makedirs(os.environ["ACCOUNTS_DIR"], exist_ok=True)

import wb_proxy  # noqa: E402
import wb_http_models  # noqa: E402

PASS = FAIL = 0


def check(name, got, want):
    global PASS, FAIL
    ok = got == want
    print("%s %s: got=%r want=%r"
          % ("PASS" if ok else "FAIL", name, got, want))
    if ok:
        PASS += 1
    else:
        FAIL += 1


MODELS = [{"id": "a"}, {"id": "b"}, {"id": "c"}]

# ---------------------------------------------------------------- 纯函数
check("None = 从未保存，保持全量",
      [m["id"] for m in wb_http_models.filter_models_by_selection(MODELS, None)],
      ["a", "b", "c"])
check("[] = 未勾选任何模型，视为不限制返回全量",
      [m["id"] for m in wb_http_models.filter_models_by_selection(MODELS, [])],
      ["a", "b", "c"])
check("仅空白项 = 视为不限制返回全量",
      [m["id"] for m in wb_http_models.filter_models_by_selection(
          MODELS, ["", "  ", None])],
      ["a", "b", "c"])
check("非空 = 只保留勾选项",
      [m["id"] for m in wb_http_models.filter_models_by_selection(
          MODELS, ["a", "c"])],
      ["a", "c"])
check("下架/未知 id 不凭空出现",
      [m["id"] for m in wb_http_models.filter_models_by_selection(
          MODELS, ["a", "gone", "c"])],
      ["a", "c"])
check("空白/数字 id 清洗",
      [m["id"] for m in wb_http_models.filter_models_by_selection(
          MODELS, [" a ", "", None, "c"])],
      ["a", "c"])
check("保持目录顺序",
      [m["id"] for m in wb_http_models.filter_models_by_selection(
          MODELS, ["c", "a"])],
      ["a", "c"])

# ---------------------------------------------------------------- handler 接线
ENTRIES = [("a", {}), ("b", {}), ("c", {})]


class FakeHandler(object):
    key_entry = None

    def __init__(self, panel):
        self.panel = panel
        self.payload = None
        self.status = None

    def _authorized(self):
        return True

    def _request_realm(self):
        return "cn"

    def _panel_ok(self):
        return self.panel

    def _json(self, code, payload):
        self.status = code
        self.payload = payload
        return payload

    def _error(self, code, message, typ="invalid_request_error"):
        raise AssertionError("unexpected error %s: %s" % (code, message))


with mock.patch.object(wb_proxy, "fetch_models", lambda realm=None: list(ENTRIES)), \
     mock.patch.object(wb_proxy.wb_modelsdev, "refresh_async", lambda *a, **k: None), \
     mock.patch.object(wb_proxy, "model_entry", lambda mid, meta, realm=None: {"id": mid}), \
     mock.patch.object(wb_proxy, "pinned_account", lambda: None), \
     mock.patch.object(wb_proxy, "catalog_meta", lambda realm: None), \
     mock.patch.object(wb_proxy.wb_tiers, "requires_pro", lambda mid, realm: False), \
     mock.patch.object(wb_proxy.wb_tiers, "ingested_at", lambda realm: None), \
     mock.patch.object(wb_proxy.wb_settings, "filter_models_by_key", lambda d: False), \
     mock.patch.object(wb_proxy.wb_settings, "models_only_available", lambda d: False):

    with mock.patch.object(wb_proxy.wb_settings, "agent_model_selection",
                           lambda d: ["a", "c", "gone"]):
        api = FakeHandler(panel=False)
        wb_proxy.Handler._get_v1_models(api)
        check("API 客户端只拿到勾选项",
              [m["id"] for m in api.payload["data"]], ["a", "c"])

        panel = FakeHandler(panel=True)
        wb_proxy.Handler._get_v1_models(panel)
        check("面板（有效 Panel-Token）仍拿到完整目录",
              [m["id"] for m in panel.payload["data"]], ["a", "b", "c"])

    with mock.patch.object(wb_proxy.wb_settings, "agent_model_selection",
                           lambda d: None):
        api2 = FakeHandler(panel=False)
        wb_proxy.Handler._get_v1_models(api2)
        check("从未保存过选择 = 保持全量（升级兼容）",
              [m["id"] for m in api2.payload["data"]], ["a", "b", "c"])

    with mock.patch.object(wb_proxy.wb_settings, "agent_model_selection",
                           lambda d: []):
        api3 = FakeHandler(panel=False)
        wb_proxy.Handler._get_v1_models(api3)
        check("空列表 [] = 不限制返回全量",
              [m["id"] for m in api3.payload["data"]], ["a", "b", "c"])

    # ------------------------------------------------------------ 合并目录
    merged_payload = {"object": "list", "realm": "all",
                      "data": [dict(m) for m in MODELS]}
    with mock.patch.dict(os.environ, {"WB_GO_AUTO_ROUTE": "1"}), \
         mock.patch.object(wb_http_models, "_all_models_payload",
                           return_value=dict(merged_payload)), \
         mock.patch.object(wb_proxy.wb_settings, "agent_model_selection",
                           lambda d: ["b"]):
        class MergeHandler(FakeHandler):
            def _request_realm(self):
                return None

        m_api = MergeHandler(panel=False)
        wb_proxy.Handler._get_v1_models(m_api)
        check("realm=all 合并目录同样过滤",
              [m["id"] for m in m_api.payload["data"]], ["b"])
        m_panel = MergeHandler(panel=True)
        wb_proxy.Handler._get_v1_models(m_panel)
        check("realm=all 面板旁路",
              [m["id"] for m in m_panel.payload["data"]], ["a", "b", "c"])

print()
print("PASSED: %d  FAILED: %d" % (PASS, FAIL))
if FAIL:
    sys.exit(1)
print("ALL PASS")
