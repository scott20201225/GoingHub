# -*- coding: utf-8 -*-
"""WorkBuddy 云端 ``agentic_search`` provider。

端点取证来自 WorkBuddy 桌面 App 的 MCP 内置工具
（``agentic-search-tool.ts``），由 DSH-Workbuddy-WebSearch 插件
(https://github.com/arnen7000/DSH-Workbuddy-WebSearch, MIT License,
(c) 2026 XingLang & WorkBuddy (小研)) 于 2026-09-24 反查确认：

    POST {chat_base}/agenttool/v1/agentic_search
      {"query": ..., "search_mode": 2, "stream": true, "biz_via": "public"|"internal"}
      Authorization: Bearer <accessToken>
      SSE: event=done 的 data JSON 携带 synthesis.content（带引用的综述）

与 ``workbuddy`` provider 的区别：后者走 ``/agenttool/v1/search`` 返回结构化结果
列表；本 provider 返回**带引用的综述**，并把综述中的来源映射成
``ir.result_item``（正文只挂在首条，避免按来源条数复制全文），供需要
``web_search_result`` 带 url 条目的客户端使用。

凭据与出口复用账号池（OAuth 导入的账号），不读取桌面端落盘 auth 文件。
SSE 帧切分、``<selected-refs>`` 清洗、来源提取与内容截断的纯函数移植自
上述插件的 ``lib/index.js``，并按其 MIT 许可保留署名。

错误统一抛 ``ProviderError``；故障转移、冷却与 SSRF 判定由 registry 负责。
"""

import codecs
import json
import os
import re
import time
import urllib.error
import urllib.request

from .. import ir
from .base import Provider, ProviderError
from .workbuddy import _headers, _opener_for_proxy, _allowed_uids

SEARCH_PATH = "/agenttool/v1/agentic_search"

#: search_mode 固定 PRO（proto 枚举值 2，桌面 App 同款）；env 可临时降档。
DEFAULT_SEARCH_MODE = 2

#: 单次搜索整体超时秒数。插件用 300s；网关工具轮次里默认 120s。
DEFAULT_SEARCH_TIMEOUT = 120.0
SEARCH_TIMEOUT_MAX = 300.0

#: 综述回传上限字符；0 = 不截断。
DEFAULT_MAX_CONTENT_CHARS = 30000
MAX_SOURCES = 20
MAX_TITLE_CHARS = 200

_LINE_SPLIT = re.compile(r"\r\n|\r|\n")
_SELECTED_REFS_OPEN = re.compile(r"<selected-refs\b[^>]*>", re.IGNORECASE)
_SELECTED_REFS_CLOSE_THROUGH = re.compile(r"^[\s\S]*?</selected-refs\s*>", re.IGNORECASE)
_SELECTED_REFS_ANY_TAG = re.compile(r"</?selected-refs\b[^>]*>", re.IGNORECASE)

_TRAILING = re.compile(
    u"[.,;:'\"`*~|_\\]）、。，；：！？【】《》「」『』\u201c\u201d\u2018\u2019\u2026\u2014\u00b7>]+$")

# NOTE: 上层欲复用本地模块的 realm 自动切换（主池 → CodeArts 兜底）时，
# 需在此处扩展 _pick_realms()；本 PR 先交付 provider 本体与显式 realm 绑定，
# 自动切换作为后续增量，避免一次改动跨越两个主题（CONTRIBUTING.md §0）。


def _env_int(name, default, minimum=0):
    try:
        value = int(os.environ.get(name, "") or "")
    except (TypeError, ValueError):
        return default
    return value if value >= minimum else default


def _search_mode():
    return _env_int("WORKBUDDY_SEARCH_MODE", DEFAULT_SEARCH_MODE, minimum=0)


def _timeout_seconds(entry=None):
    entry = entry or {}
    value = entry.get("timeout_ms")
    try:
        seconds = float(value) / 1000.0 if value else DEFAULT_SEARCH_TIMEOUT
    except (TypeError, ValueError):
        seconds = DEFAULT_SEARCH_TIMEOUT
    return min(max(seconds, 5.0), SEARCH_TIMEOUT_MAX)


def _max_content_chars():
    return _env_int("WORKBUDDY_SEARCH_MAX_CONTENT_CHARS", DEFAULT_MAX_CONTENT_CHARS)


# ---------------------------------------------------------------------------
# SSE 解析（移植插件 lib/index.js 的 stream 处理）
# ---------------------------------------------------------------------------

