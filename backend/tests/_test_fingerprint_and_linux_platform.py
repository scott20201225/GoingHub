# -*- coding: utf-8 -*-
"""Tests for per-UID desktop fingerprint diversity & experimental CN Linux 5.11.8 platform."""
import os
import re
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND = os.path.join(ROOT, "backend")
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

import wb_accounts
import wb_fingerprint
import wb_identity
import wb_management_storage
import wb_settings

UUID_V7_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)


class FingerprintProfileTests(unittest.TestCase):
    def test_no_stale_584_and_deterministic_per_uid(self):
        fp1_a = wb_fingerprint.get_desktop_fingerprint("uid-alpha", "Alpha")
        fp1_b = wb_fingerprint.get_desktop_fingerprint("uid-alpha", "Alpha")
        self.assertEqual(fp1_a["ideVersion"], wb_identity.DESKTOP_VERSION_CN)
        self.assertEqual(fp1_a["extVersion"], wb_identity.DESKTOP_VERSION_CN)
        self.assertNotEqual(fp1_a["ideVersion"], "5.8.4")
        self.assertEqual(fp1_a["os"], "win32")
        self.assertEqual(fp1_a["arch"], "x64")
        for key in ("osVersion", "cpuCores", "memorySize", "machineId", "sessionId"):
            self.assertEqual(fp1_a[key], fp1_b[key])

    def test_hardware_diversity_across_accounts(self):
        profiles = set()
        for i in range(40):
            fp = wb_fingerprint.get_desktop_fingerprint(f"uid-acct-{i}")
            profiles.add((fp["osVersion"], fp["cpuCores"], fp["memorySize"]))
        self.assertGreater(len(profiles), 8)

    def test_darwin_and_linux_profiles(self):
        mac = wb_fingerprint.get_desktop_fingerprint("uid-mac", os_name="darwin")
        self.assertEqual(mac["os"], "darwin")
        self.assertEqual(mac["arch"], "arm64")
        self.assertTrue(mac["osVersion"].startswith("24."))

        lin = wb_fingerprint.get_desktop_fingerprint("uid-lin", os_name="linux")
        self.assertEqual(lin["os"], "linux")
        self.assertEqual(lin["arch"], "x64")
        self.assertEqual(lin["ideVersion"], wb_identity.LINUX_DESKTOP_VERSION_CN)
        self.assertEqual(lin["extVersion"], wb_identity.LINUX_DESKTOP_VERSION_CN)


class CnLinuxPlatformTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        wb_settings.set_upstream_config(self.dir, {
            "client_platform": "linux",
            "device_token": "v3:must-not-be-sent",
        })

    def tearDown(self):
        self.tmp.cleanup()

    def test_settings_validation_and_panel_exposure(self):
        cfg = wb_settings.upstream_config(self.dir)
        self.assertEqual(cfg["client_platform"], "linux")
        with self.assertRaises(ValueError):
            wb_settings.validate_upstream_patch({"client_platform": "solaris"})
        self.assertEqual(
            wb_settings.validate_upstream_patch({"client_platform": "windows"})["client_platform"],
            "",
        )
        # Ensure _panel_upstream_config exposes client_platform without device_token.
        class _Dummy:
            @staticmethod
            def log(*args, **kwargs):
                pass
        wb_management_storage.initialize(_Dummy())
        panel = wb_management_storage._panel_upstream_config(self.dir)
        self.assertEqual(panel.get("client_platform"), "linux")
        self.assertNotIn("device_token", panel)

    def test_cn_desktop_linux_chat_headers_omit_device_token(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WB_CN_CLIENT_PLATFORM", None)
            acct = wb_accounts.Account({
                "uid": "u-cn-linux",
                "realm": "cn",
                "accessToken": "at-test",
                "refreshToken": "rt-test",
                "product": "workbuddy",
            })
            acct.accounts_dir = self.dir
            h = acct.headers(purpose="chat", model="snapshot")
            self.assertEqual(h["X-Client-Platform"], "linux")
            self.assertEqual(h["X-Client-Version"], "5.11.8")
            self.assertEqual(h["X-IDE-Version"], "5.11.8")
            self.assertEqual(h["User-Agent"], "WorkBuddy/5.11.8 WorkBuddy/5.11.8 CLI/2.176.0")
            self.assertNotIn("X-Device-Token", h)
            self.assertEqual(h["X-Device-Token-Error"], wb_identity.LINUX_DEVICE_TOKEN_ERROR)
            self.assertEqual(len(h["X-Device-Token-Error"]), 64)
            self.assertRegex(h["acp-connection-id"], UUID_V7_RE)
            self.assertNotIn("X-Agent-Core", h)
            self.assertNotIn("X-Feature-Module", h)
            self.assertEqual(
                h["baggage"],
                "buddyId=,buddyName=,codebuddy.session_id=%s,codebuddy.conversation_request_id=%s"
                % (h["X-Conversation-ID"], h["X-Conversation-Request-ID"]),
            )
            self.assertEqual(h["X-Requested-With"], "XMLHttpRequest")
            self.assertEqual(h["X-CodeBuddy-Request"], "1")
            self.assertIn("X11; Linux x86_64", wb_identity.checkin_ua("cn", accounts_dir=self.dir))

    def test_intl_cli_and_default_unaffected(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WB_CN_CLIENT_PLATFORM", None)
            intl = wb_accounts.Account({
                "uid": "u-intl", "realm": "intl", "accessToken": "at-i", "product": "workbuddy",
            })
            intl.accounts_dir = self.dir
            hi = intl.headers(purpose="chat", model="snapshot")
            self.assertEqual(hi["X-Client-Version"], wb_identity.DESKTOP_VERSION_INTL)
            self.assertNotIn("X-Device-Token-Error", hi)
            self.assertNotIn("acp-connection-id", hi)

            cli = wb_accounts.Account({
                "uid": "u-cli", "realm": "cn", "accessToken": "at-c", "product": "cli",
            })
            cli.accounts_dir = self.dir
            hc = cli.headers(purpose="chat", model="snapshot")
            self.assertEqual(hc["X-IDE-Version"], wb_identity.cli_version())
            self.assertEqual(hc["X-Device-Token"], "v3:must-not-be-sent")
            self.assertNotIn("X-Device-Token-Error", hc)

            # Switch back to default Windows.
            wb_settings.set_upstream_config(self.dir, {"client_platform": ""})
            cn = wb_accounts.Account({
                "uid": "u-cn-win", "realm": "cn", "accessToken": "at-w", "product": "workbuddy",
            })
            cn.accounts_dir = self.dir
            hw = cn.headers(purpose="chat", model="snapshot")
            self.assertEqual(hw["X-Client-Version"], wb_identity.DESKTOP_VERSION_CN)
            self.assertEqual(hw["X-Device-Token"], "v3:must-not-be-sent")
            self.assertNotIn("X-Device-Token-Error", hw)

    def test_cn_linux_refresh_omits_both_device_token_headers(self):
        captured = {}

        def _fake_http(url, data=None, method="POST", headers=None, timeout=30, proxy=None):
            captured["url"] = url
            captured["headers"] = dict(headers or {})
            return {"code": 0, "data": {"accessToken": "new-at", "refreshToken": "new-rt", "expiresIn": 3600}}

        with mock.patch.dict(os.environ, {"WB_GO_PARENT": "0"}, clear=False):
            os.environ.pop("WB_CN_CLIENT_PLATFORM", None)
            acct = wb_accounts.Account({
                "uid": "u-cn-r", "realm": "cn", "accessToken": "old-at", "refreshToken": "old-rt", "product": "workbuddy",
            })
            acct.accounts_dir = self.dir
            with mock.patch.object(wb_accounts, "http_json", side_effect=_fake_http):
                acct._refresh_locked()

        rh = captured["headers"]
        self.assertEqual(rh["X-Client-Platform"], "linux")
        self.assertEqual(rh["X-Client-Version"], "5.11.8")
        self.assertEqual(rh["User-Agent"], "WorkBuddy/5.11.8 WorkBuddy/5.11.8 CLI/2.176.0")
        self.assertEqual(rh["X-Requested-With"], "XMLHttpRequest")
        self.assertNotIn("X-Device-Token", rh)
        self.assertNotIn("X-Device-Token-Error", rh)


if __name__ == "__main__":
    unittest.main()
