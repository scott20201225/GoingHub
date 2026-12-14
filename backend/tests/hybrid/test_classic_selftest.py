"""Panel probes against synthetic accounts, loopback gateways and mock chat only."""
import json
import os
import socket
import sys
import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
import wb_gateway_selftest as probe

if __package__:
    from .test_compatibility import sandbox, request, events, MODEL, KEY, gateway_binary_path
else:
    from test_compatibility import sandbox, request, events, MODEL, KEY, gateway_binary_path


PATH = "/settings/gateway/selftest"
BODY = dict(model=MODEL, realm="cn", key_id="k_test_1")


class ClassicSelftest(unittest.TestCase):
    def check_engine(self, engine, routes=None, legacy=False):
        with sandbox(engine, native=routes, legacy=legacy) as (gw, upstream):
            if legacy:
                (Path(gw.usage_dir) / "usage.jsonl").write_bytes(
                    b'{"at":1700000000,"realm":"cn","model":"mock","total_tokens":7}\n')
            with gw:
                self.run_checks(gw, engine, legacy)

    def run_checks(self, gw, engine, legacy):
        auth = {"Origin": gw.base_url, "X-Panel-Token": gw._panel_login()}
        self.assertEqual(request(gw, PATH, BODY)[0], 401)
        self.assertFalse(request(gw, PATH, dict(BODY, key_id="unknown"), auth)[1]["ok"])
        if not legacy:
            self.assertEqual(events(gw), [])
        code, result = request(gw, PATH, BODY, auth)
        self.assertEqual(code, 200, result)
        self.assertNotIn(KEY, json.dumps(result))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["engine"], "python" if engine == "python" else "native")
        self.assertEqual([c["name"] for c in result["checks"]],
                         ["Chat Completions", "SSE", "Responses", "Messages", "SQLite"])
        self.assertEqual(result["checks"][-1]["skipped"], legacy)
        if not legacy:
            self.assertEqual(result["checks"][-1]["detail"], "4/4")
            self.assertEqual(len(events(gw)), 4)

    def test_python(self):
        self.check_engine("python")

    @unittest.skipUnless(Path(gateway_binary_path()).is_file(), "requires existing Go gateway")
    def test_m8(self):
        self.check_engine("go", ["chat", "responses", "messages"])

    @unittest.skipUnless(Path(gateway_binary_path()).is_file(), "requires existing Go gateway")
    def test_m8_partial(self):
        self.check_engine("go", ["messages"])

    def test_legacy(self):
        self.check_engine("python", legacy=True)


@contextmanager
def local_server():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.server.calls.append((self.path, self.headers.get("Authorization")))
            self.send_response(307)
            self.send_header("Location", self.server.redirect)
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.calls = []
        server.redirect = "/do-not-follow"
        thread = threading.Thread(target=server.serve_forever, args=(.02,), daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def manager_for(listener):
    proxy = SimpleNamespace(configured_keys=lambda: [dict(id="test", key=KEY, enabled=True)],
                            _HYBRID_CONTROL=None, _HYBRID_SUPERVISOR=None,
                            USAGE_LOG="mock.jsonl", _anthropic_messages_enabled=lambda: False)
    return SimpleNamespace(p=proxy, listener=listener, lock=threading.Condition(),
                           state="running", running="python")


class LocalOnly(unittest.TestCase):
    def test_no_proxy_redirect_or_secret_in_result(self):
        with local_server() as server, local_server() as trap:
            url = "http://127.0.0.1:%d" % trap.server_port
            server.redirect = url + "/capture"
            with patch.dict(os.environ, {"HTTP_PROXY": url, "http_proxy": url, "ALL_PROXY": url,
                                         "no_proxy": "", "NO_PROXY": ""}):
                result = probe.run(manager_for(server), MODEL, "cn", "test")
            self.assertFalse(result["ok"])
            self.assertEqual(result["checks"][0]["detail"], "HTTP 307")
            self.assertNotIn(KEY, json.dumps(result))
            self.assertEqual(server.calls, [("/v1/chat/completions", "Bearer " + KEY)])
            self.assertEqual(trap.calls, [])

    def test_unverified_connection_sends_no_http(self):
        with local_server() as server:
            manager = manager_for(server)
            with patch.object(probe, "_owns_peer", return_value=False) as check:
                result = probe.run(manager, MODEL, "cn", "test")
            self.assertTrue(check.called)
            self.assertFalse(result["ok"])
            self.assertEqual(server.calls, [])

    def test_wrong_process_and_nonlocal_host(self):
        with local_server() as server, local_server() as private:
            manager = manager_for(private)
            manager.running = "native"
            control = manager.p._HYBRID_CONTROL = SimpleNamespace(independent=False)
            args = SimpleNamespace(host="127.0.0.1", port=server.server_port)
            child = SimpleNamespace(pid=2147483647, poll=lambda: None)
            manager.p._HYBRID_SUPERVISOR = SimpleNamespace(
                args=args, proc=child, internal_server=private, control=control)
            self.assertFalse(probe.run(manager, MODEL, "cn", "test")["ok"])
            args.host = "example.invalid"
            with patch.object(socket, "create_connection") as connect:
                self.assertFalse(probe.run(manager, MODEL, "cn", "test")["ok"])
                connect.assert_not_called()
            self.assertEqual(server.calls, [])
            self.assertEqual(private.calls, [])

    def test_stale_listener_during_verification(self):
        with local_server() as server:
            manager = manager_for(server)
            def switched(*args):
                manager.state = "draining"
                return True
            with patch.object(probe, "_owns_peer", side_effect=switched):
                self.assertFalse(probe.run(manager, MODEL, "cn", "test")["ok"])
            self.assertEqual(server.calls, [])

    def test_disabled_messages_and_truncated_stream(self):
        chunk = b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
        self.assertFalse(probe._valid_reply("chat", True, chunk))
        self.assertFalse(probe._valid_reply("chat", True, b"data: [DONE]\n\n"))
        self.assertFalse(probe._valid_reply("responses", False, b'{"output_text":"x","status":"failed"}'))
        replies = [(200, b'{"choices":[{"message":{"content":"ok"}}]}'),
                   (200, chunk + b"data: [DONE]\n\n"), (200, b'{"output_text":"ok"}')]
        with local_server() as server, patch.object(probe, "_local_post", side_effect=replies):
            result = probe.run(manager_for(server), MODEL, "cn", "test")
            self.assertTrue(result["ok"], result)
            self.assertTrue(result["checks"][3]["skipped"])
