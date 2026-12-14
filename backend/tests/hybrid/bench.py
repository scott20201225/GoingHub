# -*- coding: utf-8 -*-
"""High-concurrency A/B benchmark harness (asyncio driver + process-tree telemetry).

Measures throughput, TTFT (excluding headers/heartbeats/empty deltas), total
latency P50/P95/P99, error rate, peak/median full process-tree RSS, CPU seconds
per 1k requests, and SQLite WAL size across baseline / python / go.

Run with: python tests/hybrid/bench.py --help
"""
import argparse
from collections import Counter
from contextlib import closing
import re
import asyncio
import csv
import json
import math
import os
import random
import statistics
import sys
import tempfile
import threading
import time
from typing import List, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from _harness import (  # noqa: E402
    BACKEND,
    app_dir,
    GatewayProcess,
    build_synthetic_env,
    gateway_binary_path,
    sample_process_tree,
)
from mock_upstream import MockUpstreamServer, MockUpstreamState  # noqa: E402


def _percentile(sorted_vals: List[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    k = (len(sorted_vals) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return float(sorted_vals[int(k)])
    return float(sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f))



CHAT = "/v1/chat/completions"
PANEL = "/panel/status"
CONFIG = "/v3/config"
LIMIT = 1024 * 1024


def _require(condition):
    if not condition:
        raise ValueError("invalid benchmark response")


class _Connection:
    """One sequential connection per worker. Never replay a failed POST."""
    reader = writer = None
    reused = 0

    def close(self):
        if self.writer:
            self.writer.close()
        self.reader = self.writer = None

    async def send(self, host, port, data):
        _require(host == "127.0.0.1")
        if not self.reader or self.reader.at_eof() or self.writer.is_closing():
            self.close()
            self.reader, self.writer = await asyncio.open_connection(host, port)
        else:
            self.reused += 1
        self.writer.write(data)
        await self.writer.drain()


async def _headers(reader):
    headers = {}
    for _ in range(100):
        line = await reader.readline()
        if line == b"\r\n":
            return headers
        name, sep, value = line.decode("latin1").partition(":")
        _require(sep and name and name == name.strip() and line.endswith(b"\r\n"))
        key = name.lower()
        if key in ("content-length", "transfer-encoding", "content-type"):
            _require(key not in headers)
        headers[key] = (headers.get(key, "") + "," + value.strip().lower()).lstrip(",")
    raise ValueError("too many headers")


async def _body(reader, encoding, length):
    # Stream even large HTTP chunks so TTFT measures arrival of the first event.
    size = 0
    while True:
        if encoding:
            line = await reader.readline()
            token = line.split(b";", 1)[0].rstrip(b"\r\n")
            _require(line.endswith(b"\r\n") and re.fullmatch(rb"[0-9a-fA-F]+", token))
            length = int(token, 16)
            if length == 0:
                trailers = await _headers(reader)
                _require(not {"content-length", "transfer-encoding", "error"} & trailers.keys())
                return
        while length is None or length:
            part = await reader.read(min(length or 8192, 8192))
            if not part:
                _require(length is None)
                return
            size += len(part)
            _require(size <= LIMIT)
            yield part
            if length is not None:
                length -= len(part)
        if not encoding:
            return
        _require(await reader.readexactly(2) == b"\r\n")


def _document(raw):
    obj = json.loads(raw)
    _require(isinstance(obj, dict) and "error" not in obj and obj.get("type") != "error")
    return obj


def _valid_usage(usage):
    if not isinstance(usage, dict):
        return False
    p, c, total = (usage.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens"))
    return all(type(n) is int and n > 0 for n in (p, c, total)) and p + c == total


def _choice(obj):
    choices = obj.get("choices")
    _require(isinstance(choices, list) and len(choices) == 1)
    ch = choices[0]
    _require(isinstance(ch, dict) and "error" not in ch and ch.get("index", 0) == 0)
    return ch


class _Stream:
    """Validate the text-only Chat workload across arbitrary TCP/HTTP splits."""

    def __init__(self):
        self.pending = b""
        self.data = []
        self.text = []
        self.finished = self.done = self.usage = False

    def feed(self, part):
        lines = (self.pending + part).split(b"\n")
        self.pending = lines.pop()
        for raw in lines:
            line = raw.decode("utf-8").removesuffix("\r")
            if line.startswith(":"):
                continue
            if line:
                field, _, value = line.partition(":")
                _require(field in ("event", "data", "id", "retry"))
                if field == "event":
                    _require(value.strip() in ("message", "ping"))
                if field == "data":
                    _require(not self.done)
                    self.data.append(value.lstrip())
            elif self.data:
                payload = "\n".join(self.data)
                self.data.clear()
                if payload == "[DONE]":
                    _require(self.finished)
                    self.done = True
                    continue
                obj = _document(payload)
                if self.finished:
                    # WorkBuddy emits an empty choice on its trailing usage
                    # frame for strict clients. OpenAI uses choices=[].
                    _require(obj.get("usage") is not None)
                    if obj.get("choices") != []:
                        ch = _choice(obj)
                        _require(ch.get("delta") == {} and ch.get("finish_reason") is None)
                else:
                    ch = _choice(obj)
                    delta = ch.get("delta")
                    _require(isinstance(delta, dict) and "error" not in delta and not delta.get("tool_calls"))
                    value = delta.get("content")
                    _require(value is None or isinstance(value, str))
                    if value:
                        self.text.append(value)
                    if ch.get("finish_reason") is not None:
                        _require(ch["finish_reason"] == "stop")
                        self.finished = True
                if obj.get("usage") is not None:
                    _require(self.finished and not self.usage and _valid_usage(obj["usage"]))
                    self.usage = True


async def _one_request(host: str, port: int, path: str, body_bytes: bytes,
                       api_key: Optional[str], stream: bool, timeout: float = 30.0,
                       *, connection=None, expected=None, behavior="normal"
                       ) -> Tuple[bool, int, Optional[float], float]:
    t0 = time.perf_counter()
    conn = connection or _Connection()
    status, ttft, reusable = 0, None, False

    async def exchange():
        nonlocal status, ttft, reusable
        method = "GET" if path in (PANEL, CONFIG) else "POST"
        headers = [f"{method} {path} HTTP/1.1", f"Host: {host}:{port}",
                   "Content-Type: application/json", f"Content-Length: {len(body_bytes)}",
                   "Connection: keep-alive" if connection else "Connection: close"]
        if api_key and method == "POST":
            headers.append(f"Authorization: Bearer {api_key}")
        await conn.send(host, port, ("\r\n".join(headers) + "\r\n\r\n").encode("ascii") + body_bytes)
        reader = conn.reader
        line = await reader.readline()
        version, code, *_ = line.split()
        _require(version in (b"HTTP/1.0", b"HTTP/1.1") and line.endswith(b"\r\n"))
        status = int(code)
        _require(code == b"200")
        h = await _headers(reader)
        encoding, length = h.get("transfer-encoding"), h.get("content-length")
        _require(encoding in (None, "chunked") and not (encoding and length is not None))
        if length is not None:
            _require(re.fullmatch("[0-9]+", length))
            length = int(length)
        mime = h.get("content-type", "").split(";")[0].strip()
        _require(mime == ("text/event-stream" if stream else "application/json"))
        raw = bytearray()
        events = _Stream()
        async for part in _body(reader, encoding, length):
            if stream:
                events.feed(part)
                if ttft is None and events.text:
                    ttft = (time.perf_counter() - t0) * 1000
                    if behavior == "disconnect":
                        _require(not events.finished and "".join(events.text) == "long-stream-start-")
                        return False
                if behavior == "slow":
                    await asyncio.sleep(0.25)
            else:
                raw.extend(part)
        if stream:
            _require(events.done and not events.pending and not events.data)
            _require(expected is None or events.usage)
            text = "".join(events.text)
        else:
            obj = _document(raw.decode("utf-8"))
            if path == PANEL:
                _require(isinstance(obj.get("authenticated"), bool) and "settings_parse_error" not in obj)
            elif path == CONFIG:
                _require(isinstance(obj.get("data", {}).get("models"), list))
            else:
                ch = _choice(obj)
                _require(ch.get("finish_reason") == "stop")
                msg = ch["message"]
                _require(msg.get("role") == "assistant" and "error" not in msg)
                text = msg["content"]
                _require(expected is None or _valid_usage(obj.get("usage")))
                ttft = (time.perf_counter() - t0) * 1000
        if method == "POST":
            _require(isinstance(text, str) and text.strip() and (expected is None or text == expected))
        tokens = {v.strip() for v in h.get("connection", "").split(",")}
        reusable = (connection is not None and (encoding or length is not None)
                    and "close" not in tokens and (version == b"HTTP/1.1" or "keep-alive" in tokens))
        return True

    try:
        ok = await asyncio.wait_for(exchange(), timeout)
    except (OSError, EOFError, asyncio.TimeoutError, ValueError, KeyError, TypeError, AttributeError):
        ok, ttft = False, None
    finally:
        if not reusable:
            conn.close()
    return ok, status, ttft, (time.perf_counter() - t0) * 1000


class _Truth(MockUpstreamState):
    """Keep bounded counters instead of retaining every prompt record during soak."""

    def __init__(self, seed):
        super().__init__(seed=seed)
        self.modes = Counter()
        self.minimum_ms = {}
        self.cancelled = self.invalid = 0

    def record_call(self, rec):
        with self._lock:
            self.modes[rec.mode] += 1
            if rec.cancelled and rec.mode == "long":
                self.cancelled += 1
            elif rec.status != 200 or not rec.emitted_content or rec.total_tokens <= 0:
                self.invalid += 1
            else:
                elapsed = (rec.finished_at - rec.started_at) * 1000
                self.minimum_ms[rec.mode] = min(self.minimum_ms.get(rec.mode, elapsed), elapsed)

    def take(self):
        with self._lock:
            result = dict(self.modes), self.cancelled, self.invalid, self.minimum_ms
            self.minimum_ms = {}
            self.modes.clear()
            self.cancelled = self.invalid = 0
            return result


def _workloads(preset):
    quick = preset == "quick"
    frames, first, interval = (20, 25, 5) if quick else (100, 100, 50)
    duration = 1500 if quick else 60000

    def payload(spec, stream):
        obj = {"model": "deepseek-v4.1-flash", "stream": stream,
               "messages": [{"role": "user", "content": f"[mock:{spec}] "}]}
        if stream:
            obj["stream_options"] = {"include_usage": True}
        else:
            obj["messages"][0]["content"] += "A" * (1024 - len(json.dumps(obj)))
        return json.dumps(obj).encode()

    return {
        "short": (payload("short:delay_ms=20,bytes=4096", False), "ok-mock-" + "x" * 4088, 20),
        "sse": (payload(f"sse:ttft_ms={first},interval_ms={interval},frames={frames},bytes=256", True),
                "S" * (116 * frames), first + interval * (frames - 1)),
        "long": (payload(f"long:duration_ms={duration},heartbeat_ms=200", True),
                 "long-stream-start-long-stream-end", duration),
        "panel": (b"", None, 0),
    }


def _schedule(profile, seed):
    rng = random.Random(seed)
    while True:
        if profile == "mixed":
            batch = [("sse", "normal")] * 7 + [("short", "normal")] * 2 + [("panel", "normal")]
        elif profile == "long":
            batch = [("long", "normal")] * 8 + [("long", "slow"), ("long", "disconnect")]
        else:
            yield profile, "normal"
            continue
        rng.shuffle(batch)
        yield from batch


async def _drive_load(host, port, concurrency, duration_s, profile, api_key, seed,
                      preset="quick", keepalive=True, *, direct=False):
    workloads = _workloads(preset)
    schedule = _schedule(profile, seed)
    attempts, outcomes, failures = Counter(), Counter(), Counter()
    samples = {"ttft": [], "total": [], "panel": []}
    counts = Counter()
    rng = random.Random(seed)
    active = peak = reused = 0
    start = time.perf_counter()
    deadline = start + duration_s

    def sample(key, value):
        # Uniform reservoir keeps long runs bounded.
        values = samples[key]
        counts[key] += 1
        if len(values) < 100000:
            values.append(value)
        else:
            index = rng.randrange(counts[key])
            if index < len(values):
                values[index] = value

    async def worker():
        nonlocal active, peak, reused
        with closing(_Connection()) as conn:
            while time.perf_counter() < deadline:
                mode, behavior = next(schedule)
                body, expected, min_ms = workloads[mode]
                path = (CONFIG if direct else PANEL) if mode == "panel" else CHAT
                stream = mode in ("sse", "long") or (direct and mode == "short")
                attempts[mode] += 1
                active += 1
                peak = max(peak, active)
                ok, status, ttft, total = await _one_request(
                    host, port, path, body, api_key, stream, timeout=100 if mode == "long" else 30,
                    connection=conn if keepalive else None, expected=expected, behavior=behavior)
                active -= 1
                late = time.perf_counter() > deadline
                if behavior == "disconnect" and not ok and status == 200 and ttft is not None:
                    outcome = "disconnects"
                elif ok and behavior != "disconnect" and total + 1 >= min_ms:
                    outcome = "ok"
                    sample("total", total)
                    if mode == "panel":
                        sample("panel", total)
                    elif ttft is not None:
                        sample("ttft", ttft)
                else:
                    outcome = "errors"
                    failures[str(status)] += 1
                outcomes[outcome] += 1
                if late:
                    outcomes["late_" + outcome] += 1
            reused += conn.reused

    await asyncio.gather(*(worker() for _ in range(concurrency)))
    wall = time.perf_counter() - start
    ok, errors = outcomes["ok"], outcomes["errors"]
    late = sum(outcomes["late_" + k] for k in ("ok", "errors", "disconnects"))
    metrics = {
        "attempts": sum(attempts.values()), "modes": dict(attempts),
        "ok": ok, "errors": errors, "failures_by_status": dict(failures),
        "disconnects": outcomes["disconnects"], "error_rate": errors / max(1, ok + errors),
        "window_s": duration_s, "wall_s": wall, "drain_s": max(0, wall - duration_s),
        "in_flight_at_deadline": late, "peak_in_flight": peak, "in_flight_end": active,
        "late_ok": outcomes["late_ok"], "late_errors": outcomes["late_errors"],
        "rps": ok / wall if wall else 0, "window_rps": (ok - outcomes["late_ok"]) / duration_s,
        "keepalive": keepalive, "reused_connections": reused,
    }
    for key, values in samples.items():
        values.sort()
        metrics[key + "_samples"] = len(values)
        for pct in (50, 95, 99):
            metrics[f"{key}_p{pct}_ms"] = round(_percentile(values, pct), 2)
    return metrics


def _phase(upstream, host, port, concurrency, seconds, profile, seed, preset, keepalive, direct=False):
    row = asyncio.run(_drive_load(host, port, concurrency, seconds, profile,
                                  None if direct else "wb-test-key-01", seed, preset, keepalive,
                                  direct=direct))
    expected = {k: n for k, n in row["modes"].items() if k != "panel"}
    # The client can finish before the mock's disconnect watcher runs.
    until = time.perf_counter() + 2
    while row["disconnects"] and upstream.state.cancelled < row["disconnects"] and time.perf_counter() < until:
        time.sleep(0.01)
    actual, cancelled, invalid, minimum = upstream.state.take()
    workloads = _workloads(preset)
    # A slow gateway can hide an early mock timer from end-to-end latency.
    timing_ok = all(minimum.get(mode, 0) + 1 >= workloads[mode][2]
                    for mode, count in expected.items() if mode != "long" or count > cancelled)
    row.update(mock_modes=actual, mock_cancelled=cancelled, mock_invalid=invalid,
               mock_min_ms={mode: round(ms, 3) for mode, ms in minimum.items()}, mock_timing_valid=timing_ok)
    row["mock_valid"] = bool(expected and expected == actual and timing_ok and not invalid
                             and cancelled == row["disconnects"])
    row["status"] = "passed" if row["mock_valid"] and row["ok"] and not row["errors"] else "failed"
    return row


def _mock(seed):
    server = MockUpstreamServer(seed=seed)
    server.state = _Truth(seed)
    return server


def _run_one_cell(engine, concurrency, warmup_s, measure_s, profile, seed,
                  baseline_dir=None, preset="quick", keepalive=True):
    row = dict(engine=engine, concurrency=concurrency, profile=profile, preset=preset, seed=seed)
    if engine == "go" and not os.path.isfile(gateway_binary_path()):
        return dict(row, status="blocked", error="missing wb-gateway binary")
    if engine == "baseline":
        source = app_dir(baseline_dir) if baseline_dir else None
        if not source or not os.path.isfile(os.path.join(source, "wb_proxy.py")) or os.path.samefile(source, BACKEND):
            return dict(row, status="blocked", error="independent --baseline-dir required")
    repo_dir = baseline_dir if engine == "baseline" else ROOT
    gw_engine = "python" if engine in ("baseline", "python") else "go"
    routes = ["chat"] if engine == "go" else []
    args = ["--gateway-engine", "go"] if gw_engine == "go" else []
    if routes:
        args.extend(["--gateway-native-routes", ",".join(routes)])

    with _mock(seed) as upstream, tempfile.TemporaryDirectory(prefix=f"wb-bench-{engine}-") as tmp:
        acc_dir, usage_dir, env = build_synthetic_env(
            tmp, upstream.base_url, gateway_engine=gw_engine, native_routes=routes,
            body_timeout=100 if profile == "long" else 30)
        env["WB_MAX_CONCURRENT_CHAT"] = str(max(256, concurrency + 64))
        env["NO_PROXY"] = "127.0.0.1,localhost"
        gw = GatewayProcess(acc_dir, usage_dir, env, extra_args=args, repo_dir=repo_dir)
        try:
            gw.start()

            def phase(seconds):
                return _phase(upstream, gw.host, gw.port, concurrency, seconds, profile, seed, preset, keepalive)

            before = gw.hybrid_status()
            if warmup_s:
                warm = phase(warmup_s)
                after = gw.hybrid_status()
                _verify_hits(engine, before, after, warm)
                before = after
                if warm["status"] != "passed":
                    # Route verification may already have supplied a more specific
                    # error. Preserve it and all counters, including the stop rate.
                    row.update(warm)
                    row["phase"] = "warmup"
                    row.setdefault("error", "warmup failed")
                    return row
            row["phase"] = "measurement"
            snap0 = sample_process_tree(gw.proc.pid)
            samples = [snap0]
            origin = time.monotonic()
            sample_times = [0.0]
            telemetry_error = threading.Event()
            stop = threading.Event()

            def sampler():
                while not stop.wait(1):
                    try:
                        samples.append(sample_process_tree(gw.proc.pid))
                        sample_times.append(time.monotonic() - origin)
                    except Exception:
                        telemetry_error.set()
                        return

            thread = threading.Thread(target=sampler, daemon=True)
            thread.start()
            try:
                row.update(phase(measure_s))
            finally:
                stop.set()
                thread.join(timeout=2)
            snap1 = sample_process_tree(gw.proc.pid)
            _verify_hits(engine, before, gw.hybrid_status(), row)
            samples.append(snap1)
            rss = [s["rss_bytes"] for s in samples]
            if preset == "soak":
                sample_times.append(time.monotonic() - origin)
                if measure_s < 7200 or sample_times[-1] < measure_s:
                    row.update(status="failed", error="less than two hours of soak")
                else:
                    for key in ("rss_bytes", "handles", "threads"):
                        first = [s[key] for t, s in zip(sample_times, samples)
                                 if t < 3600 and key in s]
                        last = [s[key] for t, s in zip(sample_times, samples)
                                if measure_s - 3600 <= t < measure_s and key in s]
                        if not first or not last or min(first + last) <= 0:
                            row.update(status="failed", error="missing soak telemetry")
                            continue
                        a, b = statistics.median(first), statistics.median(last)
                        row["first_hour_" + key] = a
                        row["last_hour_" + key] = b
                        if key == "rss_bytes" and b > 1.10 * a:
                            row.update(status="failed", error="RSS growth above 10%")
                    # Keep a compact trend for reviewing thread and FD growth.
                    row["minute_samples"] = [
                        {k: snap.get(k) for k in ("rss_bytes", "handles", "threads")}
                        for snap in samples[::60]]
            if telemetry_error.is_set() or min(rss) <= 0:
                row.update(status="failed", error="invalid process telemetry")
            row["peak_handles"] = max(s["handles"] for s in samples)
            row["peak_threads"] = max((s["threads"] for s in samples if "threads" in s), default=None)
            cpu = max(0, snap1["cpu_seconds"] - snap0["cpu_seconds"])
            wal = os.path.join(usage_dir, "ledger.sqlite3-wal")
            row.update(peak_rss_mb=round(max(rss) / 2**20, 2),
                       median_rss_mb=round(statistics.median(rss) / 2**20, 2),
                       cpu_seconds=round(cpu, 3), procs=snap1["proc_count"],
                       cpu_per_1k_req_s=round(cpu * 1000 / row["ok"], 4) if row["ok"] else None,
                       wal_bytes=os.path.getsize(wal) if os.path.isfile(wal) else 0)
            if gw.proc.poll() is not None:
                row.update(status="failed", error="gateway exited")
            return row
        finally:
            gw.stop()


def _verify_direct_mock(concurrency, profile, seed, preset="quick", keepalive=True, seconds=2.0):
    with _mock(seed) as upstream:
        row = _phase(upstream, "127.0.0.1", upstream.port, concurrency, seconds, profile, seed,
                     preset, keepalive, direct=True)
        return dict(row, direct_mock_rps=row["rps"], direct_error_rate=row["error_rate"],
                    concurrency=concurrency, seed=seed, profile=profile, preset=preset)



def _verify_hits(engine, before, after, row):
    """Exclude startup, health checks, management traffic and previous phases."""
    active = "go" if engine in ("go") else "python"
    valid = before.get("active_engine") == after.get("active_engine") == active
    row["active_engine"] = after.get("active_engine")
    if active == "go":
        expected = sum(n for k, n in row["modes"].items() if k != "panel")
        row["expected_chat_hits"] = expected
        row["generation_match"] = (before.get("generation") is not None
                                   and before.get("generation") == after.get("generation"))
        valid &= expected > 0 and row["generation_match"]
        target = "native" if engine == "go" else "delegate"
        for kind in ("native", "delegate", "rejected"):
            start = (before.get("hits") or {}).get(kind, {}).get("chat")
            end = (after.get("hits") or {}).get(kind, {}).get("chat")
            if type(start) is not int or type(end) is not int or start < 0:
                valid = False
                continue
            row[kind + "_chat_hits"] = end - start
            valid &= end - start == (expected if kind == target else 0)
        for key in ("inflight", "in_flight", "queued", "pending_settlements", "draining", "unresolved", "blocked", "settlement_failures"):
            row[key] = after.get(key)
            valid &= not row[key]
    row["route_valid"] = valid
    if not valid:
        row.update(status="failed", error="runtime route verification failed")


def _exception_metadata(exc, phase):
    """Report the innermost harness location, never exception text, paths or locals."""
    fields = dict(status="failed", phase=phase, error=type(exc).__name__)
    tb = exc.__traceback__
    while tb is not None:
        code = tb.tb_frame.f_code
        if code.co_filename in (__file__, os.path.join(HERE, "_harness.py")):
            fields["error_site"] = f"{os.path.basename(code.co_filename)}:{code.co_name}:{tb.tb_lineno}"
        tb = tb.tb_next
    return fields


def _summarize(rows):
    result = []
    for engine, concurrency in dict.fromkeys((r["engine"], r["concurrency"]) for r in rows):
        group = [r for r in rows if (r["engine"], r["concurrency"]) == (engine, concurrency)]
        summary = dict(engine=engine, concurrency=concurrency, profile=group[0]["profile"],
                       preset=group[0]["preset"], rounds=len(group))
        bad = [r for r in group if r["status"] != "passed"]
        if bad:
            summary.update(status=bad[0]["status"], failed_rounds=len(bad),
                           error=bad[0].get("error", "invalid response or mock mismatch"))
            for key in ("phase", "error_site"):
                if key in bad[0]:
                    summary[key] = bad[0][key]
        else:
            summary.update(status="passed", max_error_rate=max(r["error_rate"] for r in group))
            for key in ("rps", "window_rps", "ttft_p95_ms", "total_p95_ms", "panel_p95_ms",
                        "peak_rss_mb", "cpu_per_1k_req_s"):
                name = "cpu_per_1k_s" if key == "cpu_per_1k_req_s" else key
                summary["median_" + name] = round(statistics.median(r[key] for r in group), 4)
        result.append(summary)
    return result


def _write(out, name, key, rows, checks):
    base = os.path.join(out, name)
    report = {"direct_check": checks[0] if checks else {}, "direct_checks": checks, key: rows}
    with open(base + ".json", "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    with open(base + ".csv", "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=sorted({k for r in rows for k in r}))
        writer.writeheader()
        for r in rows:
            writer.writerow({k: json.dumps(v, sort_keys=True) if isinstance(v, dict) else v for k, v in r.items()})
    return report


def main(argv=None):
    ap = argparse.ArgumentParser(description="Benchmark isolated hybrid gateway engines. "
                                 "RPS includes drain time. window_rps excludes late completions.")
    ap.add_argument("--engines", default="python", help="Comma-separated: baseline,python,go")
    ap.add_argument("--concurrency", default="10,50,100", help="Comma-separated concurrency levels")
    ap.add_argument("--warmup", type=float)
    ap.add_argument("--seconds", type=float)
    ap.add_argument("--repeat", type=int)
    ap.add_argument("--seed", type=int, default=260)
    presets = ("quick", "standard", "soak")
    ap.add_argument("--profile", default="sse", choices=("short", "sse", "long", "mixed") + presets,
                    help="Workload or preset alias (soak uses mixed)")
    ap.add_argument("--preset", choices=presets, help="quick (default), standard or soak timing")
    ap.add_argument("--no-keepalive", action="store_true", help="Force one connection per request")
    ap.add_argument("--out", required=True)
    ap.add_argument("--baseline-dir")
    args = ap.parse_args(argv)
    if args.profile in presets:
        if args.preset and args.preset != args.profile:
            ap.error("conflicting presets")
        args.preset = args.profile
        args.profile = "mixed" if args.preset == "soak" else "sse"
    preset = args.preset or "quick"
    warmup, seconds, repeat = {"quick": (5, 15, 3), "standard": (30, 120, 3),
                               "soak": (30, 86400, 1)}[preset]
    if preset == "standard" and args.profile == "long":
        seconds = 300
    warmup = args.warmup if args.warmup is not None else warmup
    seconds = args.seconds if args.seconds is not None else seconds
    repeat = args.repeat if args.repeat is not None else repeat
    engines = [e.strip() for e in args.engines.split(",")]
    if set(engines) - {"baseline", "python", "go"}:
        ap.error("unknown engine")
    try:
        levels = [int(s) for s in args.concurrency.split(",")]
    except ValueError:
        ap.error("invalid concurrency")
    if min(levels) < 1 or repeat < 1 or not math.isfinite(seconds + warmup) or seconds <= 0 or warmup < 0:
        ap.error("invalid benchmark duration, repeat or concurrency")
    os.makedirs(args.out, exist_ok=True)
    rows, checks = [], []
    stopped = set()
    for i in range(repeat):
        seed = args.seed + i
        for conc in levels:
            try:
                check = _verify_direct_mock(conc, args.profile, seed, preset,
                                            not args.no_keepalive, min(2.0, seconds))
            except Exception as exc:
                check = dict(_exception_metadata(exc, "direct"), concurrency=conc, seed=seed,
                             profile=args.profile, preset=preset)
            checks.append(check)
            for engine in (reversed(engines) if i % 2 else engines):
                row = dict(engine=engine, concurrency=conc, profile=args.profile, preset=preset,
                           seed=seed, round=i + 1, status="blocked")
                if check["status"] != "passed":
                    row["error"] = "direct mock check failed"
                elif engine in stopped:
                    row["error"] = "stopped after excessive errors"
                else:
                    try:
                        row.update(_run_one_cell(engine, conc, warmup, seconds, args.profile, seed,
                                                 args.baseline_dir, preset, not args.no_keepalive))
                    except Exception as exc:
                        row.update(_exception_metadata(exc, "cell"))
                    if row.get("error_rate", 0) > 0.05:
                        stopped.add(engine)
                rows.append(row)

    _write(args.out, "raw_runs", "rows", rows, checks)
    report = _write(args.out, "summary", "summary", _summarize(rows), checks)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int(any(r["status"] != "passed" for r in rows))


if __name__ == "__main__":
    sys.exit(main())
