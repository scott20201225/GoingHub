"""Focused checks for the legacy Handler entry points and management services."""
import ast
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

import wb_management_settings as settings
import wb_management_tasks as tasks
import wb_proxy as proxy
import wb_settings


class ManagementModules(unittest.TestCase):
    def test_modules_packaged_without_launcher_imports(self):
        manifest = (ROOT / "release/portable.txt").read_text(encoding="utf8").splitlines()
        modules = list((ROOT / "backend").glob("wb_management*.py"))
        self.assertTrue(modules)
        for path in modules:
            with self.subTest(module=path.name):
                self.assertEqual(manifest.count(path.name), 1)
                for node in ast.walk(ast.parse(path.read_text(encoding="utf8"))):
                    if isinstance(node, ast.Import):
                        self.assertNotIn("wb_proxy", [alias.name for alias in node.names])
                    elif isinstance(node, ast.ImportFrom):
                        self.assertNotEqual(node.module, "wb_proxy")

    def test_invalid_group_stops_after_error_writer_returns_none(self):
        # Real HTTP errors are written in place, unlike many tuple-returning fakes.
        with tempfile.TemporaryDirectory() as directory:
            app = SimpleNamespace(ACCOUNTS_DIR=directory, API_KEY=None,
                                  SCHEDULER=Mock(), runtime_settings_view=Mock())
            handler = Mock()
            handler._error.return_value = None
            payload = {"auth_disabled": True, "enable_anthropic_messages": "invalid",
                       "api_key": "synthetic-later-key", "restart_scheduler": True}
            result = settings.apply_options(app, handler, payload, {})
            self.assertIsNone(result)
            self.assertTrue(wb_settings.load(directory)["auth_disabled"])
            self.assertNotIn("api_key", wb_settings.load(directory))
            self.assertEqual(handler._error.call_args.args[0], 400)
            self.assertIsNone(app.API_KEY)
            app.SCHEDULER.stop.assert_not_called()
            app.runtime_settings_view.assert_not_called()
            handler._json.assert_not_called()

    def test_key_write_uses_injected_state_and_never_echoes_secret(self):
        with tempfile.TemporaryDirectory() as directory:
            app = SimpleNamespace(ACCOUNTS_DIR=directory, API_KEY=None,
                                  API_KEY_FILE_SET=False, runtime_settings_view=lambda: {})
            handler = Mock()
            settings.apply_options(app, handler, {"api_key": "  fixture-key  "}, {})
            self.assertEqual(app.API_KEY, "fixture-key")
            self.assertTrue(app.API_KEY_FILE_SET)
            handler._json.assert_called_once_with(200, {"api_key_set": True})

    def test_legacy_unbound_routes_see_live_pool_and_realm(self):
        request = Mock()
        request._error.return_value = 503
        request._route_accounts_import.return_value = 200
        request._key_realm.return_value = ""
        with patch.object(proxy, "POOL", None), patch.object(proxy, "CURRENT_REALM", "cn"):
            self.assertEqual(proxy.Handler._handle_accounts(request, "/accounts/import", []), 503)
            self.assertEqual(proxy.Handler._agents_realm(request), "cn")
            self.assertEqual(proxy.Handler._agents_realm(request, {"realm": "intl"}), "intl")
            proxy.POOL = object()
            self.assertEqual(proxy.Handler._handle_accounts(request, "/accounts/import", []), 200)
            request._route_accounts_import.assert_called_once_with({"data": []})

    def test_panel_gate_precedes_provider_and_usage_access(self):
        request = Mock()
        request._panel_ok.return_value = False
        request._error.side_effect = lambda status, *_: status
        with patch.object(proxy.wb_codearts, "load_config") as ca, \
                patch.object(proxy.wb_raccoon, "load_config") as rc, \
                patch.object(proxy.wb_external_api, "list_keys") as keys, \
                patch.object(proxy.wb_usage_io, "usage_disk_bytes") as usage:
            self.assertEqual(proxy.Handler._handle_codearts(request, "/codearts/test", {}), 401)
            self.assertEqual(proxy.Handler._handle_raccoon(request, "/raccoon/test", {}), 401)
            self.assertEqual(proxy.Handler._get_external_keys(request), 401)
            self.assertEqual(proxy.Handler._get_usage_retention(request), 401)
            for read in (ca, rc, keys, usage):
                read.assert_not_called()

    def test_slot_validation_skips_persistence(self):
        request = Mock()
        request._error.side_effect = lambda status, *_: status
        with patch.object(wb_settings, "set_proxy_slots") as save:
            status = proxy.Handler._handle_proxy_slots(request, "/proxy/slots/save", {"slots": {}})
            self.assertEqual(status, 400)
            save.assert_not_called()

    def test_task_result_uses_panel_writer(self):
        request = Mock()
        with patch.object(proxy, "POOL", None):
            proxy.Handler._route_tasks_claim(request, {})
        request._json_panel.assert_called_once()
        self.assertFalse(request._json_panel.call_args.args[1]["ok"])
        request._json.assert_not_called()
        # Task logic is also usable without constructing an HTTP handler.
        result = tasks.tasks_run(SimpleNamespace(POOL=None), {})
        self.assertFalse(result["ok"])


if __name__ == "__main__":
    unittest.main()
