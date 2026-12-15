# -*- coding: utf-8 -*-
"""Seeded, high-concurrency deterministic mock WorkBuddy upstream server.

Uses Python stdlib asyncio so 200-500+ concurrent SSE / long-stream clients do
not saturate the mock upstream itself. Supports gzipped requests, streaming SSE
(text, reasoning, interleaved multi-tool calls, CRLF, fragmented UTF-8, comment
heartbeats), deterministic seeded token usage, fault injection, and exact
authoritative call/usage/cancellation recording for reconciliation.

Run standalone: python tests/hybrid/mock_upstream.py --help
"""
import argparse
import asyncio
from dataclasses import dataclass, field
import gzip
import hashlib
import json
import os
import random
import re
import signal
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple


_MOCK_RE = re.compile(r"\[mock:([^\]]+)\]")


@dataclass
class UpstreamCallRecord:
    seq: int
    path: str
    model: str
    account: str
    mode: str
    request_key: str
    status: int
    started_at: float
    finished_at: float = 0.0
    cancelled: bool = False
    cancelled_at: Optional[float] = None
    emitted_content: bool = False
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    cached_tokens: int = 0
    total_tokens: int = 0
    credit: float = 0.0
    msgs_sha: str = ""
    without_system_sha: str = ""


def _parse_mode(body: Dict[str, Any], headers: Dict[str, str]) -> Tuple[str, Dict[str, str]]:
    raw_hdr = headers.get("x-mock-mode", "").strip()
    raw_msg = ""
    msgs = body.get("messages")
    if isinstance(msgs, list):
        for m in reversed(msgs):
            if not isinstance(m, dict):
                continue
            content = m.get("content")
            if isinstance(content, str):
                match = _MOCK_RE.search(content)
                if match:
                    raw_msg = match.group(1)
                    break
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        match = _MOCK_RE.search(part["text"])
                        if match:
                            raw_msg = match.group(1)
                            break
                if raw_msg:
                    break
    spec = raw_hdr or raw_msg or "short"
    parts = [p.strip() for p in spec.split(":") if p.strip()]
    mode = parts[0].lower() if parts else "short"
    params: Dict[str, str] = {}
    for item in parts[1:]:
        for kv in item.split(","):
            if "=" in kv:
                k, v = kv.split("=", 1)
                params[k.strip().lower()] = v.strip()
    return mode, params


def _fingerprint(messages):
    encoded = json.dumps(messages, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:12]


