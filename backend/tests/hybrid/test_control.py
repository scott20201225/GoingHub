"""Regression checks for the supervisor and Python side of the IPC boundary."""
import contextlib
import email.message
import os
import tempfile
import threading
import socket
from unittest.mock import Mock
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import _harness  # places the isolated checkout on sys.path
import wb_gateway_control as control
import wb_gateway_supervisor as supervisor
import wb_proxy as proxy


class FakeRequest:
    def __init__(self):
        self.headers = email.message.Message()
        self.headers["X-WB-Internal-Token"] = "fixture"
        self.headers["X-WB-Internal-Epoch"] = "generation"
        self.client_address = ("127.0.0.1", 1234)
        self.path = "/settings"
        self.payload = dict(protocol_major=1, version=control.GATEWAY_VERSION,
                            epoch="generation", admin_url="http://127.0.0.1:12345")

    def _json(self, status, data):
        return status

    def _error(self, status, *args):
        return status

    def _payload_or_error(self):
        return self.payload


class ControlTests(unittest.TestCase):
    def setUp(self):
        self.req = FakeRequest()
        self.rpc = control.GatewayControl(proxy, "generation", ipc_token="fixture")

    def ready(self):
        return self.rpc.handle("POST", "/_internal/gateway/ready", self.req)

    def test_monitoring_uses_bounded_public_counters(self):
        raw = dict(ipc_calls=4, connections_reused=3, admin_url="private",
                   fallback_reasons={"other_route": 5, "private": 999},
                   transport_errors={"native_idle_timeout": 1})
        metrics = control._metrics(raw)
        self.assertNotIn("private", repr(metrics))
        self.assertEqual(metrics["fallback_reasons"], {"other_route": 5})
        self.assertEqual(metrics["connections_reused"], 3)
        for bad in (-1, 2**64, 0.1, True, "7"):
            with self.assertRaises(ValueError):
                control._metrics(dict(raw, ipc_calls=bad))

    def test_handshake(self):
        for key, value in [("epoch", None), ("epoch", "old"), ("protocol_major", 0),
                           ("version", "stale"), ("admin_url", "https://example.invalid")]:
            with self.subTest(field=key), patch.dict(self.req.payload, {key: value}):
                self.assertIn(self.ready(), (400, 409))
                self.assertFalse(self.rpc.ready_event.is_set())
        self.assertEqual(self.ready(), 200)
        self.assertEqual(self.ready(), 409)

    def test_missing_transport_identity(self):
        for header in ("X-WB-Internal-Token", "X-WB-Internal-Epoch"):
            self.req = FakeRequest()
            del self.req.headers[header]
            self.assertIn(self.ready(), (403, 409))
        self.assertFalse(self.rpc.ready_event.is_set())

    @patch.object(proxy, "_HYBRID_IPC_TOKEN", "fixture")
    def test_proxy_identity_is_per_message(self):
        check = proxy.Handler._accept_hybrid_request
        self.assertFalse(check(self.req))
        self.req.headers["X-WB-Client-IP"] = "192.0.2.1"
        self.assertTrue(check(self.req))
        self.assertEqual(self.req.client_address[0], "192.0.2.1")
        self.assertNotIn("X-WB-Internal-Token", self.req.headers)
        self.assertFalse(check(self.req))
        self.req = FakeRequest()
        self.req.headers["X-WB-Internal-Token"] = "duplicate"
        self.req.headers["X-WB-Client-IP"] = "192.0.2.1"
        self.assertFalse(check(self.req))

    def test_public_address(self):
        obj = SimpleNamespace(server=SimpleNamespace(server_address=("127.0.0.1", 9090)))
        sup = SimpleNamespace(internal_server=obj.server, args=SimpleNamespace(host="0.0.0.0", port=8788))
        with patch.object(proxy, "_HYBRID_SUPERVISOR", sup):
            self.assertEqual(proxy.Handler._public_address(obj), ("0.0.0.0", 8788))

    def test_outbound_compatibility_gate(self):
        self.rpc.native = Mock()
        self.rpc.native_routes = ["chat"]
        self.req.payload["capabilities"] = ["native_chat"]
        self.assertEqual(self.ready(), 409)
        self.req.payload["capabilities"].append("outbound_v1")
        self.assertEqual(self.ready(), 200)

    def test_legacy_routes_and_binary_discovery(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {}, clear=True):
            args = SimpleNamespace(gateway_engine=None)
            self.assertEqual(supervisor.resolve_native_routes(args, d), [])
            args.gateway_engine = "go"
            self.assertEqual(supervisor.resolve_native_routes(args, d), ["chat", "responses", "messages"])
            os.environ["WB_GATEWAY_NATIVE_ROUTES"] = ""
            self.assertEqual(supervisor.resolve_native_routes(args, d), [])
            args.gateway_native_routes = "messages,chat,chat"
            self.assertEqual(supervisor.resolve_native_routes(args, d), ["chat", "messages"])
            os.mkdir(os.path.join(d, "bin"))
            for system, machine, name in (("Windows", "AMD64", "windows-amd64.exe"),
                                          ("Linux", "aarch64", "linux-arm64"),
                                          ("Darwin", "x86_64", "darwin-amd64")):
                path = os.path.join(d, "bin", "wb-gateway-" + name)
                with open(path, "wb") as out:
                    out.write(b"fixture")
                with patch.object(supervisor.platform, "system", return_value=system), \
                        patch.object(supervisor.platform, "machine", return_value=machine):
                    self.assertEqual(supervisor.locate_gateway_binary(d), path)

    def test_engine_precedence(self):
        args = SimpleNamespace(gateway_engine=None)
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {}, clear=True):
            self.assertEqual(supervisor.resolve_engine(args, d), "python")
            os.environ["WB_GATEWAY_ENGINE"] = "go"
            self.assertEqual(supervisor.resolve_engine(args, d), "go")
            args.gateway_engine = "python"
            self.assertEqual(supervisor.resolve_engine(args, d), "python")

    def test_missing_binary_and_explicit_fallback(self):
        module = Mock()
        module.__file__ = proxy.__file__
        module.USAGE_BOARD = module.USAGE_DB = None
        module._USAGE_DB_LOCK = threading.Lock()
        args = SimpleNamespace(gateway_native_routes="chat")
        with patch("wb_ledger.store", return_value=Mock()), patch.dict(os.environ, {"WB_GATEWAY_BIN": "does-not-exist.invalid",
                                     "WB_GATEWAY_FALLBACK_PYTHON": "0"}):
            with self.assertRaises(SystemExit), patch("builtins.print"):
                supervisor.serve_hybrid(args, module)
            module._serve_forever_python.assert_not_called()
            os.environ["WB_GATEWAY_FALLBACK_PYTHON"] = "1"
            supervisor.serve_hybrid(args, module)
            module._serve_forever_python.assert_called_once_with(args)

    def test_bind_conflict(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            with self.assertRaises(OSError):
                supervisor._preflight_public_port(*sock.getsockname())

    def test_partial_start_closes_storage_and_listener(self):
        module = Mock()
        module.GatewayServer = proxy.GatewayServer
        module.Handler = proxy.Handler
        module.USAGE_BOARD = None
        module._USAGE_DB_LOCK = threading.Lock()
        db = module.USAGE_DB
        args = SimpleNamespace(host="127.0.0.1", port=_harness.free_port())
        sup = supervisor.HybridSupervisor(args, module, "does-not-exist.invalid", [])
        with self.assertRaises(SystemExit):
            sup.serve()
        self.assertEqual(sup.internal_server.fileno(), -1)
        self.assertTrue(sup._finished.is_set())
        self.assertEqual(module._HYBRID_IPC_TOKEN, "")
        db.close.assert_called_once_with()

    def test_internal_server_gate(self):
        from test_ingress import request
        with proxy.GatewayServer(("127.0.0.1", 0), proxy.Handler) as server:
            sup = SimpleNamespace(internal_server=server)
            with contextlib.ExitStack() as stack:
                for key, val in [("_HYBRID_SUPERVISOR", sup), ("_HYBRID_IPC_TOKEN", "fixture"),
                                 ("_HYBRID_CONTROL", self.rpc)]:
                    stack.enter_context(patch.object(proxy, key, val))
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                stack.callback(thread.join, 2)
                stack.callback(server.shutdown)
                for path in ["/health", "/settings", "/_internal/gateway/status"]:
                    self.assertEqual(request(server.server_port, path)[0], 404)
                self.assertEqual(request(server.server_port, "/panel/login", {})[0], 404)
                headers = dict(self.req.headers.items())
                self.assertEqual(request(server.server_port, "/_internal/gateway/hello",
                                         headers=headers)[0], 200)


if __name__ == "__main__":
    unittest.main()
