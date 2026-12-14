"""Opt-in synthetic Go-only benchmark. Python 3.11+, aiohttp and psutil.

    py -3.11 -B tests/hybrid/bench_native.py --run --rounds 2
    py -3.11 -B tests/hybrid/bench_native.py --run --stability-seconds 60 --levels 10

JSON Lines on stdout. Matrix cells use exactly levels * rounds requests, with
one sequential loop per worker. Stability replaces the matrix with one paced
mixed workload. No endpoint, account, executable or environment overrides.
"""
import argparse
import asyncio
from collections import Counter
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
from time import perf_counter as clock, time

HOST = "127.0.0.1"
BINARY = Path(__file__).resolve().parents[2] / "bin" / ("wb-gateway.exe" if os.name == "nt" else "wb-gateway")
LEVELS = (10, 50, 100, 200, 500)
MODEL = "deepseek-v4.1-flash"
KEY_ID = "bench-native"
UIDS = ("mock-cn-1", "mock-cn-2")
USAGE = dict(prompt_tokens=16, completion_tokens=8, total_tokens=24, credit=0.125)
UP_PATH = "/v2/chat/completions"


def options(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                 allow_abbrev=False)
    ap.add_argument("--run", action="store_true", required=True, help="Explicitly start local traffic")
    ap.add_argument("--levels", type=int, nargs="+", choices=(*LEVELS, 32))
    ap.add_argument("--profile", choices=("short", "sse", "both"), default="both")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--rounds", type=int, help="Requests per worker per matrix cell (1-100)")
    mode.add_argument("--stability-seconds", type=int, help="Separate bounded check, 1-3600 seconds")
    ap.add_argument("--stability-rps", type=int, default=10, help="Pacing ceiling in stability mode")
    ap.add_argument("--timeout", type=int, default=30, help="Per-request timeout in seconds")
    args = ap.parse_args(argv)
    if args.rounds is None:
        args.rounds = 1
    if not 1 <= args.rounds <= 100 or not 1 <= args.timeout <= 120:
        ap.error("invalid rounds or timeout")
    if args.stability_seconds is not None:
        args.levels = args.levels or [10]
        if (not 1 <= args.stability_seconds <= 3600 or len(args.levels) != 1
                or not 1 <= args.stability_rps <= 100 or args.stability_rps * args.stability_seconds > 100000):
            ap.error("stability needs one level, 1-3600 seconds, 1-100 RPS, at most 100000 requests")
    args.levels = args.levels or list(LEVELS)
    if len(set(args.levels)) != len(args.levels):
        ap.error("duplicate levels")
    return args


def cells(args):
    for n in args.levels:
        if args.stability_seconds:
            yield n, "mixed" if args.profile == "both" else args.profile
        else:
            for profile in (("short", "sse") if args.profile == "both" else (args.profile,)):
                yield n, profile


def origin(port):
    if type(port) is not int or port == 8799 or not 0 < port <= 65535:
        raise ValueError("unsafe local port")
    return f"http://{HOST}:{port}"


def ready_origin(frame):
    if frame.get("autonomous") is not True or frame.get("ready") is not True:
        raise ValueError("not an autonomous gateway")
    address = frame["listen_addr"]
    port = int(address.rsplit(":", 1)[-1])
    if address != f"{HOST}:{port}":
        raise ValueError("unexpected listener")
    return origin(port)