def _deterministic_usage(seed: int, seq: int, model: str, body: Dict[str, Any],
                         out_text: str, reason_text: str = "") -> Dict[str, Any]:
    h = hashlib.sha256(f"{seed}:{model}:{json.dumps(body.get('messages') or [], sort_keys=True, ensure_ascii=False)}".encode("utf-8")).digest()
    rng = random.Random(int.from_bytes(h[:8], "big"))
    prompt_tokens = 32 + (rng.randint(1, 64))
    cached_tokens = 8 if prompt_tokens >= 40 else 0
    completion_tokens = max(4, len(out_text) // 4 + len(reason_text) // 4)
    reasoning_tokens = max(0, len(reason_text) // 4)
    return {
        "credit": (prompt_tokens + 2 * completion_tokens) / 10000,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "completion_tokens_details": {"reasoning_tokens": reasoning_tokens},
        "prompt_tokens_details": {"cached_tokens": cached_tokens},
    }


def _sse_data(payload: Any, crlf: bool = False) -> bytes:
    sep = "\r\n" if crlf else "\n"
    if isinstance(payload, str):
        return f"data: {payload}{sep}{sep}".encode("utf-8")
    raw = json.dumps(payload, ensure_ascii=False)
    return f"data: {raw}{sep}{sep}".encode("utf-8")


class MockUpstreamState:
    def __init__(self, seed: int = 260):
        self.seed = int(seed)
        self._lock = threading.Lock()
        self._seq = 0
        self.calls: List[UpstreamCallRecord] = []
        self._fault_seen: Dict[str, int] = {}

    def reset(self):
        with self._lock:
            self._seq = 0
            self.calls.clear()
            self._fault_seen.clear()

    def next_seq(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def record_call(self, rec: UpstreamCallRecord):
        with self._lock:
            self.calls.append(rec)

    def fault_attempt(self, fault_key: str) -> int:
        with self._lock:
            n = self._fault_seen.get(fault_key, 0) + 1
            self._fault_seen[fault_key] = n
            return n

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            rows = []
            for c in self.calls:
                rows.append({
                    "seq": c.seq,
                    "path": c.path,
                    "model": c.model,
                    "account": c.account,
                    "msgs_sha": c.msgs_sha,
                    "without_system_sha": c.without_system_sha,
                    "credit": c.credit,
                    "mode": c.mode,
                    "request_key": c.request_key,
                    "status": c.status,
                    "started_at": c.started_at,
                    "finished_at": c.finished_at,
                    "cancelled": c.cancelled,
                    "cancelled_at": c.cancelled_at,
                    "emitted_content": c.emitted_content,
                    "prompt_tokens": c.prompt_tokens,
                    "completion_tokens": c.completion_tokens,
                    "reasoning_tokens": c.reasoning_tokens,
                    "cached_tokens": c.cached_tokens,
                    "total_tokens": c.total_tokens,
                })
            return {"seed": self.seed, "total_calls": len(rows), "calls": rows}


class MockUpstreamServer:
    """Asyncio mock upstream running inside a dedicated daemon thread."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0, seed: int = 260):
        self.host = host
        self.requested_port = int(port)
        self.port = 0
        self.state = MockUpstreamState(seed=seed)
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._server: Optional[asyncio.base_events.Server] = None
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._stop_fut: Optional[asyncio.Future] = None
        self._start_err: Optional[BaseException] = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._ready.clear()
        self._thread = threading.Thread(target=self._run_loop, name="mock-upstream", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=10.0)
        if self._start_err is not None:
            raise self._start_err

    def stop(self):
        if self._loop and self._stop_fut and not self._stop_fut.done():
            self._loop.call_soon_threadsafe(self._stop_fut.set_result, None)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5.0)
        self._thread = None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_exc):
        self.stop()

    def _run_loop(self):
        loop = asyncio.new_event_loop()
        # CPython asyncio on Windows before 3.13 may coalesce timers up to
        # 15.625ms early. With concurrent I/O, a scheduled 5ms frame can then
        # be emitted immediately. Only tune this isolated mock loop, never
        # the gateway, process-wide timer resolution or client event loop.
        if time.get_clock_info("monotonic").resolution > 0.001:
            loop.time = time.perf_counter
            loop._clock_resolution = time.get_clock_info("perf_counter").resolution
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._serve(loop))
        except BaseException as exc:
            self._start_err = exc
            self._ready.set()
        finally:
            loop.close()

    async def _serve(self, loop: asyncio.AbstractEventLoop):
        self._stop_fut = loop.create_future()
        self._server = await asyncio.start_server(
            self._handle_conn, self.host, self.requested_port, backlog=1024
        )
        sock = self._server.sockets[0]
        self.port = int(sock.getsockname()[1])
        self._ready.set()
        try:
            await self._stop_fut
        finally:
            self._server.close()
            await self._server.wait_closed()

    async def _read_http_request(
        self, reader: asyncio.StreamReader
    ) -> Optional[Tuple[str, str, Dict[str, str], bytes]]:
        raw_head = bytearray()
        while True:
            try:
                line = await asyncio.wait_for(reader.readline(), timeout=30.0)
            except (asyncio.TimeoutError, ConnectionError, OSError):
                return None
            if not line:
                return None
            raw_head.extend(line)
            if line in (b"\r\n", b"\n"):
                break
            if len(raw_head) > 1 << 20:
                return None
        lines = raw_head.decode("latin1").splitlines()
        if not lines:
            return None
        req_parts = lines[0].split(" ")
        if len(req_parts) < 2:
            return None
        method, path = req_parts[0].upper(), req_parts[1]
        headers: Dict[str, str] = {}
        for hline in lines[1:]:
            if ":" in hline:
                k, v = hline.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        body = b""
        if "transfer-encoding" in headers and "chunked" in headers["transfer-encoding"].lower():
            chunks = bytearray()
            while True:
                sz_line = await reader.readline()
                if not sz_line:
                    break
                sz = int(sz_line.strip().split(b";", 1)[0], 16)
                if sz == 0:
                    await reader.readline()
                    break
                chunks.extend(await reader.readexactly(sz))
                await reader.readexactly(2)
            body = bytes(chunks)
        elif "content-length" in headers:
            clen = max(0, int(headers["content-length"]))
            if clen > 0:
                body = await reader.readexactly(clen)
        if headers.get("content-encoding", "").lower() == "gzip" and body:
            body = gzip.decompress(body)
        return method, path, headers, body

    async def _write_http_json(
        self, writer: asyncio.StreamWriter, status: int, reason: str, obj: Any
    ):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        head = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: application/json; charset=utf-8\r\n"
            f"Content-Length: {len(raw)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(head + raw)
        await writer.drain()

    async def _handle_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            while True:
                parsed = await self._read_http_request(reader)
                if parsed is None:
                    break
                method, path, headers, raw_body = parsed
                path_clean = path.split("?", 1)[0]
                if path_clean == "/__mock/truth":
                    await self._write_http_json(writer, 200, "OK", self.state.snapshot())
                    break
                if path_clean == "/__mock/reset":
                    self.state.reset()
                    await self._write_http_json(writer, 200, "OK", {"ok": True})
                    break
                if path_clean == "/v3/config":
                    await self._write_http_json(writer, 200, "OK", {"data": {"models": []}})
                    break
                if path_clean == "/v2/billing/meter/get-user-resource":
                    await self._write_http_json(writer, 200, "OK", {
                        "code": 0, "data": {"package_list": []}
                    })
                    break
                if path_clean == "/v2/plugin/auth/token/refresh":
                    await self._write_http_json(writer, 200, "OK", {
                        "code": 0,
                        "data": {"accessToken": "mock-refreshed-token", "refreshToken": "mock-rt"},
                    })
                    break

                try:
                    body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
                except Exception:
                    body = {}
                if not isinstance(body, dict):
                    body = {}

                mode, params = _parse_mode(body, headers)
                model = str(body.get("model") or "deepseek-v4.1-flash")
                account = headers.get("x-user-id", "mock-acct")
                req_key = headers.get("x-conversation-request-id") or headers.get("x-mock-key") or f"{mode}:{model}:{account}"
                seq = self.state.next_seq()
                started = time.perf_counter()
                messages = body.get("messages") or []
                # Responses and Messages record the converted chat before system injection.
                stripped = messages[1:] if messages and messages[0].get("role") == "system" else messages
                rec = UpstreamCallRecord(
                    seq=seq,
                    path=path_clean,
                    model=model,
                    account=account,
                    mode=mode,
                    request_key=req_key,
                    msgs_sha=_fingerprint(messages),
                    without_system_sha=_fingerprint(stripped),
                    status=200,
                    started_at=started,
                )

                try:
                    await self._dispatch_chat(reader, writer, body, headers, mode, params, rec)
                finally:
                    if rec.finished_at == 0.0:
                        rec.finished_at = time.perf_counter()
                    self.state.record_call(rec)
                break
        except (ConnectionError, OSError, asyncio.IncompleteReadError):
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def _watch_disconnect(self, reader: asyncio.StreamReader, disconnected: asyncio.Event):
        try:
            while not disconnected.is_set():
                data = await reader.read(1)
                if not data:
                    disconnected.set()
                    break
        except (ConnectionError, OSError):
            disconnected.set()

    async def _dispatch_chat(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        body: Dict[str, Any],
        headers: Dict[str, str],
        mode: str,
        params: Dict[str, str],
        rec: UpstreamCallRecord,
    ):
        model = rec.model
        fault_tag = params.get("tag") or f"{mode}:{body.get('model')}:{headers.get('x-mock-tag', '')}"

        if mode == "fail_400":
            rec.status = 400
            await self._write_http_json(writer, 400, "Bad Request", {
                "code": 400, "message": "private-upstream-detail",
            })
            return

        if mode == "fail_429_once":
            if self.state.fault_attempt("429:" + fault_tag) == 1:
                rec.status = 429
                await self._write_http_json(writer, 429, "Too Many Requests", {
                    "code": 14002, "message": "rate limit soft", "reset_after": 1,
                })
                return
            mode = "short"

        if mode == "fail_500_once":
            if self.state.fault_attempt("500:" + fault_tag) == 1:
                rec.status = 500
                await self._write_http_json(writer, 500, "Internal Server Error", {
                    "code": 500, "message": "mock transient 500",
                })
                return
            mode = "short"

        if mode == "body_hang_once":
            if self.state.fault_attempt("hang:" + fault_tag) == 1:
                writer.write(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/event-stream; charset=utf-8\r\n"
                    b"Cache-Control: no-cache\r\n"
                    b"Connection: close\r\n\r\n"
                    b": keepalive\n\n"
                )
                await writer.drain()
                hang_s = float(params.get("seconds", "6.0"))
                await asyncio.sleep(hang_s)
                return
            mode = "short"

        # Normal SSE response header
        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/event-stream; charset=utf-8\r\n"
            b"Cache-Control: no-cache\r\n"
            b"Connection: close\r\n\r\n"
        )
        await writer.drain()

        if mode == "hang_until_cancel":
            writer.write(b": waiting\n\n")
            await writer.drain()
            disconnected = asyncio.Event()
            watcher = asyncio.create_task(self._watch_disconnect(reader, disconnected))
            try:
                await asyncio.wait_for(disconnected.wait(), timeout=float(params.get("max_s", "30.0")))
                rec.cancelled = True
                rec.cancelled_at = time.perf_counter()
            except asyncio.TimeoutError:
                pass
            finally:
                watcher.cancel()
            return

        if mode == "sse_error":
            if params.get("after_text") == "1":
                writer.write(_sse_data({
                    "id": f"up-{rec.seq}", "object": "chat.completion.chunk", "model": model,
                    "choices": [{"index": 0, "delta": {"role": "assistant", "content": "before-error-"}}],
                }))
                rec.emitted_content = True
                await writer.drain()
            writer.write(_sse_data({"error": {"message": "upstream sse error", "code": 500}}))
            await writer.drain()
            rec.status = 500
            return

        if mode == "mid_abort":
            writer.write(_sse_data({
                "id": f"up-{rec.seq}", "object": "chat.completion.chunk", "model": model,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": "partial-chunk-"}}],
            }))
            rec.emitted_content = True
            await writer.drain()
            # Force abort socket immediately without finish/DONE
            transport = writer.transport
            if transport is not None:
                transport.abort()
            rec.status = 502
            return

        if mode == "long":
            duration_ms = int(params.get("duration_ms", "60000"))
            hb_ms = int(params.get("heartbeat_ms", "200"))
            first_txt = "long-stream-start-"
            writer.write(_sse_data({
                "id": f"up-{rec.seq}", "object": "chat.completion.chunk", "model": model,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": first_txt}}],
            }))
            rec.emitted_content = True
            await writer.drain()
            disconnected = asyncio.Event()
            watcher = asyncio.create_task(self._watch_disconnect(reader, disconnected))
            try:
                elapsed = 0
                while elapsed < duration_ms:
                    try:
                        await asyncio.wait_for(disconnected.wait(), timeout=hb_ms / 1000.0)
                        rec.cancelled = True
                        rec.cancelled_at = time.perf_counter()
                        return
                    except asyncio.TimeoutError:
                        elapsed += hb_ms
                        writer.write(b": heartbeat\n\n")
                        await writer.drain()
                tail_txt = "long-stream-end"
                usage = _deterministic_usage(self.state.seed, rec.seq, model, body, first_txt + tail_txt)
                await self._finish_sse(writer, rec, model, tail_txt, usage)
            finally:
                watcher.cancel()
            return

        if mode == "tools":
            # Interleaved multi-tool calls + fragmented JSON + CRLF + UTF-8 + comment + empty delta
            writer.write(b": pre-comment\r\n\r\n")
            writer.write(_sse_data({"id": f"up-{rec.seq}", "object": "chat.completion.chunk", "model": model, "choices": [{"index": 0, "delta": {}}]}, crlf=True))
            txt1 = "你好"
            txt2 = "世界😀 "
            # Split multi-byte UTF-8 JSON across two TCP writes!
            raw_utf8 = _sse_data({
                "id": f"up-{rec.seq}", "object": "chat.completion.chunk", "model": model,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": txt1 + txt2}}],
            }, crlf=True)
            mid = raw_utf8.index(txt1.encode("utf-8")) + 1
            writer.write(raw_utf8[:mid])
            await writer.drain()
            writer.write(raw_utf8[mid:])
            rec.emitted_content = True
            await writer.drain()

            tool_deltas = [
                [{"index": 0, "id": "call_mock_0", "type": "function", "function": {"name": "get_weather", "arguments": '{"ci'}}],
                [{"index": 1, "id": "call_mock_1", "type": "function", "function": {"name": "get_time", "arguments": '{"tz"'}}],
                [{"index": 0, "function": {"arguments": 'ty":"上海"}'}}],
                [{"index": 1, "function": {"arguments": ':"Asia/Shanghai"}'}}],
            ]
            for td in tool_deltas:
                writer.write(_sse_data({
                    "id": f"up-{rec.seq}", "object": "chat.completion.chunk", "model": model,
                    "choices": [{"index": 0, "delta": {"tool_calls": td}}],
                }, crlf=True))
                await writer.drain()

            usage = _deterministic_usage(self.state.seed, rec.seq, model, body, txt1 + txt2 + '{"city":"上海"}{"tz":"Asia/Shanghai"}')
            rec.credit = usage["credit"]
            rec.prompt_tokens = usage["prompt_tokens"]
            rec.completion_tokens = usage["completion_tokens"]
            rec.reasoning_tokens = usage["completion_tokens_details"]["reasoning_tokens"]
            rec.cached_tokens = usage["prompt_tokens_details"]["cached_tokens"]
            rec.total_tokens = usage["total_tokens"]
            writer.write(_sse_data({
                "id": f"up-{rec.seq}", "object": "chat.completion.chunk", "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                "usage": usage,
            }, crlf=True))
            writer.write(_sse_data("[DONE]", crlf=True))
            await writer.drain()
            return

        if mode == "reasoning":
            r_text = "step-1 think "
            c_text = "final answer."
            writer.write(_sse_data({
                "id": f"up-{rec.seq}", "object": "chat.completion.chunk", "model": model,
                "choices": [{"index": 0, "delta": {"role": "assistant", "reasoning_content": r_text}}],
            }))
            await writer.drain()
            writer.write(_sse_data({
                "id": f"up-{rec.seq}", "object": "chat.completion.chunk", "model": model,
                "choices": [{"index": 0, "delta": {"content": c_text}}],
            }))
            rec.emitted_content = True
            usage = _deterministic_usage(self.state.seed, rec.seq, model, body, c_text, r_text)
            await self._finish_sse(writer, rec, model, "", usage, emit_empty_delta=False)
            return

        if mode == "sse":
            ttft_ms = int(params.get("ttft_ms", "100"))
            interval_ms = int(params.get("interval_ms", "50"))
            frames = int(params.get("frames", "100"))
            frame_bytes = int(params.get("bytes", "256"))
            pad_len = max(8, frame_bytes - 140)
            chunk_str = ("S" * pad_len)[:pad_len]
            # Pace against one monotonic timeline. Relative sleeps compound
            # Windows timer rounding on every frame (about 6.2s for 5.05s).
            first = time.perf_counter() + max(0, ttft_ms) / 1000.0
            parts = []
            for i in range(frames):
                due = first + i * max(0, interval_ms) / 1000.0
                while (remaining := due - time.perf_counter()) > 0:
                    await asyncio.sleep(remaining)
                writer.write(_sse_data({
                    "id": f"up-{rec.seq}", "object": "chat.completion.chunk", "model": model,
                    "choices": [{"index": 0, "delta": {"content": chunk_str}}],
                }))
                rec.emitted_content = True
                parts.append(chunk_str)
                await writer.drain()
            usage = _deterministic_usage(self.state.seed, rec.seq, model, body, "".join(parts))
            await self._finish_sse(writer, rec, model, "", usage, emit_empty_delta=False)
            return

        # Default "short" (or missing_usage / no_done)
        delay_ms = int(params.get("delay_ms", "20"))
        size_b = int(params.get("bytes", "4096"))
        if delay_ms > 0:
            await asyncio.sleep(delay_ms / 1000.0)
        text = params.get("text") or ("ok-mock-" + ("x" * max(16, min(size_b, 8192) - 8)))
        usage = None if mode == "missing_usage" else _deterministic_usage(self.state.seed, rec.seq, model, body, text)
        await self._finish_sse(
            writer, rec, model, text, usage,
            send_done=(mode != "no_done"),
        )

    async def _finish_sse(
        self,
        writer: asyncio.StreamWriter,
        rec: UpstreamCallRecord,
        model: str,
        text: str,
        usage: Optional[Dict[str, Any]],
        emit_empty_delta: bool = True,
        send_done: bool = True,
    ):
        if text:
            writer.write(_sse_data({
                "id": f"up-{rec.seq}", "object": "chat.completion.chunk", "model": model,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}}],
            }))
            rec.emitted_content = True
        elif emit_empty_delta:
            writer.write(_sse_data({
                "id": f"up-{rec.seq}", "object": "chat.completion.chunk", "model": model,
                "choices": [{"index": 0, "delta": {}}],
            }))
        fin: Dict[str, Any] = {
            "id": f"up-{rec.seq}", "object": "chat.completion.chunk", "model": model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }
        if usage is not None:
            fin["usage"] = usage
            rec.credit = usage["credit"]
            rec.prompt_tokens = int(usage.get("prompt_tokens") or 0)
            rec.completion_tokens = int(usage.get("completion_tokens") or 0)
            rec.reasoning_tokens = int((usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)
            rec.cached_tokens = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
            rec.total_tokens = int(usage.get("total_tokens") or 0)
        writer.write(_sse_data(fin))
        if send_done:
            writer.write(_sse_data("[DONE]"))
        await writer.drain()


def main():
    ap = argparse.ArgumentParser(description="Run deterministic mock WorkBuddy upstream server")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--seed", type=int, default=260)
    args = ap.parse_args()
    srv = MockUpstreamServer(host=args.host, port=args.port, seed=args.seed)
    srv.start()
    print(json.dumps({"url": srv.base_url, "port": srv.port, "seed": args.seed}), flush=True)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, lambda *_a: stop.set())
        except Exception:
            pass
    try:
        while not stop.is_set():
            stop.wait(0.5)
    finally:
        srv.stop()


if __name__ == "__main__":
    main()
