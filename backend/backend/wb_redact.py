# -*- coding: utf-8 -*-
"""Outbound prompt two-way redaction (deterministic placeholder + stream-safe restore).

Default OFF. Originals remain strictly in memory for the request lifetime and are
never written to disk or logs. Placeholders use deterministic sha256 prefixes so
repeated turns keep the exact same prompt prefix cache.
"""

from collections import OrderedDict
import hashlib
import json
import re

MAX_ENTRIES = 8192
MAX_PLACEHOLDER_LEN = 32

_PLACEHOLDER_RE = re.compile(r"\{\{[A-Z]{2,8}_[0-9a-f]{8}\}\}")
_PLACEHOLDER_FULL_RE = re.compile(r"^\{\{[A-Z]{2,8}_[0-9a-f]{8}\}\}$")
_PARTIAL_TAIL_RE = re.compile(r"\{\{[A-Z]{0,8}(?:_[0-9a-f]{0,8})?\}?$")

_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_JWT_RE = re.compile(
    r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"
)
_KEY_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:"
    r"sk-proj-[A-Za-z0-9_-]{20,}"
    r"|sk-ant-[A-Za-z0-9_-]{20,}"
    r"|sk-[A-Za-z0-9_-]{20,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|AIza[0-9A-Za-z_-]{35}"
    r"|AKIA[0-9A-Z]{16}"
    r"|xox[baprs]-[0-9A-Za-z-]{10,}"
    r"|hf_[A-Za-z0-9]{20,}"
    r")(?![A-Za-z0-9_-])"
)
_AUTH_RE = re.compile(r"(?i)\b(Bearer\s+)([A-Za-z0-9._~+/=-]{20,})")
_CRED_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+:)([^/\s@]{4,})(@)")
_SEC_RE = re.compile(
    r"""(?i)\b((?:api[_-]?key|access[_-]?token|secret[_-]?key|client[_-]?secret|password|passwd|private[_-]?key)\s*[:=]\s*["']?)([^\s"',;}{]{8,})(["']?)"""
)


def _placeholder(kind, value):
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]
    return "{{%s_%s}}" % (kind, digest)


def _json_escape_inner(value):
    return json.dumps(value, ensure_ascii=False)[1:-1]


class StreamRestorer:
    """Incrementally restores placeholders across arbitrary chunk boundaries."""

    def __init__(self, session, json_escape=False):
        self._session = session
        self._json_escape = bool(json_escape)
        self._buf = ""

    def _replace(self, text):
        return self._session.restore_text(text, json_escape=self._json_escape)

    def feed(self, piece):
        if not piece:
            return ""
        if not self._session or not self._session.has_entries():
            return piece
        data = self._buf + piece
        self._buf = ""
        restored = self._replace(data)
        if not restored:
            return ""
        if restored.endswith("{") and not restored.endswith("{{"):
            self._buf = "{"
            return restored[:-1]
        m = _PARTIAL_TAIL_RE.search(restored)
        if m and len(m.group(0)) <= MAX_PLACEHOLDER_LEN:
            tail = m.group(0)
            self._buf = tail
            return restored[:-len(tail)]
        return restored

    def flush(self):
        if not self._buf:
            return ""
        tail = self._buf
        self._buf = ""
        return self._replace(tail)


