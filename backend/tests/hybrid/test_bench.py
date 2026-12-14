"""Small, isolated loopback and deterministic accounting tests for bench.py."""
import asyncio
from collections import Counter
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

if __package__:
    from . import bench
else:
    import bench


USAGE = {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}
MESSAGE = {"role": "assistant", "content": "测试"}
JSON = json.dumps({"choices": [{"message": MESSAGE, "finish_reason": "stop"}], "usage": USAGE}).encode()


def event(**fields):
    return b"data: " + json.dumps(fields, ensure_ascii=False).encode() + b"\r\n\r\n"


CONTENT = event(choices=[{"delta": MESSAGE}])
STOP = event(choices=[{"delta": {}, "finish_reason": "stop"}])
TAIL = event(choices=[], usage=USAGE)
DONE = b"data: [DONE]\n\n"
STREAM = b": heartbeat\n\n" + event(choices=[{"delta": {}}]) + CONTENT + STOP + TAIL + DONE


def http(body, stream=True, framing=None):
    mime = "text/event-stream" if stream else "application/json"
    length = framing if framing is not None else f"Content-Length: {len(body)}"
    return f"HTTP/1.1 200 OK\r\nContent-Type: {mime}\r\n{length}\r\n\r\n".encode() + body


def chunk(payload):
    return b"%x\r\n" % len(payload) + payload + b"\r\n"


class ResponseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.responses = asyncio.Queue()
        self.connections = 0
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        self.server.close()
        await self.server.wait_closed()

    async def handle(self, reader, writer):
        self.connections += 1
        try:
            while await reader.readline():
                while await reader.readline() not in (b"", b"\r\n"):
                    pass
                response, close = await self.responses.get()
                writer.write(response)
                await writer.drain()
                if close:
                    return
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    async def request(self, response, stream=True, conn=None, expected="测试", path=bench.CHAT):
        self.responses.put_nowait((response, conn is None))
        return await bench._one_request("127.0.0.1", self.port, path, b"", None, stream,
                                        timeout=1, connection=conn, expected=expected)

    async def test_invalid_json(self):
        for body in (b"", b"{}", b"null", b'{"error":"oops"}', JSON[:-1], JSON + b"extra",
                     JSON.replace(b'"stop"', b'"length"'), JSON.replace(b'"assistant"', b'"user"'),
                     JSON.replace(b'"choices"', b'"error":{}, "choices"'),
                     JSON.replace(b'"total_tokens": 3', b'"total_tokens": 4')):
            with self.subTest(body=body):
                self.assertFalse((await self.request(http(body, False), False))[0])
        self.assertFalse((await self.request(http(JSON, False), False, expected="wrong"))[0])

    async def test_invalid_sse(self):
        for body in (b"", DONE, STOP + TAIL + DONE, CONTENT, CONTENT + DONE, STREAM[:-1],
                     CONTENT + STOP + DONE, STREAM + DONE, STREAM + event(error={}),
                     STREAM + b"garbage", event(error="oops") + STREAM, CONTENT + STREAM,
                     b"event: error\n" + STREAM, b"data: {\n\n" + STREAM,
                     b"data: \xff\n\n" + STREAM, STREAM.replace(b'"stop"', b'"error"')):
            with self.subTest(body=body):
                ok, status, ttft, _ = await self.request(http(body))
                self.assertEqual((ok, status, ttft), (False, 200, None))

    async def test_gateway_include_usage_tail(self):
        self.assertTrue(json.loads(bench._workloads("quick")["sse"][0])["stream_options"]["include_usage"])
        gateway = event(choices=[{"index": 0, "delta": {}, "finish_reason": None}], usage=USAGE)
        for tail, valid in ((gateway, True), (TAIL, True), (gateway + TAIL, False),
                            (event(choices=[{"delta": MESSAGE}], usage=USAGE), False),
                            (event(choices=[{"delta": {}, "finish_reason": "stop"}], usage=USAGE), False),
                            (event(choices=[{"delta": {}}]), False)):
            with self.subTest(tail=tail):
                result = await self.request(http(CONTENT + STOP + tail + DONE))
                self.assertEqual(result[0], valid)

    async def test_http_framing(self):
        encoded = chunk(STREAM)
        for response in (
                http(STREAM, framing=f"Content-Length: {len(STREAM) + 1}"),
                http(JSON, False, f"Content-Length: {len(JSON) + 1}"),
                http(encoded, framing="Transfer-Encoding: chunked"),
                http(encoded + b"0\r\n", framing="Transfer-Encoding: chunked"),
                http(encoded[:-2] + b"xx0\r\n\r\n", framing="Transfer-Encoding: chunked"),
                http(encoded + b"0\r\n\r\n", framing="Transfer-Encoding: chunked\r\nContent-Length: 7"),
                http(STREAM).replace(b"200", b"500", 1)):
            with self.subTest(response=response[:80]):
                self.assertFalse((await self.request(response, b"application/json" not in response))[0])

    async def test_reuse_and_chunked_utf8(self):
        encoded = b"".join(chunk(bytes([byte])) for byte in STREAM) + b"0\r\nX-End: yes\r\n\r\n"
        with bench.closing(bench._Connection()) as conn:
            for response, stream in ((http(JSON, False), False),
                                     (http(encoded, framing="Transfer-Encoding: chunked"), True),
                                     (http(STREAM, framing=f"Connection: close\r\nContent-Length: {len(STREAM)}"), True)):
                ok, _, ttft, total = await self.request(response, stream, conn)
                self.assertTrue(ok)
                self.assertLessEqual(ttft, total)
            self.assertIsNone(conn.writer)
            self.assertEqual(self.connections, 1)
            self.assertEqual(conn.reused, 2)

    async def test_panel_requires_management_response(self):
        for payload, expected in ((b'{"authenticated":false}', True), (b'{}', False), (JSON, False)):
            result = await self.request(http(payload, False), False, path=bench.PANEL)
            self.assertEqual(result[0], expected)
            self.assertIsNone(result[2])

    async def test_late_results_are_drained_and_counted(self):
        clock = [0.0]

        async def finish(*args, **kwargs):
            await asyncio.sleep(0)
            clock[0] += 1.5
            return clock[0] < 2, 200, 50, clock[0] * 1000

        with patch.object(bench, "_one_request", finish), patch.object(bench, "time") as timer:
            timer.perf_counter.side_effect = lambda: clock[0]
            row = await bench._drive_load("127.0.0.1", self.port, 2, 1, "sse", None, 1)
        self.assertEqual(row["peak_in_flight"], 2)
        self.assertEqual(row["in_flight_at_deadline"], 2)
        self.assertEqual(row["in_flight_end"], 0)
        self.assertEqual(row["late_ok"], 1)
        self.assertEqual(row["late_errors"], 1)
        self.assertEqual(row["window_rps"], 0)
        self.assertEqual(row["rps"], 1 / 3)
        self.assertEqual(row["error_rate"], 0.5)

    async def test_impossible_fast_sse(self):
        clock = iter((0, 0, .016, .016, .016))
        with patch.object(bench, "time") as timer, patch.object(
                bench, "_one_request", AsyncMock(return_value=(True, 200, 10, 16))):
            timer.perf_counter.side_effect = clock
            row = await bench._drive_load("127.0.0.1", self.port, 1, .01, "sse", None, 260)
        self.assertEqual((row["ok"], row["errors"]), (0, 1))