def fixtures(root, port, key, n):
    upstream = origin(port)
    accounts = root / "accounts"
    accounts.mkdir()
    settings = dict(api_keys=[dict(id=KEY_ID, key=key, enabled=True, realm="cn", models=[MODEL])],
                    chat_concurrency=dict(mode="fixed", limit=n, wait_seconds=5),
                    account_max_concurrent=0, default_realm="cn")
    (accounts / "settings.json").write_text(json.dumps(settings), encoding="utf8")
    for uid in UIDS:
        # A non-forwarding HTTP proxy at the mock itself also traps accidental
        # fallback to a vendor URL. No refresh token or other credential source.
        account = dict(uid=uid, realm="cn", product="workbuddy", enabled=True, tasksEnabled=False,
                       proxy=upstream, accessToken="synthetic-" + uid, expiresAt=int(time()) + 86400)
        (accounts / (uid + ".json")).write_text(json.dumps(account), encoding="utf8")
    env = {k: v for k, v in os.environ.items() if k.upper() in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE")}
    for k in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TMP", "TEMP", "TMPDIR"):
        env[k] = str(root)
    env.update(PATH="", WB_CN_CHAT_UPSTREAM=upstream)
    command = [str(BINARY), "--autonomous", "--listen", HOST + ":0", "--init-ledger",
               "--accounts-dir", str(accounts), "--usage-dir", str(root / "usage")]
    return command, env


@asynccontextmanager
async def gateway(root, port, key, n):
    cmd, env = fixtures(root, port, key, n)
    ready = root / "ready"
    with ready.open("wb") as stdout, (root / "stderr").open("wb") as stderr:
        proc = subprocess.Popen(cmd, cwd=root, env=env, stdin=subprocess.DEVNULL,
                                stdout=stdout, stderr=stderr, close_fds=True)
        try:
            deadline = clock() + 12
            while True:
                line, end, _ = ready.read_bytes().partition(b"\n")
                if end:
                    break
                if proc.poll() is not None or clock() >= deadline:
                    raise RuntimeError(f"gateway startup failed (exit={proc.poll()})")
                await asyncio.sleep(.03)
            yield proc, ready_origin(json.loads(line))
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)


def frame(delta, finish=None):
    payload = dict(id="bench", model=MODEL, object="chat.completion.chunk",
                   choices=[dict(index=0, delta=delta, finish_reason=finish)])
    if finish:
        payload["usage"] = USAGE
    return b"data: " + json.dumps(payload).encode() + b"\n\n"


TAIL = frame({}, "stop") + b"data: [DONE]\n\n"
PART = frame({"content": " abc"})


class Mock:
    """Single asynchronous keep-alive listener, no thread per connection."""
    def __init__(self):
        self.expected = set()
        self.seen = Counter()
        self.accounts = Counter()
        self.peers = set()
        self.errors = 0
        self.peak = self.active = 0

    async def reply(self, request):
        from aiohttp import web
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            uid = request.headers.get("X-User-Id")
            body = await request.json()
            marker = body["messages"][-1]["content"]
            if (uid not in UIDS or request.headers.get("Host") != self.address
                    or request.headers.get("Authorization") != "Bearer synthetic-" + uid
                    or body["model"] != MODEL or body["stream"] is not True or marker not in self.expected):
                raise ValueError("unexpected upstream request")
            self.seen[marker] += 1
            self.accounts[uid] += 1
            self.peers.add(request.transport.get_extra_info("peername"))
            first = frame({"role": "assistant", "content": marker})
            headers = {"Content-Type": "text/event-stream"}
            if marker.startswith("short-"):
                return web.Response(body=first + TAIL, headers=headers)
            resp = web.StreamResponse(headers=headers)
            await resp.prepare(request)
            await resp.write(first)
            for _ in range(3):
                await asyncio.sleep(.02)
                await resp.write(PART)
            await resp.write(TAIL)
            await resp.write_eof()
            return resp
        except (ConnectionError, OSError, ValueError, TypeError, KeyError, IndexError):
            self.errors += 1
            return web.Response(status=400)
        finally:
            self.active -= 1


@asynccontextmanager
async def mock_server(mock):
    from aiohttp import web
    app = web.Application(client_max_size=65536)
    app.router.add_post(UP_PATH, mock.reply)
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=2)
    await runner.setup()
    # IOCP on Windows, pooled HTTP on both legs and a bounded accept backlog.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((HOST, 0))
            port = sock.getsockname()[1]
            origin(port)
            mock.address = f"{HOST}:{port}"
            sock.setblocking(False)
            await web.SockSite(runner, sock, backlog=2048).start()
            yield port
        finally:
            await runner.cleanup()


def valid_usage(data):
    return isinstance(data, dict) and all(data.get(k) == v for k, v in USAGE.items())


def short_ok(body, marker):
    choices = body.get("choices")
    return (isinstance(choices, list) and len(choices) == 1 and choices[0]["finish_reason"] == "stop"
            and choices[0]["message"]["content"] == marker and valid_usage(body.get("usage")))