def _find_frame_separator(buf):
    """按 SSE 规范找最早的空行分隔符（LF / CR / CRLF 混合均支持）。"""
    best = None
    for sep in ("\n\n", "\r\n\r\n", "\r\r", "\n\r\n", "\r\n\n"):
        index = buf.find(sep)
        if index >= 0 and (best is None or index < best[0]):
            best = (index, len(sep))
    return best


def _parse_sse_frame(frame):
    """解析单帧，返回 (event, data)；多行 data 按规范拼接。"""
    event_name = ""
    data_parts = []
    for line in _LINE_SPLIT.split(frame):
        if line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith("data:"):
            payload = line[5:]
            if payload.startswith(" "):
                payload = payload[1:]
            data_parts.append(payload)
    return event_name, "".join(data_parts)


def _sse_frames(response, deadline):
    """按块读流逐帧产出；超时抛 ProviderError；流结束后的残帧也产出。"""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    buf = ""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ProviderError("WorkBuddy agentic search timed out reading SSE")
        try:
            chunk = response.read(65536)
        except Exception as exc:
            raise ProviderError("WorkBuddy agentic search stream failed: %s" % exc) from exc
        if not chunk:
            break
        buf += decoder.decode(chunk)
        while True:
            separator = _find_frame_separator(buf)
            if separator is None:
                break
            frame = buf[:separator[0]]
            buf = buf[separator[0] + separator[1]:]
            yield frame
    try:
        buf += decoder.decode(b"", final=True)
    except Exception:
        pass
    if buf:
        yield buf


# ---------------------------------------------------------------------------
# 综述清洗与来源提取（移植插件 lib/index.js，保留 MIT 署名）
# ---------------------------------------------------------------------------

def clean_synthesis(content):
    """清掉面向桌面 UI 的 ``<selected-refs>`` 内部标记。

    不用单条惰性正则（大量未闭合开标签时是 O(n^2)）；按开标签切分后
    每段只扫一遍，总代价 O(n)。
    """
    if not isinstance(content, str):
        return ""
    parts = _SELECTED_REFS_OPEN.split(content)
    out = parts[0]
    for part in parts[1:]:
        out += _SELECTED_REFS_CLOSE_THROUGH.sub("", part, count=1)
    return _SELECTED_REFS_ANY_TAG.sub("", out).strip()


def _strip_trailing(value):
    out = _TRAILING.sub("", value.strip(), count=1)
    while True:
        opens = out.count("(")
        closes = out.count(")")
        if closes > opens and out.endswith(")"):
            out = out[:-1]
            out = _TRAILING.sub("", out, count=1)
            continue
        break
    return out


def extract_sources(content):
    """从综述正文提取来源链接，返回 ``[{url, title?}, ...]``。

    markdown 链接用 ``)`` 定界并允许一层成对括号；裸链在表意文字处截断，
    避免把中文正文吞进 URL。已占用的 markdown 区间跳过。最多 MAX_SOURCES 条。
    """
    sources = []
    seen = set()
    if not isinstance(content, str) or not content:
        return sources

    def consider(url, title=None):
        trimmed = _strip_trailing(url)
        if not trimmed or not re.match(r"^https?://", trimmed, re.IGNORECASE):
            return
        if trimmed in seen:
            return
        seen.add(trimmed)
        if len(sources) >= MAX_SOURCES:
            return
        entry = {"url": trimmed}
        if isinstance(title, str) and title.strip():
            entry["title"] = title.strip()
        sources.append(entry)

    link_pattern = re.compile(
        r"\[([^\]\n]{0,%d})\]\(\s*(https?://(?:[^()\s]|\([^()\s]*\))+)" % MAX_TITLE_CHARS,
        re.IGNORECASE)
    link_spans = []
    for match in link_pattern.finditer(content):
        link_spans.append((match.start(), match.end()))
        consider(match.group(2), match.group(1))

    def inside_link(index):
        for start, end in link_spans:
            if start <= index < end:
                return True
        return False

    bare_pattern = re.compile(
        u"https?://[^\\s<>()\\[\\]{}\"'`\u2018\u2019\u201c\u201d\u2026\u2013\u2014"
        u"\u3000-\u303F\u3040-\u30FF\u3400-\u4DBF\u4E00-\u9FFF\uAC00-\uD7AF"
        u"\uF900-\uFAFF\uFF00-\uFFEF]+", re.IGNORECASE)
    for match in bare_pattern.finditer(content):
        if inside_link(match.start()):
            continue
        consider(match.group(0))
    return sources