class BenchmarkTests(unittest.TestCase):
    def test_mock_direct_sse_and_short(self):
        for mode in ("short", "sse"):
            row = bench._verify_direct_mock(1, mode, 260, seconds=.01)
            self.assertEqual(row["status"], "passed", row)
            self.assertEqual(row["mock_modes"], {mode: 1})
            self.assertEqual(row["attempts"], 1)
            self.assertEqual(row["window_rps"], 0)

    def test_wrong_mock_mode_or_call_count(self):
        with bench._mock(260) as upstream:
            for modes in ({}, {"short": 1}, {"sse": 2}):
                upstream.state.modes.update(modes)
                result = dict(modes={"sse": 1}, ok=1, errors=0, disconnects=0)
                with patch.object(bench, "_drive_load", AsyncMock(return_value=result)):
                    row = bench._phase(upstream, "127.0.0.1", upstream.port, 1, .01, "sse", 260, "quick", True)
                self.assertEqual(row["status"], "failed")

    def test_fast_mock_cannot_hide_behind_gateway_overhead(self):
        with bench._mock(260) as upstream:
            upstream.state.modes["sse"] = 1
            upstream.state.minimum_ms["sse"] = 16
            result = dict(modes={"sse": 1}, ok=1, errors=0, disconnects=0)
            with patch.object(bench, "_drive_load", AsyncMock(return_value=result)):
                row = bench._phase(upstream, "127.0.0.1", upstream.port, 1, .01, "sse", 260, "quick", True)
            self.assertFalse(row["mock_timing_valid"])
            self.assertEqual(row["status"], "failed")

    def test_workload_contract(self):
        for preset, frames, duration in (("quick", 20, 1500), ("standard", 100, 60000), ("soak", 100, 60000)):
            workloads = bench._workloads(preset)
            self.assertEqual(len(workloads["short"][0]), 1024)
            self.assertIn(f"frames={frames}".encode(), workloads["sse"][0])
            self.assertEqual(workloads["long"][2], duration)
            self.assertEqual(len(workloads["sse"][1]), frames * 116)
        mixed = bench._schedule("mixed", 260)
        self.assertEqual(Counter(next(mixed)[0] for _ in range(10)), {"sse": 7, "short": 2, "panel": 1})
        long = bench._schedule("long", 260)
        self.assertEqual(Counter(next(long)[1] for _ in range(10)), {"normal": 8, "slow": 1, "disconnect": 1})

    def test_route_deltas(self):
        def status(native, delegate, rejected=0, engine="go", inflight=0):
            return dict(active_engine=engine, generation=1, inflight=inflight, pending_settlements=0,
                        hits=dict(native=dict(chat=native), delegate=dict(chat=delegate, other=123),
                                  rejected=dict(chat=rejected)))

        before = status(10, 4)
        for engine, after, valid in (
                ("go", status(13, 4), True),
                ("go", status(10, 7), False), ("go", status(12, 5), False),
                ("go", status(13, 4, 1), False), ("go", status(13, 4, engine="python"), False),
                ("go", status(13, 4, inflight=1), False),):
            row = dict(modes={"short": 1, "sse": 2, "panel": 1}, status="passed")
            bench._verify_hits(engine, before, after, row)
            self.assertEqual(row["route_valid"], valid)
            self.assertEqual(row["status"] == "passed", valid)

    def test_failed_warmup_keeps_route_evidence(self):
        def snapshot(native, rejected):
            return dict(active_engine="go", generation=7, pending_settlements=0,
                        hits=dict(native=dict(chat=native), delegate=dict(chat=0),
                                  rejected=dict(chat=rejected)))

        for rejected, expected_error in ((1, "runtime route verification failed"),
                                         (0, "warmup failed")):
            warm = dict(status="failed", modes={"short": 4}, errors=1, error_rate=0.25,
                        mock_valid=False, failures_by_status={"403": 1})
            with self.subTest(rejected=rejected), patch.object(bench, "_mock"), \
                    patch.object(bench, "build_synthetic_env", return_value=("a", "u", {})), \
                    patch.object(bench, "gateway_binary_path", return_value=__file__), \
                    patch.object(bench, "GatewayProcess") as process, \
                    patch.object(bench, "_phase", return_value=warm) as phase, \
                    patch.object(bench, "sample_process_tree") as sample:
                gw = process.return_value
                gw.hybrid_status.side_effect = [snapshot(10, 2), snapshot(14 - rejected, 2 + rejected)]
                row = bench._run_one_cell("go", 1, 1, 2, "short", 260)
                phase.assert_called_once()
                sample.assert_not_called()
                gw.stop.assert_called_once()
                self.assertEqual((row["status"], row["phase"], row["error"]),
                                 ("failed", "warmup", expected_error))
                self.assertEqual(row["route_valid"], not rejected)
                self.assertTrue(row["generation_match"])
                self.assertEqual(row["expected_chat_hits"], 4)
                self.assertEqual(row["native_chat_hits"], 4 - rejected)
                self.assertEqual(row["rejected_chat_hits"], rejected)
                self.assertEqual(row["failures_by_status"], {"403": 1})
                self.assertEqual(row["error_rate"], 0.25)
                self.assertFalse(row["mock_valid"])
                summary, = bench._summarize([row])
                self.assertEqual((summary["phase"], summary["error"]), ("warmup", expected_error))
                self.assertNotIn("median_rps", summary)

    def test_exception_diagnostics_are_redacted(self):
        secret = "fixture-private-value"
        with tempfile.TemporaryDirectory() as out, redirect_stdout(io.StringIO()) as stdout, \
                patch.object(bench, "_verify_direct_mock",
                             side_effect=[ValueError(secret), {"status": "passed"}]), \
                patch.object(bench, "_run_one_cell", side_effect=TypeError(secret)) as run:
            rc = bench.main(["--out", out, "--concurrency", "1,2", "--repeat", "1"])
            self.assertEqual(rc, 1)
            run.assert_called_once()
            report = json.loads((Path(out) / "raw_runs.json").read_text(encoding="utf8"))
            self.assertEqual(report["rows"][0]["status"], "blocked")
            for item, phase, error in ((report["direct_checks"][0], "direct", "ValueError"),
                                       (report["rows"][1], "cell", "TypeError")):
                self.assertEqual((item["status"], item["phase"], item["error"]), ("failed", phase, error))
                self.assertRegex(item["error_site"], r"^bench[.]py:main:[0-9]+$")
            summary = json.loads((Path(out) / "summary.json").read_text(encoding="utf8"))["summary"]
            self.assertEqual(summary[1]["error_site"], report["rows"][1]["error_site"])
            for text in [stdout.getvalue()] + [p.read_text(encoding="utf8") for p in Path(out).iterdir()]:
                self.assertNotIn(secret, text)
                self.assertNotIn(bench.HERE, text)

    def test_cli_failed_cells_and_direct_check(self):
        for check, cell in (("failed", None), ("passed", "blocked"), ("passed", "failed")):
            with tempfile.TemporaryDirectory() as out, redirect_stdout(io.StringIO()), \
                    patch.object(bench, "_verify_direct_mock", return_value={"status": check}) as direct, \
                    patch.object(bench, "_run_one_cell", return_value={"status": cell}) as run:
                rc = bench.main(["--out", out, "--engines", "go", "--concurrency", "1,2",
                                 "--profile", "soak", "--seconds", "1", "--repeat", "1"])
                self.assertEqual(rc, 1)
                self.assertEqual(direct.call_count, 2)
                self.assertEqual(run.call_count, 0 if check == "failed" else 2)
                report = json.loads((Path(out) / "summary.json").read_text())
                self.assertEqual(len(report["summary"]), 2)
                self.assertEqual(report["summary"][0]["profile"], "mixed")
                self.assertNotIn("median_rps", report["summary"][0])

    def test_cli_success(self):
        good = dict(status="passed", error_rate=0, rps=1, window_rps=1, ttft_p95_ms=1,
                    total_p95_ms=1, panel_p95_ms=0, peak_rss_mb=1, cpu_per_1k_req_s=1)
        with tempfile.TemporaryDirectory() as out, redirect_stdout(io.StringIO()), \
                patch.object(bench, "_verify_direct_mock", return_value=good), \
                patch.object(bench, "_run_one_cell", return_value=good) as run:
            self.assertEqual(bench.main(["--out", out, "--concurrency", "1", "--profile", "long",
                                         "--preset", "standard", "--repeat", "1", "--no-keepalive"]), 0)
            self.assertEqual(run.call_args.args[2:5], (30, 300, "long"))
            self.assertFalse(run.call_args.args[-1])
            self.assertEqual(len(list(Path(out).iterdir())), 4)


if __name__ == "__main__":
    unittest.main()
