"""Isolated loopback checks for the public, temporary upgrade listener."""
from contextlib import closing, redirect_stderr
import http.client
import io
import json
import os
from pathlib import Path
import socket
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
import wb_upgrade_progress as progress


HOST = "127.0.0.1"


def fetch(server, path, method="GET", headers=None):
    conn = http.client.HTTPConnection(HOST, server.server_port, timeout=2)
    try:
        conn.request(method, path, headers=headers or {})
        response = conn.getresponse()
        return response.status, response.headers, response.read()
    finally:
        conn.close()


class UpgradeProgress(unittest.TestCase):
    def test_redaction_and_updates(self):
        state = dict(state="running", storage="sqlite", phase="backup", percent=12.5,
                     requests=100, accounts=55, tokens=888, credit=125.67, processed=73,
                     total=104, backup="private-archive.zip", reason="interrupted",
                     secret="private-credential")
        with progress.serving(HOST, 0, lambda: state) as server:
            headers = {"Authorization": "Bearer private-credential", "Cookie": "session=private"}
            for phase in ("check", "backup", "convert", "verify", "start", "health", "done", "failed"):
                state["phase"] = phase
                status, meta, body = fetch(server, "/upgrade/progress?key=private", headers=headers)
                self.assertEqual(status, 200)
                self.assertEqual(meta.get_content_type(), "application/json")
                self.assertEqual(meta["Cache-Control"], "no-store")
                self.assertIsNone(meta.get("Access-Control-Allow-Origin"))
                self.assertEqual(json.loads(body), dict(phase=phase, percent=12.5, processed=0, total=0))
            self.assertEqual(state["processed"], 73)
            status, _, raw = fetch(server, "/health")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(raw), {"ok": False, "upgrading": True})

    def test_job_authorizes_only_counts(self):
        job = "0123456789abcdef12345678"
        state = dict(phase="convert", percent=60, processed=6, total=10,
                     job=job, backup="customer.zip", credit=1000, accounts=3)
        public = dict(phase="convert", percent=60, processed=0, total=0)
        with progress.serving(HOST, 0, lambda: state) as server:
            def poll(token):
                _, _, body = fetch(server, "/upgrade/progress?job=" + job, headers={
                    "X-WB-Upgrade-ID": token, "Cookie": "job=" + job, "Authorization": "Bearer " + job})
                return json.loads(body)

            for invalid in ("", job.upper(), job[:-1], job + "0", "f" * 24, job + "," + job, "é" * 24):
                self.assertEqual(poll(invalid), public)
            self.assertEqual(poll(job), dict(public, processed=6, total=10))
            with closing(http.client.HTTPConnection(HOST, server.server_port, timeout=2)) as conn:
                conn.putrequest("GET", "/upgrade/progress")
                conn.putheader("X-WB-Upgrade-ID", job)
                conn.putheader("x-wb-upgrade-id", job)
                conn.endheaders()
                self.assertEqual(json.loads(conn.getresponse().read()), public)
            state["job"] = "a" * 24
            self.assertEqual(poll(job), public)
            for malformed in (None, "", "short", "g" * 24, "a" * 25, [job]):
                state["job"] = malformed
                self.assertEqual(poll(malformed if isinstance(malformed, str) else job), public)
            state.update(job=job, processed="secret", total=True)
            self.assertEqual(poll(job), public)

    def test_bad_snapshot_and_recovery(self):
        state = {"phase": "verify"}

        def read():
            if state.pop("raise", False):
                raise RuntimeError("private-error")
            return state

        with progress.serving(HOST, 0, read) as server:
            for value, expected in ((-5, 0), (110, 100), (float("inf"), 0), (float("nan"), 0),
                                    (True, 0), ("private", 0), (None, 0)):
                state["percent"] = value
                status, _, body = fetch(server, "/upgrade/progress")
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)["percent"], expected)
            for bad in ("private-archive.zip", [], None, "<script>alert(1)</script>"):
                state.update(phase=bad, percent=99)
                self.assertEqual(json.loads(fetch(server, "/upgrade/progress")[2]),
                                 dict(phase="check", percent=0, processed=0, total=0))
            state["raise"] = True
            status, _, body = fetch(server, "/upgrade/progress")
            self.assertEqual((status, body), (503, b"{}"))
            state.update(phase="start", percent=91)
            self.assertEqual(json.loads(fetch(server, "/upgrade/progress")[2])["percent"], 91)

    def test_page_static_and_no_other_routes(self):
        calls = []
        stderr = io.StringIO()
        with redirect_stderr(stderr), progress.serving(HOST, 0, lambda: calls.append(1)) as server:
            status, headers, page = fetch(server, "/?lang=zh-Hant&pwd=private-secret&tab=settings")
            self.assertEqual(status, 200)
            self.assertEqual(headers.get_content_type(), "text/html")
            self.assertEqual(headers["Referrer-Policy"], "no-referrer")
            self.assertIn("connect-src 'self'", headers["Content-Security-Policy"])
            self.assertEqual(page, fetch(server, "/")[2])
            text = page.decode("utf-8")
            for marker in ("正在升级网关", "正在升級閘道", "Upgrading the gateway", "/upgrade/progress",
                           "/health", "health.upgrading", "location.replace", "navigator.language",
                           'sessionStorage.getItem("wbUpgradeJob")', 'sessionStorage.removeItem("wbUpgradeJob")',
                           "'X-WB-Upgrade-ID': job", "processed.toLocaleString()"):
                self.assertIn(marker, text)
            for forbidden in ("private-secret", "http://", "https://", "<script src", "innerHTML"):
                self.assertNotIn(forbidden, text)
            for path in ("/settings/gateway/wizard", "/settings", "/usage", "/upgrade/progress/",
                         "/v1/chat/completions", "/%2e%2e/", "/favicon.ico"):
                code, _, raw = fetch(server, path)
                self.assertEqual((code, raw), (404, b"{}"))
            for method in ("POST", "PUT", "DELETE", "OPTIONS", "HEAD", "TRACE", "PRIVATE"):
                code, _, raw = fetch(server, "/upgrade/progress?private-secret", method)
                self.assertEqual(code, 405)
                self.assertNotIn(b"private", raw)
        self.assertEqual(calls, [])
        self.assertEqual(stderr.getvalue(), "")

    def test_release_with_idle_browser(self):
        with patch.object(socket, "getfqdn", side_effect=AssertionError("reverse DNS")):
            with self.assertRaisesRegex(RuntimeError, "stop"):
                with progress.serving(HOST, 0, lambda: dict(phase="done", percent=100)) as server:
                    host, port = server.server_address
                    idle = socket.create_connection((host, port), 2)
                    self.addCleanup(idle.close)
                    idle.sendall(b"GET / HTTP/1.1\r\n")
                    self.assertEqual(fetch(server, "/health")[0], 200)
                    started = time.monotonic()
                    raise RuntimeError("stop")
            self.assertLess(time.monotonic() - started, 1)
            self.assertEqual(server.fileno(), -1)
            with socket.socket() as replacement:
                if os.name != "nt":
                    replacement.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                replacement.bind((host, port))
                replacement.listen()


if __name__ == "__main__":
    unittest.main()
