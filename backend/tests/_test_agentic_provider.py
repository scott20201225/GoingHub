# -*- coding: utf-8 -*-
"""agentic provider 离线回归。

Sections:
  [1] SSE 帧切分与 data 拼接
  [2] 综述清洗（selected-refs，O(n) 路径）
  [3] 来源提取（markdown / 裸链 / 上限 / 去重）
  [4] provider 选号与 realm / allowed_uids 透传
  [5] 综述 → ir.result_item 映射
  [6] 注册与默认配置（默认关）
"""

import json
import os
import sys
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

from wb_webgateway import ir, settings as gw_settings  # noqa: E402
from wb_webgateway.providers import agentic  # noqa: E402

PASS = 0
FAIL = 0


def check(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print("  [PASS] %s" % name)
    else:
        FAIL += 1
        print("  [FAIL] %s -> %s" % (name, detail))


print("[1] SSE frames")
check("LF separator", agentic._find_frame_separator("a\n\nb") == (1, 2))
check("CRLF separator", agentic._find_frame_separator("a\r\n\r\nb") == (1, 4))
check("mixed separator", agentic._find_frame_separator("a\n\r\nb") == (1, 3))
check("no separator", agentic._find_frame_separator("abcdef") is None)
event, data = agentic._parse_sse_frame("event: done\ndata: {\"a\":\ndata: 1}")
check("event name and multi-line data", event == "done" and data == '{"a":1}', (event, data))
event, data = agentic._parse_sse_frame("data:  {\"b\":2}")
check("exactly one leading space stripped", data == ' {"b":2}', repr(data))

frames = []
response = SimpleNamespace(read=mock.Mock(side_effect=[
    b"event: ping\ndata: hi\n\n",
    b"event: done\ndata: {\"synthesis\":{\"content\":\"ok\"}}\n\n",
    b"",
]))
for frame in agentic._sse_frames(response, __import__("time").monotonic() + 5):
    frames.append(frame)
check("stream yields all frames then stops", len(frames) == 2, frames)

print("[2] synthesis cleaning")
raw = "before<selected-refs mode='inline'>HIDDEN</selected-refs>after"
check("wrapped internal marker dropped", agentic.clean_synthesis(raw) == "beforeafter",
      agentic.clean_synthesis(raw))
check("orphan tag stripped", agentic.clean_synthesis("a</selected-refs>b") == "ab")
check("non-string is empty", agentic.clean_synthesis(None) == "")

print("[3] source extraction")
text = ("See [Wiki](https://zh.wikipedia.org/wiki/中文_(bar)) and "
        "https://example.com/a。下一句中文继续。")
sources = agentic.extract_sources(text)
check("markdown link keeps non-ascii and paired parens",
      any("zh.wikipedia.org/wiki/中文_(bar)" in s["url"] for s in sources), sources)
check("markdown title retained", any(s.get("title") == "Wiki" for s in sources), sources)
check("bare link stops at CJK punctuation",
      any(s["url"] == "https://example.com/a" for s in sources), sources)
check("duplicate urls collapsed",
      len(agentic.extract_sources("https://x.test/a https://x.test/a")) == 1)
many = " ".join("https://s%d.test/a" % i for i in range(30))
check("source cap is MAX_SOURCES", len(agentic.extract_sources(many)) == agentic.MAX_SOURCES)

print("[4] provider selection")
account = SimpleNamespace(uid="u1", domain="cn.test", proxy="",
                          headers=lambda purpose="chat": {"Authorization": "Bearer t"})
pool = SimpleNamespace(pick=mock.Mock(return_value=account))
provider = agentic.AgenticProvider()
registry = SimpleNamespace(mark_account_cooling=mock.Mock())
body = {"query": "weather", "search_mode": 2, "stream": True, "biz_via": "public"}
sse = ("event: done\ndata: " + json.dumps({"synthesis": {"content": "ok [src](https://a.test/1)"}}) + "\n\n").encode()
with mock.patch.object(agentic.urllib.request, "Request") as req_cls, \
        mock.patch.object(agentic, "_opener_for_proxy") as opener_fn:
    opener = mock.Mock()
    opener.open.return_value = SimpleNamespace(read=mock.Mock(side_effect=[sse, b""]),
                                               close=mock.Mock())
    opener_fn.return_value = opener
    rows = provider.search(
        {"query": "weather"},
        {"pool": pool, "registry": registry,
         "entry": {"realm": "cn", "allowed_uids": ["u1"]},
         "web_cooled": []})
check("realm and allowed_uids forwarded to pool",
      pool.pick.call_args.kwargs.get("realm") == "cn"
      and set(pool.pick.call_args.kwargs.get("allowed") or ()) == {"u1"},
      pool.pick.call_args)
sent = req_cls.call_args.kwargs.get("data") or req_cls.call_args[1].get("data")
check("biz_via internal for cn", json.loads(sent.decode("utf-8"))["biz_via"] == "internal")

registry2 = SimpleNamespace(mark_account_cooling=mock.Mock())
pool2 = SimpleNamespace(pick=mock.Mock(return_value=None))
try:
    provider.search({"query": "weather"}, {"pool": pool2, "registry": registry2})
    check("no account raises ProviderError", False)
except Exception as exc:
    check("no account raises ProviderError", exc.__class__.__name__ == "ProviderError", exc)

print("[5] result mapping")
check("rows are ir result items",
      bool(rows) and set(ir.result_item("t", "https://x").keys()) == set(rows[0].keys()),
      rows)
check("source url mapped", any(r["url"] == "https://a.test/1" for r in rows), rows)
check("synthesis in first content", "ok" in (rows[0]["content"] or ""), rows)
# 综述只挂在首条：每条都带全文会让 search_fetch 的文本与载荷按来源条数翻倍。
check("synthesis not duplicated per source",
      sum(len(r["content"] or "") for r in rows) == len(rows[0]["content"] or ""), rows)
check("provider tag set", all(r["source"] == "agentic" for r in rows), rows)

print("[6] registration and defaults")
defaults = gw_settings.defaults()
agentic_entries = [e for e in defaults["search_providers"] if e.get("name") == "agentic"]
check("agentic entry present in defaults", len(agentic_entries) == 1, defaults)
check("agentic provider defaults to disabled", agentic_entries and agentic_entries[0]["enabled"] is False)
import wb_webgateway as gw  # noqa: E402
reg = gw.build_registry(pool=None, accounts_dir=None)
check("build_registry registers agentic", "agentic" in [p.name for p in reg.all()],
      [p.name for p in reg.all()])

print("[7] timeout bounds")
# 面板保存时新条目不带 timeout_ms（prevPick 拿到空对象），缺省值必须在
# settings 侧落地，否则 agentic 会被补成 20s、深度检索中途被截断。
norm = gw_settings.normalize({"search_providers": [
    {"name": "agentic", "enabled": True},
    {"name": "workbuddy", "enabled": True},
    {"name": "local-engines", "enabled": True},
]})
by_name = {e["name"]: e for e in norm["search_providers"]}
check("agentic timeout defaults to 120s when omitted",
      by_name["agentic"]["timeout_ms"] == 120000, by_name["agentic"])
check("agentic timeout keeps a long upper bound",
      gw_settings.normalize({"search_providers": [
          {"name": "agentic", "timeout_ms": 280000}]})["search_providers"][0]["timeout_ms"]
      == 280000)
check("workbuddy timeout defaults unchanged",
      by_name["workbuddy"]["timeout_ms"] == 20000, by_name["workbuddy"])
check("workbuddy timeout cap unchanged",
      gw_settings.normalize({"search_providers": [
          {"name": "workbuddy", "timeout_ms": 999999}]})["search_providers"][0]["timeout_ms"]
      == 60000)

print("PASS=%d FAIL=%d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
