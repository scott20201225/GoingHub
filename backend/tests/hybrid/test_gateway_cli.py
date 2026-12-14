"""Exercise the LAN banner with in-memory settings and no listener."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
import wb_gateway_cli as cli
import wb_http_access as access
import wb_settings


class LanBanner(unittest.TestCase):
    key = "wb-fake-1234567890-secret"
    directory = "custom-store"

    def banner(self, settings, *, generated=False, host="0.0.0.0", upgrade=False):
        output = StringIO()
        runtime = SimpleNamespace(
            API_KEY=self.key, ACCOUNTS_DIR=self.directory, PRODUCT_CONFIG_CACHE="",
            POOL=SimpleNamespace(accounts=[]), current_account=lambda: None,
            _ensure_pools=lambda: (None, None), CURRENT_REALM="intl", IS_WINDOWS=False,
            local_ip_addresses=lambda: ["192.0.2.10"], log=lambda line: print(line, file=sys.stderr),
            configured_keys=access.configured_keys, identify_key=access.identify_key,
            auth_required=access.auth_required,
        )
        with patch.object(cli, "app", runtime, create=True), \
                patch.object(access, "app", runtime, create=True), \
                patch.object(wb_settings, "load", return_value=settings), \
                patch.dict(os.environ, WB_UPGRADE_LAUNCH="1" if upgrade else "0"), \
                redirect_stdout(output), redirect_stderr(output):
            cli._log_startup_summary(SimpleNamespace(host=host, port=12345), generated)
        text = output.getvalue()
        self.assertNotIn(self.key, text)
        self.assertNotIn("?key=", text)
        self.assertNotIn("key already included", text)
        return text

    def test_generated_and_reused_key_location(self):
        settings = {}
        for generated in (True, False):
            with self.subTest(generated=generated), \
                    patch.object(wb_settings, "load", return_value=settings), \
                    patch.object(wb_settings, "save") as save:
                self.key, created = wb_settings.ensure_launcher_key(self.directory)
                self.assertEqual(created, generated)
                self.assertEqual(save.call_count, int(generated))
                text = self.banner(settings, generated=created)
                self.assertIn(wb_settings.settings_path(self.directory), text)
                self.assertIn("launcher_key", text)
                self.assertIn("http://192.0.2.10:12345/v1", text)
                self.assertIn("Dashboard : http://192.0.2.10:12345/", text)

    def test_explicit_key_does_not_point_to_stale_file(self):
        text = self.banner({"launcher_key": "old"})
        self.assertNotIn("launcher_key", text)
        self.assertIn("API_KEY", text)

    def test_panel_and_revoked_keys_override_launcher(self):
        for keys in ([], [{"key": "panel-test-key"}], [{"key": "测试密钥"}]):
            with self.subTest(keys=keys):
                text = self.banner({"launcher_key": self.key, "api_keys": keys},
                                   generated=True, upgrade=True)
                self.assertNotIn("panel-test-key", text)
                self.assertNotIn("测试密钥", text)
                self.assertNotIn("launcher_key", text)
                self.assertIn("dashboard", text)

    def test_memory_only_key(self):
        text = self.banner({}, generated=True)
        self.assertIn("temporary", text)
        self.assertNotIn("launcher_key", text)

    def test_disabled_auth_and_loopback(self):
        cfg = {"launcher_key": self.key, "auth_disabled": True}
        self.assertNotIn("launcher_key", self.banner(cfg))
        self.assertNotIn("LAN MODE", self.banner(cfg, host="127.0.0.1"))
