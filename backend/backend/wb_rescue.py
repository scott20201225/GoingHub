# -*- coding: utf-8 -*-
"""wb_rescue.py — 11-128 分级内容抢救与成功步骤记忆缓存（stdlib only）。

当上游返回 400/403（code 11-128 / unapproved channel）时，在请求级（独立于
换号预算 MaxRotate，也不计入账号失败/冷却）按 3 个递进阶段清洗/拆分系统
提示词与工具描述：
  1. split_system   ：将客户端 system/developer 文本折叠到首条 user 消
                      息的前缀上下文中，系统角色替换为极简中性提示词；
  2. strip_system   ：彻底剥离客户端 system/developer，仅保留极简中性
                      system 提示词；
  3. neutral_minimal：在 stage 2 基础上精简冗长工具描述，并剥离首条 user
                      消息中由抢救/包装引入的系统指令块。

核心安全约束：
  - **仅在确认上游成功返回后**才将对应 `(realm, model, prompt_mode, system,
    tools)` 哈希与命中的抢救阶段写入缓存（30 分钟 TTL / 1024 条 LRU）；
  - 缓存表为空时跳过哈希键计算（热路径零开销）；
  - 命中缓存阶段却再次触发 11-128 时，**立即失效该条目**并回退原样重
    试（避免陈旧/误命中阶段持续污染同一指纹）；
  - custom 提示词模式显式退出抢救路径；
  - 发生跨模型降级时不把降级后的成功写回原模型的记忆槽。
"""

from collections import OrderedDict
import copy
import hashlib
import json
import threading
import time

import wb_prompt

_AFTER_TOOLS_MODELS = {}
_AFTER_TOOLS_LOCK = threading.Lock()
_AFTER_TOOLS_LIMIT = 256


def is_after_tools_refusal_text(text):
    low = str(text or "").lower()
    return "must end with a user message" in low or '"code":11153' in low.replace(" ", "") or '"code":"11153"' in low.replace(" ", "")


def repair_after_tools_payload(payload):
    """Insert an empty assistant message between trailing tool results and user turn for 11153."""
    if not isinstance(payload, dict):
        return None
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return None
    index = len(messages) - 1
    while index >= 0 and isinstance(messages[index], dict) and str(messages[index].get("role") or "").strip().lower() == "user":
        index -= 1
    if index == len(messages) - 1 or index < 0:
        return None
    if not (isinstance(messages[index], dict) and str(messages[index].get("role") or "").strip().lower() == "tool"):
        return None
    fixed = copy.deepcopy(payload)
    fixed["messages"].insert(index + 1, {"role": "assistant", "content": ""})
    return fixed


def remember_after_tools(credential_key, model):
    name = str(model or "").strip()
    if not name:
        return
    key = str(credential_key or "").strip()
    with _AFTER_TOOLS_LOCK:
        bucket = _AFTER_TOOLS_MODELS.setdefault(key, OrderedDict())
        bucket.pop(name, None)
        bucket[name] = None
        while len(bucket) > _AFTER_TOOLS_LIMIT:
            bucket.popitem(last=False)


def apply_remembered_after_tools(credential_key, model, payload):
    name = str(model or "").strip()
    if not name:
        return payload
    key = str(credential_key or "").strip()
    with _AFTER_TOOLS_LOCK:
        bucket = _AFTER_TOOLS_MODELS.get(key)
        if not bucket or name not in bucket:
            return payload
        bucket.move_to_end(name)
    fixed = repair_after_tools_payload(payload)
    return fixed if fixed is not None else payload


def reset_after_tools_memory():
    with _AFTER_TOOLS_LOCK:
        _AFTER_TOOLS_MODELS.clear()

MAX_RESCUE_STAGE = 3
RESCUE_STAGE_LABELS = {
    1: "split_system",
    2: "strip_system",
    3: "neutral_minimal",
}
DEFAULT_TTL = 1800.0
DEFAULT_MAX_ENTRIES = 1024
_TOOL_DESC_MAX_CHARS = 120
_CONTEXT_PREFIX = "[Context]\n"