class Stream:
    """TTFT requires real content. A role, heartbeat or usage frame does not count."""
    def __init__(self, marker):
        self.expected = marker + " abc" * 3
        self.text = ""
        self.first = None
        self.stop = self.usage = self.done = False

    def feed(self, line, elapsed):
        line = line.strip()
        if not line or line.startswith(b":"):
            return
        if self.done or not line.startswith(b"data:"):
            raise ValueError("unexpected SSE line")
        data = line[5:].strip()
        if data == b"[DONE]":
            self.done = True
            return
        event = json.loads(data)
        if "error" in event or self.usage or not isinstance(event.get("choices"), list):
            raise ValueError("bad stream event")
        for choice in event["choices"]:
            if self.stop:
                # Native Go sends usage after stop, with an empty delta choice.
                if event.get("usage") is not None and choice.get("delta") == {} and choice.get("finish_reason") is None:
                    continue
                raise ValueError("choice after finish")
            content = choice["delta"].get("content")
            if content:
                if self.first is None:
                    self.first = elapsed
                self.text += content
            reason = choice.get("finish_reason")
            if reason is not None:
                if reason != "stop":
                    raise ValueError("bad finish")
                self.stop = True
        if event.get("usage") is not None:
            if not self.stop or not valid_usage(event["usage"]):
                raise ValueError("bad usage")
            self.usage = True

    def complete(self):
        return self.done and self.stop and self.usage and self.text == self.expected


@dataclass
class Sample:
    marker: str
    status: int
    latency: float
    first: float | None = None
    error: str = ""

    @property
    def streaming(self):
        return self.marker.startswith("sse-")


async def request(session, url, marker):
    import aiohttp
    stream = marker.startswith("sse-")
    body = dict(model=MODEL, messages=[dict(role="user", content=marker)], stream=stream)
    if stream:
        body["stream_options"] = {"include_usage": True}
    status, first, error = 0, None, ""
    start = clock()
    try:
        async with session.post(url + "/v1/chat/completions", json=body, allow_redirects=False) as response:
            status = response.status
            if status != 200:
                error = f"http_{status}"
                await response.read()
            elif stream:
                if response.content_type != "text/event-stream":
                    raise ValueError("wrong content type")
                parser = Stream(marker)
                async for line in response.content:
                    parser.feed(line, clock() - start)
                if not parser.complete():
                    error = "truncated"
                first = parser.first
            else:
                # No token timing is observable for JSON. Report first body byte separately.
                initial = await response.content.readexactly(1)
                first = clock() - start
                if response.content_type != "application/json" or not short_ok(
                        json.loads(initial + await response.read()), marker):
                    error = "invalid_json"
    except TimeoutError:
        error = "timeout"
    except (aiohttp.ClientError, OSError, EOFError) as exc:
        error = type(exc).__name__
    except (ValueError, AttributeError, KeyError, IndexError, TypeError):
        error = "invalid_sse" if stream else "invalid_json"
    return Sample(marker, status, clock() - start, first, error)


def percentiles(seconds):
    values = sorted(seconds)
    return {f"p{p}": round(1000 * values[math.ceil(len(values)*p/100)-1], 3) if values else None
            for p in (50, 95, 99)}


def metrics(samples, duration):
    good = [s for s in samples if not s.error]
    errors = Counter(s.error for s in samples if s.error)
    rps = len(good) / duration
    return dict(requests=len(samples), success=len(good), errors=len(samples)-len(good),
                error_types=dict(errors), http_429=sum(s.status == 429 for s in samples),
                broken_streams=sum(s.streaming and s.status == 200 and bool(s.error) for s in samples),
                seconds=round(duration, 4), rps=round(rps, 3), offered_rps=round(len(samples)/duration, 3),
                output_tps=round(rps*USAGE["completion_tokens"], 3),
                total_tps=round(rps*USAGE["total_tokens"], 3),
                latency_ms=percentiles(s.latency for s in good),
                ttft_ms=percentiles(s.first for s in good if s.streaming),
                json_first_byte_ms=percentiles(s.first for s in good if not s.streaming))