def cap_content(content):
    limit = _max_content_chars()
    if limit <= 0 or len(content) <= limit:
        return content
    return (content[:limit] + "\n\n(WorkBuddy agentic search synthesis truncated at "
            "%d characters; raise WORKBUDDY_SEARCH_MAX_CONTENT_CHARS or narrow the query.)"
            % limit)


# ---------------------------------------------------------------------------
# Provider
# ---------------------------------------------------------------------------

class AgenticProvider(Provider):
    name = "agentic"
    kind = frozenset({"search"})

    def _call(self, account, body, entry, timeout):
        import wb_accounts

        domain = str(getattr(account, "domain", "") or "").strip()
        if not domain:
            raise ProviderError("account has no upstream domain", retryable=False)
        url = "https://%s%s" % (domain, SEARCH_PATH)
        headers = _headers(account)
        headers["Accept"] = "text/event-stream"
        request = urllib.request.Request(
            url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=headers, method="POST")
        opener = _opener_for_proxy(getattr(account, "proxy", "") or "")
        deadline = time.monotonic() + timeout
        try:
            response = opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            status = int(getattr(exc, "code", 0) or 0)
            if status in (401, 429):
                raise ProviderError("agentic search account rejected (HTTP %d)" % status)
            raise ProviderError("agentic search upstream HTTP %d" % status,
                                retryable=False)
        except Exception as exc:
            raise ProviderError("agentic search transport failed: %s" % exc) from exc
        try:
            synthesis = ""
            for frame in _sse_frames(response, deadline):
                event_name, data = _parse_sse_frame(frame)
                if event_name != "done" or not data:
                    continue
                try:
                    payload = json.loads(data)
                except (TypeError, ValueError):
                    continue
                text = str((payload.get("synthesis") or {}).get("content") or "")
                if text:
                    synthesis = text
            if not synthesis.strip():
                raise ProviderError("agentic search returned no synthesis",
                                    retryable=False)
            return synthesis
        finally:
            try:
                response.close()
            except Exception:
                pass

    def search(self, req, ctx):
        ctx = ctx or {}
        entry = (ctx.get("entry") or {})
        pool = ctx.get("pool")
        if pool is None:
            raise ProviderError("no account pool is available", retryable=False)
        query = str(req.get("query") or "").strip()
        if len(query) < 2:
            raise ProviderError("agentic search needs a query of at least 2 characters",
                                retryable=False)
        body = {
            "query": query,
            "search_mode": _search_mode(),
            "stream": True,
            "biz_via": "internal" if str(entry.get("realm") or "") == "cn" else "public",
        }
        timeout = _timeout_seconds(entry)
        registry = ctx.get("registry")
        tried = set()
        cooled = set(ctx.get("web_cooled") or ())
        last = None
        synthesis = None
        for _ in range(2):
            account = None
            try:
                account = pool.pick(
                    realm=entry.get("realm"), allowed=_allowed_uids(entry, ctx),
                    exclude=tried | cooled)
            except TypeError:
                account = pool.pick(realm=entry.get("realm"), exclude=tried | cooled)
            if account is None:
                break
            tried.add(getattr(account, "uid", "") or "")
            try:
                synthesis = self._call(account, body, entry, timeout)
                break
            except ProviderError as exc:
                last = exc
                if getattr(account, "uid", "") and registry is not None:
                    registry.mark_account_cooling(getattr(account, "uid", ""))
                if not getattr(exc, "retryable", True):
                    break
        if synthesis is None:
            raise last or ProviderError("no usable account is currently available",
                                        retryable=False)
        cleaned = clean_synthesis(synthesis)
        sources = extract_sources(cleaned)
        capped = cap_content(cleaned)
        rows = []
        if sources:
            for index, source in enumerate(sources):
                # 综述是一篇文档、不是逐条摘要：正文只挂在首条，其余只给 title/url。
                # 每条都带全文时，``search_fetch`` 的文本渲染与 ``web_results``
                # 载荷会按来源条数翻倍（实测 11 条 × 18KB）。
                rows.append(ir.result_item(
                    title=source.get("title") or source.get("url"),
                    url=source.get("url"),
                    content=capped if index == 0 else None,
                    source=self.name,
                ))
        else:
            rows.append(ir.result_item(
                title="WorkBuddy agentic search synthesis",
                url="",
                content=capped,
                source=self.name,
            ))
        try:
            import wb_webtools

            rows = wb_webtools.filter_results(
                rows,
                allowed_domains=req.get("allowed_domains"),
                blocked_domains=req.get("blocked_domains"),
                time_range=req.get("time_range"),
            )
        except Exception:
            pass
        return rows