def _content_to_text(content):
    """Extract deterministic text representation from a message content value."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if "text" in item and isinstance(item["text"], str):
                    parts.append(item["text"])
                else:
                    parts.append(
                        json.dumps(item, sort_keys=True, separators=(",", ":"),
                                   ensure_ascii=False)
                    )
            else:
                parts.append(str(item))
        return "\n".join(parts)
    if isinstance(content, dict):
        return json.dumps(content, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False)
    return str(content)


def _extract_system_blob(messages):
    """Collect normalized text of all system/developer messages."""
    chunks = []
    for msg in messages or ():
        if not isinstance(msg, dict):
            continue
        if msg.get("role") in ("system", "developer"):
            chunks.append(_content_to_text(msg.get("content")))
    return "\n\n".join(chunks)


def _extract_tools_blob(tools):
    """Canonical JSON string of tool definitions, or '' when absent."""
    if not tools:
        return ""
    try:
        return json.dumps(tools, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False)
    except (TypeError, ValueError):
        return str(tools)


def rescue_key(realm, model, prompt_mode, messages, tools=None):
    """Compute SHA-256 fingerprint for (realm, model, prompt_mode, system, tools)."""
    material = json.dumps(
        [
            str(realm or ""),
            str(model or ""),
            str(prompt_mode or "passthrough"),
            _extract_system_blob(messages),
            _extract_tools_blob(tools),
        ],
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _prepend_context_to_user(msg, context_text):
    """Return a copy of a user message with context_text prepended."""
    prefix = _CONTEXT_PREFIX + context_text + "\n\n"
    copied = dict(msg)
    content = copied.get("content")
    if isinstance(content, list):
        copied["content"] = [{"type": "text", "text": prefix}] + list(content)
    elif content is None:
        copied["content"] = prefix.rstrip("\n")
    else:
        copied["content"] = prefix + str(content)
    return copied


def _strip_context_prefix(msg):
    """Remove any [Context] wrapper previously prepended in stage 1."""
    if not isinstance(msg, dict):
        return msg
    content = msg.get("content")
    if isinstance(content, str) and content.startswith(_CONTEXT_PREFIX):
        sep = content.find("\n\n")
        if sep != -1:
            copied = dict(msg)
            copied["content"] = content[sep + 2:]
            return copied
    if isinstance(content, list) and content:
        first = content[0]
        if (isinstance(first, dict) and first.get("type") == "text"
                and isinstance(first.get("text"), str)
                and first["text"].startswith(_CONTEXT_PREFIX)):
            copied = dict(msg)
            copied["content"] = list(content[1:])
            return copied
    return msg


def _compact_tool_description(text, limit=_TOOL_DESC_MAX_CHARS):
    """Truncate tool description safely by character boundary (never split UTF-8)."""
    s = str(text or "").strip()
    if len(s) <= limit:
        return s
    return s[:limit].rstrip()


def _neutralize_tools(tools):
    """Return a new tools list with overly verbose descriptions compacted."""
    if not isinstance(tools, list):
        return tools
    out = []
    for tool in tools:
        if not isinstance(tool, dict):
            out.append(tool)
            continue
        tcopy = dict(tool)
        if "description" in tcopy and isinstance(tcopy["description"], str):
            tcopy["description"] = _compact_tool_description(tcopy["description"])
        fn = tcopy.get("function")
        if isinstance(fn, dict):
            fncopy = dict(fn)
            if "description" in fncopy and isinstance(fncopy["description"], str):
                fncopy["description"] = _compact_tool_description(fncopy["description"])
            tcopy["function"] = fncopy
        out.append(tcopy)
    return out


def apply_rescue_stage(body, stage):
    """Return a new payload dict transformed for the requested rescue stage (1..3)."""
    if not isinstance(body, dict) or stage <= 0:
        return body
    out = dict(body)
    msgs = list(body.get("messages") or [])

    if stage == 1:
        sys_parts = []
        non_sys = []
        for m in msgs:
            if isinstance(m, dict) and m.get("role") in ("system", "developer"):
                txt = _content_to_text(m.get("content")).strip()
                if txt:
                    sys_parts.append(txt)
            else:
                non_sys.append(m)
        combined = "\n\n".join(sys_parts)
        if combined:
            placed = False
            rebuilt = []
            for m in non_sys:
                if not placed and isinstance(m, dict) and m.get("role") == "user":
                    rebuilt.append(_prepend_context_to_user(m, combined))
                    placed = True
                else:
                    rebuilt.append(m)
            if not placed:
                rebuilt.insert(0, {"role": "user", "content": combined})
            non_sys = rebuilt
        out["messages"] = [{"role": "system", "content": wb_prompt.DEGRADED_PROMPT}] + non_sys
        return out

    if stage == 2:
        out["messages"] = wb_prompt.rewrite(msgs, wb_prompt.DEGRADED_PROMPT)
        return out

    # Stage 3 (and any stage >= MAX_RESCUE_STAGE): strip system/context wrappers
    # and compact tool descriptions while keeping valid tool schemas intact.
    cleaned = []
    stripped_first = False
    for m in wb_prompt.rewrite(msgs, wb_prompt.DEGRADED_PROMPT):
        if not stripped_first and isinstance(m, dict) and m.get("role") == "user":
            cleaned.append(_strip_context_prefix(m))
            stripped_first = True
        else:
            cleaned.append(m)
    out["messages"] = cleaned
    if out.get("tools"):
        out["tools"] = _neutralize_tools(out["tools"])
    return out


class ContentRescueMemory(object):
    """Thread-safe 30-min TTL / 1024-entry LRU cache of confirmed rescue stages."""

    def __init__(self, ttl=DEFAULT_TTL, max_entries=DEFAULT_MAX_ENTRIES):
        self.ttl = float(ttl)
        self.max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._entries = OrderedDict()

    def is_empty(self):
        """Fast empty check so hot path skips SHA-256 key hashing when unused."""
        with self._lock:
            return not self._entries

    def _prune_expired_locked(self, now):
        expired = [k for k, (_stage, exp) in self._entries.items() if now >= exp]
        for k in expired:
            self._entries.pop(k, None)

    def get(self, key, now=None):
        """Return remembered rescue stage (1..3), or 0 on miss/expired."""
        if not key:
            return 0
        now = time.time() if now is None else float(now)
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return 0
            stage, expires_at = item
            if now >= expires_at:
                self._entries.pop(key, None)
                return 0
            self._entries.move_to_end(key)
            return stage

    def remember(self, key, stage, now=None):
        """Persist confirmed rescue stage after upstream success."""
        try:
            stage_num = int(stage)
        except (TypeError, ValueError):
            return False
        if not key or not (1 <= stage_num <= MAX_RESCUE_STAGE):
            return False
        now = time.time() if now is None else float(now)
        with self._lock:
            self._prune_expired_locked(now)
            self._entries[key] = (stage_num, now + self.ttl)
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)
            return True

    def invalidate(self, key):
        """Remove a cached rescue entry immediately."""
        if not key:
            return False
        with self._lock:
            return self._entries.pop(key, None) is not None

    def reset(self):
        """Clear all remembered rescue stages."""
        with self._lock:
            self._entries.clear()

    def stats(self, now=None):
        """Return live entry count and cache bounds."""
        now = time.time() if now is None else float(now)
        with self._lock:
            self._prune_expired_locked(now)
            return {
                "entries": len(self._entries),
                "ttl_seconds": self.ttl,
                "max_entries": self.max_entries,
            }