def reconcile(db, samples, mock):
    """Compare client success, unique mock markers and independent SQLite records."""
    completed = [s for s in samples if not s.error]
    expected = Counter(s.marker for s in completed)
    issues = []
    if (mock.errors or mock.active or mock.seen != expected or set(expected) != mock.expected
            or any(n != 1 for n in expected.values())):
        issues.append("mock_mismatch")
    pending, unresolved = (db.execute("SELECT count(*) FROM extra WHERE name=?", (name,)).fetchone()[0]
                           for name in ("hybrid_intent", "hybrid_unresolved"))
    if pending or unresolved:
        issues.append("unsettled")
    ids, accounts, streams = set(), Counter(), Counter()
    rows = tokens = bad = 0
    credit = 0.
    for raw, key, account, model, outcome, pt, ct, total, cost in db.execute(
            "SELECT raw,key,account,model,outcome,prompt_tokens,completion_tokens,total_tokens,credit "
            "FROM events WHERE id>0"):
        rows += 1
        row = json.loads(raw)
        rid = row.get("request_id")
        if (not rid or rid in ids or row.get("gateway_event_id") != rid + ":0"
                or (key, account, model, outcome) != (KEY_ID, row.get("account"), MODEL, "completed")
                or row.get("key") != key or account not in UIDS or row.get("model") != model
                or row.get("realm") != "cn" or row.get("status") != 200 or row.get("kind") != "chat"
                or row.get("engine") != "go" or row.get("outcome") != outcome or row.get("auto_retry")
                or type(row.get("stream")) is not bool or not valid_usage(row)
                or not valid_usage(dict(prompt_tokens=pt, completion_tokens=ct, total_tokens=total, credit=cost))):
            bad += 1
        ids.add(rid)
        streams[row.get("stream")] += 1
        accounts[account] += 1
        tokens += total or 0
        credit += cost or 0
    if (bad or accounts != mock.accounts or streams != Counter(s.streaming for s in completed)
            or rows != len(completed) or rows != len(samples)):
        issues.append("ledger_mismatch")
    meta = json.loads(db.execute("SELECT state FROM metadata WHERE id=1").fetchone()[0])
    if (meta.get("rows"), meta.get("requests"), meta.get("tokens"), meta.get("credit")) != (
            rows, rows, tokens, credit):
        issues.append("metadata_mismatch")
    return dict(ok=not issues, issues=issues, events=rows, unique_ids=len(ids), bad_rows=bad,
                total_tokens=tokens, credit=credit, pending=pending, unresolved=unresolved,
                mock_calls=sum(mock.seen.values()), mock_errors=mock.errors, mock_peak=mock.peak,
                account_calls=dict(mock.accounts), mock_connections=len(mock.peers))


async def settled(path, samples, mock):
    deadline = clock() + 5
    while True:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.5)) as db:
            pending = db.execute("SELECT count(*) FROM extra WHERE name='hybrid_intent'").fetchone()[0]
            if (not pending and not mock.active) or clock() >= deadline:
                return reconcile(db, samples, mock)
        await asyncio.sleep(.05)


async def health(session, url):
    import aiohttp
    try:
        async with session.get(url + "/health", allow_redirects=False, timeout=4) as response:
            data = await response.json()
            return (response.status == 200 and isinstance(data, dict) and data.get("ok") is True
                    and data.get("autonomous") is True and data.get("engine") == "go")
    except (aiohttp.ClientError, OSError, ValueError):
        return False


class Resources:
    def __init__(self, pid):
        import psutil
        self.proc = psutil.Process(pid)
        self.readings = []
        self.lag = 0.
        self.sample()

    def sample(self):
        with self.proc.oneshot():
            cpu = self.proc.cpu_times()
            rss = self.proc.memory_info().rss
        self.readings.append((clock(), cpu.user + cpu.system, rss))

    async def watch(self):
        while True:
            due = clock() + .25
            await asyncio.sleep(.25)
            self.lag = max(self.lag, clock() - due)
            self.sample()

    def report(self):
        self.sample()
        begin, end = self.readings[0], self.readings[-1]
        mib = 1024**2
        return dict(cpu_pct_one_core=round(100*(end[1]-begin[1])/(end[0]-begin[0]), 2),
                    rss_start_mib=round(begin[2]/mib, 2), rss_end_mib=round(end[2]/mib, 2),
                    rss_peak_mib=round(max(r[2] for r in self.readings)/mib, 2),
                    rss_samples=len(self.readings))