class RedactSession:
    """Per-request in-memory redaction state."""

    def __init__(self, config):
        cfg = config if isinstance(config, dict) else {}
        self.enabled = cfg.get("enabled") is True
        words = [
            str(w).strip()
            for w in (cfg.get("words") or [])
            if isinstance(w, str) and len(w.strip()) >= 2
        ]
        self._words = sorted(set(words), key=len, reverse=True)
        self._word_re = (
            re.compile("|".join(re.escape(w) for w in self._words))
            if self._words else None
        )
        self._allow = {
            str(a).strip()
            for a in (cfg.get("allow") or [])
            if isinstance(a, str) and a.strip()
        }
        self._map = OrderedDict()

    def has_entries(self):
        return bool(self._map)

    def _register(self, kind, value):
        if not value or value in self._allow or _PLACEHOLDER_FULL_RE.match(value):
            return value
        token = _placeholder(kind, value)
        if token in self._map:
            self._map.move_to_end(token)
        else:
            if len(self._map) >= MAX_ENTRIES:
                self._map.popitem(last=False)
            self._map[token] = value
        return token

    def redact_text(self, text):
        if not self.enabled or not isinstance(text, str) or not text:
            return text
        out = _PEM_RE.sub(lambda m: self._register("PEM", m.group(0)), text)
        out = _JWT_RE.sub(lambda m: self._register("JWT", m.group(0)), out)
        out = _KEY_RE.sub(lambda m: self._register("KEY", m.group(0)), out)
        out = _AUTH_RE.sub(lambda m: m.group(1) + self._register("AUTH", m.group(2)), out)
        out = _CRED_RE.sub(
            lambda m: m.group(1) + self._register("CRED", m.group(2)) + m.group(3),
            out,
        )
        out = _SEC_RE.sub(
            lambda m: m.group(1) + self._register("SEC", m.group(2)) + m.group(3),
            out,
        )
        if self._word_re is not None:
            out = self._word_re.sub(lambda m: self._register("WORD", m.group(0)), out)
        return out

    def _redact_json_value(self, value):
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, list):
            return [self._redact_json_value(x) for x in value]
        if isinstance(value, dict):
            return {k: self._redact_json_value(v) for k, v in value.items()}
        return value

    def redact_json_string(self, raw):
        if not self.enabled or not isinstance(raw, str) or not raw:
            return raw
        try:
            parsed = json.loads(raw)
        except Exception:
            return self.redact_text(raw)
        return json.dumps(self._redact_json_value(parsed), ensure_ascii=False)

    def _redact_content(self, content):
        if isinstance(content, str):
            return self.redact_text(content)
        if isinstance(content, list):
            out = []
            for part in content:
                if not isinstance(part, dict):
                    out.append(part)
                    continue
                ptype = str(part.get("type") or "").lower()
                if ptype in ("text", "input_text", "output_text") and isinstance(part.get("text"), str):
                    cp = dict(part)
                    cp["text"] = self.redact_text(cp["text"])
                    out.append(cp)
                elif ptype == "tool_result" and "content" in part:
                    cp = dict(part)
                    cp["content"] = self._redact_content(cp["content"])
                    out.append(cp)
                elif ptype in ("function_call", "custom_tool_call") and isinstance(part.get("arguments"), str):
                    cp = dict(part)
                    cp["arguments"] = self.redact_json_string(cp["arguments"])
                    out.append(cp)
                elif ptype == "function_call_output" and isinstance(part.get("output"), str):
                    cp = dict(part)
                    cp["output"] = self.redact_text(cp["output"])
                    out.append(cp)
                else:
                    out.append(part)
            return out
        return content

    def _redact_messages(self, messages):
        if not isinstance(messages, list):
            return messages
        out = []
        for msg in messages:
            if not isinstance(msg, dict):
                out.append(msg)
                continue
            cp = dict(msg)
            if "content" in cp:
                cp["content"] = self._redact_content(cp["content"])
            if isinstance(cp.get("tool_calls"), list):
                tcs = []
                for tc in cp["tool_calls"]:
                    if isinstance(tc, dict) and isinstance(tc.get("function"), dict):
                        fn = dict(tc["function"])
                        if isinstance(fn.get("arguments"), str):
                            fn["arguments"] = self.redact_json_string(fn["arguments"])
                        tc_cp = dict(tc)
                        tc_cp["function"] = fn
                        tcs.append(tc_cp)
                    else:
                        tcs.append(tc)
                cp["tool_calls"] = tcs
            out.append(cp)
        return out

    def redact_payload(self, payload, route="chat"):
        """Return a shallow-copied payload with outbound text fields redacted."""
        if not self.enabled or not isinstance(payload, dict):
            return payload
        out = dict(payload)
        if route == "responses":
            if isinstance(out.get("instructions"), str):
                out["instructions"] = self.redact_text(out["instructions"])
            inp = out.get("input")
            if isinstance(inp, str):
                out["input"] = self.redact_text(inp)
            elif isinstance(inp, list):
                items = []
                for item in inp:
                    if not isinstance(item, dict):
                        items.append(item)
                        continue
                    cp = dict(item)
                    if "content" in cp:
                        cp["content"] = self._redact_content(cp["content"])
                    if isinstance(cp.get("arguments"), str):
                        cp["arguments"] = self.redact_json_string(cp["arguments"])
                    if isinstance(cp.get("output"), str):
                        cp["output"] = self.redact_text(cp["output"])
                    items.append(cp)
                out["input"] = items
            return out
        if route == "messages":
            if "system" in out:
                out["system"] = self._redact_content(out["system"])
            if "messages" in out:
                out["messages"] = self._redact_messages(out["messages"])
            return out
        if "messages" in out:
            out["messages"] = self._redact_messages(out["messages"])
        return out

    def restore_text(self, text, json_escape=False):
        if not self._map or not isinstance(text, str) or "{{" not in text:
            return text

        def repl(m):
            token = m.group(0)
            orig = self._map.get(token)
            if orig is None:
                return token
            return _json_escape_inner(orig) if json_escape else orig

        return _PLACEHOLDER_RE.sub(repl, text)

    def _restore_json_value(self, value):
        if isinstance(value, str):
            return self.restore_text(value)
        if isinstance(value, list):
            return [self._restore_json_value(x) for x in value]
        if isinstance(value, dict):
            return {k: self._restore_json_value(v) for k, v in value.items()}
        return value

    def restore_json_string(self, raw):
        if not self._map or not isinstance(raw, str) or "{{" not in raw:
            return raw
        try:
            parsed = json.loads(raw)
        except Exception:
            return self.restore_text(raw)
        return json.dumps(self._restore_json_value(parsed), ensure_ascii=False)

    def restore_chat_response(self, obj):
        if not self._map or not isinstance(obj, dict):
            return obj
        choices = obj.get("choices")
        if not isinstance(choices, list):
            return obj
        for ch in choices:
            if not isinstance(ch, dict):
                continue
            msg = ch.get("message")
            if not isinstance(msg, dict):
                continue
            if isinstance(msg.get("content"), str):
                msg["content"] = self.restore_text(msg["content"])
            if isinstance(msg.get("reasoning_content"), str):
                msg["reasoning_content"] = self.restore_text(msg["reasoning_content"])
            for tc in msg.get("tool_calls") or []:
                if isinstance(tc, dict) and isinstance(tc.get("function"), dict):
                    fn = tc["function"]
                    if isinstance(fn.get("arguments"), str):
                        fn["arguments"] = self.restore_json_string(fn["arguments"])
        return obj

    def make_stream_restorer(self, json_escape=False):
        return StreamRestorer(self, json_escape=json_escape)


