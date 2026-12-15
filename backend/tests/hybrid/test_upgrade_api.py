"""Offline launcher API tests: actual dispatch and session checks, mock storage and IPC."""
import os
from pathlib import Path
import sys
from http.client import HTTPMessage
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
import wb_gateway_manager as manager
import wb_http_auth as auth
import wb_http_dispatch as dispatch
import wb_management_http as management


BASE = "/settings/gateway"
NEXT = BASE + "/next-engine"
HOST = "127.0.0.1:31234"
RESTART = (200, {"ok": True, "restart_required": True})


class Handler(management.ManagementRoutes, auth.RequestAuth, dispatch.GatewayDispatch):
    def __init__(self):
        self.headers = HTTPMessage()
        self.headers["Host"] = HOST
        self.headers["Origin"] = "http://" + HOST
        self.headers["X-Panel-Token"] = "fixture-session"
        self._payload_or_error = Mock(return_value={"engine": "python"})

    def _apply_pinned_route(self):
        return True

    def _json(self, status, body):
        return status, body

    def _error(self, status, message, kind="server_error"):
        return status, {"message": message, "type": kind}

    def post(self, path=NEXT):
        self.path = path
        return self.do_POST()

    def get(self):
        self.path = BASE
        return self.do_GET()


class UpgradeAPI(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"WB_UPGRADE_LAUNCH": "1", "WB_UPGRADE_MODE": "go"}))
        self.upgrade = Mock()
        self.upgrade.select.return_value = None
        self.enterContext(patch.dict(sys.modules, {"wb_upgrade": self.upgrade}))
        self.control = SimpleNamespace(managed_panel=True, panel_action=Mock(return_value=None))
        self.app = SimpleNamespace(
            ACCOUNTS_DIR="fixture-accounts", USAGE_DIR="fixture-usage", USAGE_LOG="fixture-log",
            _ip_blacklist_networks=tuple, _CHAT_PATHS=(), BODYLESS_PANEL_POSTS=(), MCP_PATH="/mcp", log=Mock(),
            _HYBRID_CONTROL=self.control, _HYBRID_SUPERVISOR=None,
            Handler=SimpleNamespace(server_version="fixture"),
            PANEL=SimpleNamespace(valid=lambda token: token == "fixture-session"))
        for module in (auth, dispatch, management):
            self.enterContext(patch.object(module, "app", self.app, create=True))
        self.enterContext(patch.object(manager.wb_gateway_stats, "ProcessStats"))
        self.enterContext(patch.object(manager.wb_ledger, "store", return_value=None))
        self.enterContext(patch.object(manager.wb_chat_scheduling, "live", return_value={}))
        self.enterContext(patch.object(manager, "configured", return_value={
            "mode": "python", "routes": [], "fallback": False}))
        self.save_old = self.enterContext(patch.object(manager.wb_settings, "save_gateway_mode"))
        self.manager = self.app._GATEWAY_MANAGER = manager.Manager(self.app, SimpleNamespace())
        self.manager.binary = Mock(return_value=True)
        self.manager.stats.sample.return_value = {}
        self.manager.override = ""
        self.manager.state = "running"
        self.handler = Handler()

    def test_status_optional(self):
        info = {"enabled": True, "mode": "go", "next": "python", "locked": False}
        self.upgrade.status.return_value = info
        code, data = self.handler.get()
        self.assertEqual((code, data["upgrade"]), (200, info))
        self.upgrade.status.assert_called_once_with("fixture-accounts", "fixture-usage")
        self.upgrade.status.return_value = None
        self.assertNotIn("upgrade", self.handler.get()[1])
        del os.environ["WB_UPGRADE_LAUNCH"]
        self.upgrade.status.reset_mock()
        self.assertNotIn("upgrade", self.handler.get()[1])
        self.upgrade.status.assert_not_called()

    def test_panel_auth_before_body_and_state(self):
        del self.handler.headers["X-Panel-Token"]
        self.handler.headers["Authorization"] = "Bearer fixture-session"
        self.assertEqual(self.handler.get()[0], 401)
        self.assertEqual(self.handler.post(NEXT + "?token=fixture-session")[0], 401)
        self.assertEqual(self.handler.post(BASE)[0], 401)
        self.handler._payload_or_error.assert_not_called()
        self.upgrade.status.assert_not_called()
        self.upgrade.select.assert_not_called()
        self.control.panel_action.assert_not_called()

    def test_same_origin_required(self):
        for origin in (None, "null", "http://localhost:31234", "http://127.0.0.1:31235",
                       "http://" + HOST + "/path", "https://" + HOST, "http://" + HOST + "@other"):
            with self.subTest(origin=origin):
                h = Handler()
                del h.headers["Origin"]
                if origin is not None:
                    h.headers["Origin"] = origin
                h.headers["X-Forwarded-Host"] = "localhost:31234"
                self.assertEqual(h.post()[0], 403)
                h._payload_or_error.assert_not_called()
        for name, value in (("Origin", "http://" + HOST), ("Host", HOST),
                            ("Sec-Fetch-Site", "cross-site")):
            h = Handler()
            h.headers[name] = value
            self.assertEqual(h.post()[0], 403)
        self.upgrade.select.assert_not_called()
        self.control.panel_action.assert_not_called()

    def test_launcher_and_legacy_are_exclusive(self):
        legacy = dict(mode="python", apply=False, fallback=False, generation=0)
        self.handler._payload_or_error.return_value = legacy
        self.assertEqual(self.handler.post(BASE)[0], 409)
        self.save_old.assert_not_called()
        os.environ["WB_UPGRADE_LAUNCH"] = "0"
        self.assertEqual(self.handler.post(BASE)[0], 200)
        self.save_old.assert_called_once()
        self.handler._payload_or_error.return_value = {"engine": "python"}
        self.assertEqual(self.handler.post()[0], 409)
        self.upgrade.select.assert_not_called()
        self.control.panel_action.assert_not_called()

    def test_exact_engine_only(self):
        for body in ({}, [], {"engine": "native"}, {"engine": " GO "}, {"engine": True},
                     {"engine": []}, {"engine": "python", "apply": True}):
            with self.subTest(body=body):
                self.handler._payload_or_error.return_value = body
                self.assertEqual(self.handler.post()[0], 400)
        self.upgrade.select.assert_not_called()
        self.control.panel_action.assert_not_called()

    def test_select_then_one_click_rollback(self):
        order = Mock()
        order.attach_mock(self.upgrade.select, "save")
        order.attach_mock(self.control.panel_action, "ipc")
        self.handler.headers["Sec-Fetch-Site"] = "same-origin"
        self.assertEqual(self.handler.post(), (200, dict(ok=True, restart_required=False, switching=True)))
        self.assertEqual(order.mock_calls, [
            call.save("fixture-accounts", "fixture-usage", "python"), call.ipc("switch-python")])
        self.save_old.assert_not_called()

    def test_save_only(self):
        for mode, engine, managed in (("go", "go", True), ("python", "go", True),
                                      ("python", "python", True), ("go", "python", False)):
            with self.subTest(mode=mode, engine=engine, managed=managed):
                os.environ["WB_UPGRADE_MODE"] = mode
                self.control.managed_panel = managed
                self.handler._payload_or_error.return_value = {"engine": engine}
                self.upgrade.select.reset_mock()
                self.assertEqual(self.handler.post(), RESTART)
                self.upgrade.select.assert_called_once_with("fixture-accounts", "fixture-usage", engine)
        self.app._HYBRID_CONTROL = None
        self.assertEqual(self.handler.post(), RESTART)
        self.control.panel_action.assert_not_called()

    def test_ipc_failure_keeps_saved_choice(self):
        for exc in (TimeoutError("secret"), ValueError("secret"), ConnectionError("secret")):
            self.control.panel_action.side_effect = exc
            self.upgrade.select.reset_mock()
            self.assertEqual(self.handler.post(), RESTART)
            self.upgrade.select.assert_called_once_with("fixture-accounts", "fixture-usage", "python")
        self.assertEqual(self.control.panel_action.call_count, 3)

    def test_selection_and_status_errors_are_redacted(self):
        for exc, code in ((ValueError("secret-path"), 409), (OSError("secret-path"), 503)):
            self.upgrade.select.side_effect = self.upgrade.status.side_effect = exc
            reply = self.handler.post()
            self.assertEqual(reply[0], code)
            status = self.handler.get()
            self.assertEqual(status[0], 503)
            self.assertNotIn("secret-path", repr((reply, status, self.app.log.mock_calls)))
        self.control.panel_action.assert_not_called()

    def test_https_reverse_proxy_same_origin(self):
        self.handler._payload_or_error.return_value = {"engine": "go"}
        for extra in ({"Sec-Fetch-Site": "same-origin"}, {"X-Forwarded-Proto": "https"}):
            with self.subTest(extra=extra):
                h = Handler()
                h._payload_or_error.return_value = {"engine": "go"}
                h.headers.replace_header("Host", "wb.example.com")
                h.headers.replace_header("Origin", "https://wb.example.com")
                for k, v in extra.items():
                    h.headers[k] = v
                self.assertEqual(h.post(), RESTART)
        for bad in ({"Origin": "https://wb.example.com", "Sec-Fetch-Site": "same-site"},
                    {"Origin": "https://evil.example.com", "Sec-Fetch-Site": "same-origin"}):
            with self.subTest(bad=bad):
                h = Handler()
                h._payload_or_error.return_value = {"engine": "go"}
                h.headers.replace_header("Host", "wb.example.com")
                for k, v in bad.items():
                    if k in h.headers:
                        h.headers.replace_header(k, v)
                    else:
                        h.headers[k] = v
                self.assertEqual(h.post()[0], 403)


if __name__ == "__main__":
    unittest.main()