async def drive(args, n, profile, session, url, proc, mock):
    samples, checks = [], []
    resources = Resources(proc.pid)
    start = clock()
    stability = args.stability_seconds
    end = start + (stability or 0)
    count = stability * args.stability_rps if stability else n * args.rounds
    active = peak = 0

    async def worker(index):
        nonlocal active, peak
        for seq in range(index, count, n):
            if stability:
                # Skip missed slots instead of sending a catch-up burst.
                due = start + seq / args.stability_rps
                if clock() >= due + n / args.stability_rps:
                    continue
                await asyncio.sleep(max(0, due - clock()))
                if clock() >= end:
                    break
            if proc.poll() is not None:
                raise RuntimeError("gateway exited during measurement")
            mode = ("sse" if seq % 2 else "short") if profile == "mixed" else profile
            marker = f"{mode}-{seq:08d}"
            mock.expected.add(marker)
            active += 1
            peak = max(peak, active)
            try:
                samples.append(await request(session, url, marker))
            finally:
                active -= 1

    async def monitor():
        while clock() < end:
            await asyncio.sleep(min(5, max(0, end - clock())))
            if clock() < end:
                checks.append(await health(session, url))

    async with asyncio.TaskGroup() as group:
        sampler = group.create_task(resources.watch())
        if stability:
            group.create_task(monitor())
        await asyncio.gather(*(group.create_task(worker(i)) for i in range(n)))
        if stability:
            await asyncio.sleep(max(0, end - clock()))
        elapsed = clock() - start
        sampler.cancel()
    stats = metrics(samples, elapsed)
    stats.update(planned=count, peak_inflight=peak, gateway=resources.report(),
                 driver_max_lag_ms=round(resources.lag*1000, 3) if len(resources.readings)>2 else None,
                 health_checks=len(checks), health_failures=checks.count(False))
    if stability:
        stats.update(target_rps=args.stability_rps, stability_seconds=stability)
        if profile == "mixed":
            stats["profiles"] = {mode: metrics([s for s in samples if s.streaming == (mode == "sse")], elapsed)
                                 for mode in ("short", "sse")}
    else:
        stats["rounds"] = args.rounds
    return stats, samples


async def measure(args, n, profile):
    import aiohttp
    key = "synthetic-" + secrets.token_hex(16)
    mock = Mock()
    with tempfile.TemporaryDirectory(prefix="wb-native-") as temp:
        root = Path(temp).resolve()
        async with mock_server(mock) as port, gateway(root, port, key, n) as (proc, url):
            if url == origin(port):
                raise ValueError("colliding listeners")
            connector = aiohttp.TCPConnector(limit=n+1, family=socket.AF_INET, keepalive_timeout=30)
            timeout = aiohttp.ClientTimeout(total=args.timeout)
            async with aiohttp.ClientSession(connector=connector, timeout=timeout, trust_env=False,
                                             headers={"Authorization": "Bearer " + key}) as client:
                if not await health(client, url):
                    raise RuntimeError("autonomous health preflight failed")
                async with asyncio.timeout((args.stability_seconds or 120) + args.timeout + 5):
                    stats, samples = await drive(args, n, profile, client, url, proc, mock)
                stats["healthy_after"] = await health(client, url)
                stats["ledger"] = await settled(root / "usage" / "ledger.sqlite3", samples, mock)
                stats["passed"] = bool(stats["healthy_after"] and not stats["health_failures"]
                                       and stats["success"] == stats["planned"] and stats["ledger"]["ok"]
                                       and proc.poll() is None)
                return stats


async def main(args):
    if not args.run:
        raise SystemExit("Explicit --run required")
    if not BINARY.is_file() or BINARY.is_symlink():
        raise SystemExit(f"Missing regular gateway binary: {BINARY}")
    if sys.platform == "win32" and not isinstance(asyncio.get_running_loop(), asyncio.ProactorEventLoop):
        raise SystemExit("Use the Windows default Proactor event loop, not select()")
    digest = hashlib.sha256(BINARY.read_bytes()).hexdigest()
    passed = True
    for n, profile in cells(args):
        row = dict(engine="go", autonomous=True, sha256=digest, concurrency=n, profile=profile)
        try:
            if hashlib.sha256(BINARY.read_bytes()).hexdigest() != digest:
                raise RuntimeError("binary changed during run")
            row.update(await measure(args, n, profile))
        except Exception as exc:
            # Never dump headers, credentials or request bodies to the report.
            row.update(passed=False, infrastructure_error=type(exc).__name__)
            if isinstance(exc, RuntimeError):
                row["detail"] = str(exc)[:160]
            print(json.dumps(row), flush=True)
            return 2
        print(json.dumps(row), flush=True)
        passed &= row["passed"]
        if not row["healthy_after"] or not row["success"] or row["ledger"]["unresolved"]:
            break
    return int(not passed)


if __name__ == "__main__":
    sys.exit(asyncio.run(main(options())))