def restore_sse_frame(session, frame, restorers):
    """Restore redaction placeholders inside an Anthropic/Responses SSE frame.

    ``restorers`` is a per-stream dict mapping stream key -> StreamRestorer so
    placeholders split across adjacent delta frames are buffered and restored
    safely without modifying upstream event state machines.
    """
    if not session or not session.has_entries() or not frame:
        return frame
    try:
        raw = frame.decode("utf-8") if isinstance(frame, (bytes, bytearray)) else str(frame)
    except UnicodeDecodeError:
        return frame
    if not raw or "data:" not in raw:
        return frame
    lines = raw.splitlines(keepends=True)
    changed = False
    for idx, line in enumerate(lines):
        if not line.startswith("data:"):
            continue
        payload_text = line[5:].strip()
        if not payload_text or payload_text == "[DONE]":
            continue
        try:
            obj = json.loads(payload_text)
        except (TypeError, ValueError):
            continue
        if not isinstance(obj, dict):
            continue
        ev_type = str(obj.get("type") or "")
        local_changed = False

        def _feed(key, text, json_escape=False):
            r = restorers.get(key)
            if r is None:
                r = session.make_stream_restorer(json_escape=json_escape)
                restorers[key] = r
            return r.feed(text)

        def _flush(key):
            r = restorers.pop(key, None)
            return r.flush() if r is not None else ""

        if ev_type == "content_block_delta":
            delta = obj.get("delta")
            if isinstance(delta, dict):
                bidx = obj.get("index", 0)
                dt = str(delta.get("type") or "")
                if dt == "text_delta" and isinstance(delta.get("text"), str):
                    out = _feed(("m_text", bidx), delta["text"])
                    if out != delta["text"]:
                        delta["text"] = out
                        local_changed = True
                elif dt == "thinking_delta" and isinstance(delta.get("thinking"), str):
                    out = _feed(("m_think", bidx), delta["thinking"])
                    if out != delta["thinking"]:
                        delta["thinking"] = out
                        local_changed = True
                elif dt == "input_json_delta" and isinstance(delta.get("partial_json"), str):
                    out = _feed(("m_json", bidx), delta["partial_json"], json_escape=True)
                    if out != delta["partial_json"]:
                        delta["partial_json"] = out
                        local_changed = True
        elif ev_type == "content_block_stop":
            bidx = obj.get("index", 0)
            for k in (("m_text", bidx), ("m_think", bidx), ("m_json", bidx)):
                _flush(k)
        elif ev_type in ("response.output_text.delta", "response.reasoning_summary_text.delta",
                         "response.function_call_arguments.delta", "response.custom_tool_call_input.delta"):
            if isinstance(obj.get("delta"), str):
                is_json = ev_type == "response.function_call_arguments.delta"
                key = (ev_type, obj.get("item_id", ""), obj.get("output_index", 0), obj.get("content_index", 0))
                out = _feed(key, obj["delta"], json_escape=is_json)
                if out != obj["delta"]:
                    obj["delta"] = out
                    local_changed = True
        elif ev_type in ("response.output_text.done", "response.reasoning_summary_text.done",
                         "response.function_call_arguments.done", "response.custom_tool_call_input.done"):
            base_delta = ev_type[:-5] + ".delta"
            _flush((base_delta, obj.get("item_id", ""), obj.get("output_index", 0), obj.get("content_index", 0)))
            for field in ("text", "arguments", "input"):
                if isinstance(obj.get(field), str):
                    is_json = field == "arguments"
                    out = session.restore_json_string(obj[field]) if is_json else session.restore_text(obj[field])
                    if out != obj[field]:
                        obj[field] = out
                        local_changed = True
        elif ev_type in ("response.output_item.done", "response.completed", "response.incomplete"):
            restored = session._restore_json_value(obj)
            if restored != obj:
                obj = restored
                local_changed = True
        if local_changed:
            eol = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
            lines[idx] = "data: " + json.dumps(obj, ensure_ascii=False) + eol
            changed = True
    if not changed:
        return frame
    text = "".join(lines)
    return text.encode("utf-8") if isinstance(frame, (bytes, bytearray)) else text
