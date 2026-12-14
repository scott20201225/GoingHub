"""M0 timing regression and M1 end-to-end ingress checks, synthetic loopback only."""
import concurrent.futures
import http.client
import json
import os
import socket
import sqlite3
from contextlib import closing
import tempfile
import time
import unittest
from pathlib import Path

from _harness import GatewayProcess, build_synthetic_env, gateway_binary_path
from mock_upstream import MockUpstreamServer


def request(port, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
    try:
        conn.request("GET" if body is None else "POST", path,
                     None if body is None else json.dumps(body),
                     {"Content-Type": "application/json", **(headers or {})})
        res = conn.getresponse()
        return res.status, res.read()
    finally:
        conn.close()


def prompt(mode):
    return {"model": "deepseek-v4.1-flash", "stream": True,
            "messages": [{"role": "user", "content": "[mock:" + mode + "] go"}]}


class MockTiming(unittest.TestCase):
    def test_concurrent_stream_schedule(self):
        body = prompt("sse:ttft_ms=25,interval_ms=5,frames=20,bytes=256")
        with MockUpstreamServer(seed=260) as up:
            with concurrent.futures.ThreadPoolExecutor(10) as pool:
                jobs = [pool.submit(request, up.port, "/v1/chat/completions", body)
                        for _ in range(10)]
                for job in jobs:
                    code, raw = job.result()
                    self.assertEqual(code, 200)
                    self.assertIn(b"[DONE]", raw)
            calls = up.state.snapshot()["calls"]
            self.assertEqual(len(calls), 10)
            for call in calls:
                self.assertEqual(call["mode"], "sse")
                self.assertGreaterEqual(call["finished_at"] - call["started_at"], .119)


class Ingress(unittest.TestCase):
    def test_live_delegated_chat(self):
        self.assertTrue(os.path.isfile(gateway_binary_path()), "build wb-gateway first")
        with tempfile.TemporaryDirectory() as tmp, MockUpstreamServer(seed=260) as up:
            a, u, env = build_synthetic_env(tmp, up.base_url, gateway_engine="go", native_routes=["responses"])
            log = str(Path(tmp) / "startup.log")
            gw = GatewayProcess(a, u, env, log_path=log)
            try:
                with gw:
                    self.assertEqual(request(gw.port, "/settings")[0], 401)
                    self.assertEqual(request(gw.port, "/_internal/gateway/status")[0], 404)
                    self.assertEqual(request(gw.port, "/_internal/gateway/ready", {})[0], 404)
                    token = gw._panel_login()
                    self.assertTrue(token)
                    headers = {"X-Panel-Token": token}
                    self.assertEqual(request(gw.port, "/settings", headers=headers)[0], 200)
                    st = gw.hybrid_status()
                    self.assertEqual(st["active_engine"], "go")
                    self.assertGreaterEqual(st["hits"]["rejected"].get("other", 0), 2)
                    self.assertNotIn("ipc_token", json.dumps(st))
                    # A silent client disconnect while the upstream sends
                    # only comments must not wait for the full response.
                    with closing(http.client.HTTPConnection(gw.host, gw.port, timeout=5)) as conn:
                        body = prompt("long:duration_ms=5000,heartbeat_ms=150")
                        conn.request("POST", "/v1/chat/completions", json.dumps(body),
                                     {"Content-Type": "application/json",
                                      "Authorization": "Bearer wb-test-key-01"})
                        with conn.getresponse() as res:
                            self.assertEqual(res.status, 200)
                            while True:
                                line = res.readline()
                                self.assertTrue(line, "premature EOF")
                                if b"long-stream-start-" in line:
                                    break
                    deadline = time.perf_counter() + 2
                    while time.perf_counter() < deadline:
                        snap = up.state.snapshot()["calls"]
                        if snap and snap[0]["cancelled"] and not gw.hybrid_status()["inflight"]:
                            break
                        time.sleep(.02)
                    else:
                        self.fail("cancelled upstream still active after two seconds")
                    # Shut down while a stream is still active. The last frame must
                    # reach the client before the SQLite writer is closed.
                    with concurrent.futures.ThreadPoolExecutor(1) as pool:
                        job = pool.submit(request, gw.port, "/v1/chat/completions",
                                          prompt("sse:ttft_ms=50,interval_ms=50,frames=25"),
                                          {"Authorization": "Bearer wb-test-key-01"})
                        limit = time.monotonic() + 4
                        while time.monotonic() < limit and not job.done():
                            if gw.hybrid_status()["hits"]["delegate"].get("chat", 0) == 2:
                                break
                        self.assertFalse(job.done())
                        self.assertEqual(request(gw.port, "/shutdown", {}, headers)[0], 200)
                        code, raw = job.result(timeout=8)
                        self.assertEqual(code, 200)
                        self.assertIn(b"[DONE]", raw)
                    self.assertEqual(gw.proc.wait(timeout=12), 0)
                    self.assertEqual(up.state.snapshot()["total_calls"], 2)
                    with closing(sqlite3.connect(Path(u) / "ledger.sqlite3")) as db:
                        self.assertEqual(db.execute("SELECT outcome FROM events ORDER BY id").fetchall(),
                                         [("client_aborted",), ("completed",)])
                    with socket.socket() as sock:
                        sock.settimeout(1)
                        self.assertNotEqual(sock.connect_ex((gw.host, gw.port)), 0)
            except RuntimeError:
                print([x[:160] for x in Path(log).read_text("utf8", errors="replace").splitlines()
                       if "ERROR" in x or "handshake" in x])
                raise


if __name__ == "__main__":
    unittest.main()
