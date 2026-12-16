"""Offline wizard contract through the real panel route and session checks."""
from http.client import HTTPMessage
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
import wb_http_auth as auth
import wb_http_dispatch as dispatch
import wb_management_http as management
import wb_management_settings as settings
import wb_wizard as wizard_service


PATH = "/settings/gateway/wizard"
HOST = "127.0.0.1:32199"
REPORT = dict(state="done", storage="sqlite", reason="ready", accounts=2,
              requests=41, tokens=4500, credit=7.25, backup="fixture.zip",
              phase="done", percent=100, processed=41, total=41)


class Handler(management.ManagementRoutes, auth.RequestAuth, dispatch.GatewayDispatch):
    def __init__(self):
        self.path = PATH
        self.headers = HTTPMessage()
        self.headers["Host"] = HOST
        self.headers["X-Panel-Token"] = "panel-session"
        self.server = SimpleNamespace(managed_panel=False)
        self._payload_or_error = Mock(return_value={"action": "start"})

    def _apply_pinned_route(self):
        return True

    def _json(self, code, data):
        return code, data

    def _error(self, code, message, kind="server_error"):
        return code, {"message": message, "type": kind}


class WizardAPI(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"WB_WIZARD_ENABLED": "1"}))
        self.wizard = Mock(spec=["view", "decide"])
        self.enterContext(patch.dict(sys.modules, {"wb_wizard": self.wizard}))
        self.app = SimpleNamespace(
            ACCOUNTS_DIR="fixture-accounts", USAGE_DIR="fixture-usage",
            _GATEWAY_MANAGER=object(), _ip_blacklist_networks=tuple, _CHAT_PATHS=(),
            BODYLESS_PANEL_POSTS=(), MCP_PATH="/mcp", log=Mock(),
            PANEL=SimpleNamespace(valid=lambda token: token == "panel-session"))
        for mod in (auth, dispatch, management):
            self.enterContext(patch.object(mod, "app", self.app, create=True))
        self.h = Handler()

    def test_view_nullable_without_origin(self):
        for result in (None, dict(REPORT, state="offer", storage="jsonl", phase="check"),
                       dict(REPORT, state="failed", phase="failed", reason="interrupted")):
            with self.subTest(result=result):
                self.wizard.view.reset_mock()
                self.wizard.view.return_value = result
                self.assertEqual(self.h.do_GET(), (200, {"ok": True, "wizard": result}))
                self.wizard.view.assert_called_once_with(self.app.ACCOUNTS_DIR, self.app.USAGE_DIR)
        self.h._payload_or_error.assert_not_called()
        self.wizard.decide.assert_not_called()

    def test_all_actions_and_start_snapshot(self):
        self.h.headers["Origin"] = "http://" + HOST
        self.h.headers["Sec-Fetch-Site"] = "same-origin"
        for action, state in (("later", "later"), ("keep", "kept"), ("start", "running"),
                              ("convert_python", "running"), ("dismiss", None), ("review", "offer")):
            with self.subTest(action=action):
                result = dict(REPORT, state=state) if state else None
                if action in ("start", "convert_python"):
                    result.update(storage="jsonl", percent=15, processed=6, phase="backup")
                self.wizard.decide.reset_mock()
                self.wizard.decide.return_value = result
                self.h._payload_or_error.return_value = {"action": action}
                self.assertEqual(self.h.do_POST(), (200, {"ok": True, "wizard": result}))
                self.wizard.decide.assert_called_once_with(
                    self.app.ACCOUNTS_DIR, self.app.USAGE_DIR, action, self.app._GATEWAY_MANAGER)
        self.wizard.view.assert_not_called()

    def test_managed_go_report_can_be_read_and_dismissed(self):
        self.h.server.managed_panel = True
        self.app._HYBRID_CONTROL = SimpleNamespace(managed_panel=True)
        os.environ["WB_UPGRADE_MODE"] = "go"
        # Use the real wizard transition with only its persistence mocked.
        # Go mode may acknowledge a report even when engine selection is locked.
        os.environ["WB_UPGRADE_LOCKED"] = "1"
        self.enterContext(patch.dict(sys.modules, {"wb_wizard": wizard_service}))
        state = dict(REPORT, job="private-job-id")
        self.enterContext(patch.object(wizard_service, "_read", return_value=state))
        write = self.enterContext(patch.object(wizard_service, "_write"))
        self.assertEqual(self.h.do_GET(), (200, {"ok": True, "wizard": REPORT}))
        self.h.headers["Origin"] = "http://" + HOST
        self.h._payload_or_error.return_value = {"action": "dismiss"}
        self.assertEqual(self.h.do_POST(), (200, {"ok": True, "wizard": None}))
        write.assert_called_once_with(self.app.ACCOUNTS_DIR, state)
        self.assertEqual(state["state"], "closed")
        self.assertEqual(self.h.do_GET(), (200, {"ok": True, "wizard": None}))

    def test_panel_token_required_before_read_or_write(self):
        del self.h.headers["X-Panel-Token"]
        self.h.headers["Origin"] = "http://" + HOST
        self.h.headers["Authorization"] = "Bearer panel-session"
        self.h.path = PATH + "?token=panel-session"
        for managed in (False, True):
            self.h.server.managed_panel = managed
            self.assertEqual(self.h.do_GET()[0], 401)
            self.assertEqual(self.h.do_POST()[0], 401)
        self.h._payload_or_error.assert_not_called()
        self.assertFalse(self.wizard.mock_calls)

    def test_origin_checked_before_body(self):
        origin = "http://" + HOST
        for origins, site in (([], None), (["null"], None), (["https://" + HOST], None),
                              (["http://127.0.0.1:32200"], None), ([origin, origin], None),
                              ([origin], "cross-site"), (["http://foreign.invalid"], "same-origin")):
            with self.subTest(origins=origins, site=site):
                h = Handler()
                for value in origins:
                    h.headers["Origin"] = value
                if site:
                    h.headers["Sec-Fetch-Site"] = site
                h.headers["X-Forwarded-Host"] = "foreign.invalid"
                self.assertEqual(h.do_POST()[0], 403)
                h._payload_or_error.assert_not_called()
        self.wizard.decide.assert_not_called()

    def test_reject_invalid_action_and_extra_fields(self):
        self.h.headers["Origin"] = "http://" + HOST
        for data in ({}, [], {"action": "START"}, {"action": "later "}, {"action": []},
                     {"action": None}, {"action": "start", "accounts": "other"}):
            self.h._payload_or_error.return_value = data
            self.assertEqual(self.h.do_POST()[0], 400)
        self.h._payload_or_error.return_value = None  # parser has already sent the error
        self.assertIsNone(self.h.do_POST())
        self.wizard.decide.assert_not_called()

    def test_conflicts_and_unexpected_errors_redacted(self):
        self.h.headers["Origin"] = "http://" + HOST
        for exc, code in ((ValueError, 409), (OSError, 503), (RuntimeError, 503)):
            for method, target in ((self.h.do_GET, self.wizard.view), (self.h.do_POST, self.wizard.decide)):
                with self.subTest(error=exc, method=method.__name__):
                    target.side_effect = exc("private-fixture-path")
                    reply = method()
                    self.assertEqual(reply[0], code)
                    self.assertNotIn("private-fixture-path", repr((reply, self.app.log.mock_calls)))

    def test_settings_flag_exact_env_match(self):
        # Exercise the real settings dictionary without inspecting local accounts.
        for name in ("wb_settings", "wb_ledger", "wb_chat_scheduling", "wb_pool_scope",
                     "wb_identity", "wb_raccoon", "wb_codearts", "wb_upstream_pool", "wb_webprompts"):
            self.enterContext(patch.object(settings, name, MagicMock()))
        panel = MagicMock()
        self.app.runtime_settings_view = lambda: settings.panel_options(panel)
        self.h.path = "/settings"
        for value in (None, "0", "true", "1"):
            if value is None:
                os.environ.pop("WB_WIZARD_ENABLED", None)
            else:
                os.environ["WB_WIZARD_ENABLED"] = value
            code, body = self.h.do_GET()
            self.assertEqual(code, 200)
            self.assertIs(body["gateway_wizard"], value == "1")
        self.assertFalse(self.wizard.mock_calls)

    def test_onboarding_get_and_validation(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            a, u = Path(tmp) / "a", Path(tmp) / "u"
            a.mkdir()
            u.mkdir()
            self.app.ACCOUNTS_DIR = str(a)
            self.app.USAGE_DIR = str(u)
            self.enterContext(patch.dict(sys.modules, {"wb_wizard": wizard_service}))
            self.h.path = "/settings/gateway/onboarding"
            code, body = self.h.do_GET()
            self.assertEqual(code, 200)
            self.assertTrue(body["ok"])
            self.assertFalse(body["onboarding"]["required"])
            self.assertEqual(body["onboarding"]["recommended_engine"], wizard_service.recommended_engine())

            del self.h.headers["X-Panel-Token"]
            self.assertEqual(self.h.do_GET()[0], 401)
            self.assertEqual(self.h.do_POST()[0], 401)
            self.h.headers["X-Panel-Token"] = "panel-session"
            self.assertEqual(self.h.do_POST()[0], 403)
            self.h.headers["Origin"] = "http://" + HOST
            for bad in ({}, {"action": "unknown"}, {"action": "dismiss", "extra": 1},
                        {"action": "choose_python", "convert_sqlite": "yes"},
                        {"action": "choose_go", "convert_sqlite": True}):
                self.h._payload_or_error.return_value = bad
                self.assertEqual(self.h.do_POST()[0], 400, bad)

            # Choosing Python on existing JSONL saves server confirmation and forbids repeat SQLite conversion.
            (u / "usage.jsonl").write_text('{"at":123,"total_tokens":5}\n', encoding="utf8")
            self.h._payload_or_error.return_value = {"action": "choose_python", "convert_sqlite": False}
            code, body = self.h.do_POST()
            self.assertEqual(code, 200, body)
            self.assertTrue(body["onboarding"]["confirmed"])
            self.assertEqual(body["onboarding"]["confirmed_engine"], "python")
            self.assertFalse(body["onboarding"]["required"])

            # Existing sqlite must reject convert_sqlite=True (forbid repeat conversion).
            (u / "usage.jsonl").unlink()
            (u / "ledger.sqlite3").write_bytes(b"sqlite")
            self.h._payload_or_error.return_value = {"action": "choose_python", "convert_sqlite": True}
            code, body = self.h.do_POST()
            self.assertEqual(code, 409, body)
            self.assertEqual(body["message"], "already_sqlite")


if __name__ == "__main__":
    unittest.main()
