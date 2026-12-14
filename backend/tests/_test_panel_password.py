"""Panel password storage and verification (#523).

The reported symptom was "changed the password, admin still works". The
storage layer is what decides that, so this suite pins the round trip: the
default opens the panel, a custom password replaces it, and setting it back
to "admin" restores the default state.

    python tests/_test_panel_password.py
"""
import email
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

from _isolated_dirs import isolated_data_dirs

_TMP = isolated_data_dirs("wb-panel-pwd-")

import wb_proxy as proxy
import wb_settings


class PanelPasswordTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp(prefix="wb-panel-password-")

    def tearDown(self):
        shutil.rmtree(self.directory, ignore_errors=True)

    def test_a_fresh_install_opens_with_admin(self):
        self.assertTrue(wb_settings.verify_panel_password(self.directory, "admin"))
        self.assertTrue(wb_settings.panel_password_is_default(self.directory))

    def test_a_custom_password_replaces_admin(self):
        wb_settings.set_panel_password(self.directory, "secret123")
        self.assertFalse(wb_settings.verify_panel_password(self.directory, "admin"))
        self.assertTrue(wb_settings.verify_panel_password(self.directory, "secret123"))
        self.assertFalse(wb_settings.panel_password_is_default(self.directory))

    def test_the_stored_hash_is_not_the_plaintext(self):
        wb_settings.set_panel_password(self.directory, "secret123")
        data = wb_settings.load(self.directory)
        self.assertNotIn("secret123", str(data))
        self.assertTrue(data.get("panel_password_hash"))
        self.assertTrue(data.get("panel_password_salt"))

    def test_changing_the_password_changes_the_salt(self):
        wb_settings.set_panel_password(self.directory, "secret123")
        first = wb_settings.load(self.directory).get("panel_password_salt")
        wb_settings.set_panel_password(self.directory, "secret456")
        second = wb_settings.load(self.directory).get("panel_password_salt")
        self.assertNotEqual(first, second)

    def test_setting_admin_back_restores_the_default(self):
        wb_settings.set_panel_password(self.directory, "secret123")
        wb_settings.set_panel_password(self.directory, "admin")
        self.assertTrue(wb_settings.verify_panel_password(self.directory, "admin"))
        self.assertTrue(wb_settings.panel_password_is_default(self.directory))
        self.assertFalse(wb_settings.verify_panel_password(self.directory, "secret123"))

    def test_check_pbkdf2_available_normal(self):
        ok, reason = wb_settings.check_pbkdf2_available()
        self.assertTrue(ok)
        self.assertEqual("", reason)

    def test_verify_raises_explicit_crypto_error_when_pbkdf2_missing(self):
        wb_settings.set_panel_password(self.directory, "secret123")
        with mock.patch.object(hashlib, "pbkdf2_hmac", side_effect=AttributeError("no attribute 'pbkdf2_hmac'")):
            with self.assertRaises(wb_settings.PanelPasswordCryptoError) as ctx:
                wb_settings.verify_panel_password(self.directory, "secret123")
            self.assertIn("hashlib.pbkdf2_hmac", str(ctx.exception))

    def test_default_password_still_opens_even_if_pbkdf2_missing(self):
        with mock.patch.object(hashlib, "pbkdf2_hmac", side_effect=AttributeError("no attribute 'pbkdf2_hmac'")):
            self.assertTrue(wb_settings.verify_panel_password(self.directory, "admin"))

    def test_set_password_raises_explicit_crypto_error_when_pbkdf2_missing(self):
        with mock.patch.object(hashlib, "pbkdf2_hmac", side_effect=AttributeError("no attribute 'pbkdf2_hmac'")):
            with self.assertRaises(wb_settings.PanelPasswordCryptoError) as ctx:
                wb_settings.set_panel_password(self.directory, "newsecret")
            self.assertIn("hashlib.pbkdf2_hmac", str(ctx.exception))

    def test_corrupt_salt_hex_returns_false_safely(self):
        wb_settings.set_panel_password(self.directory, "secret123")
        data = wb_settings.load(self.directory)
        data["panel_password_salt"] = "not_a_valid_hex_string"
        wb_settings.save(self.directory, data)
        self.assertFalse(wb_settings.verify_panel_password(self.directory, "secret123"))


class _Dispatch(proxy.Handler):
    def __init__(self, path, body=b"", headers=None):
        self.path = path
        self.command = "POST"
        self.request_version = "HTTP/1.1"
        self.close_connection = True
        self.client_address = ("127.0.0.1", 40000)
        merged = {"Content-Length": str(len(body))}
        merged.update(headers or {})
        raw = "".join("%s: %s\r\n" % item for item in merged.items())
        self.headers = email.message_from_string(raw)
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.status = None
        self.response_body = None

    def send_response(self, code, message=None):
        self.status = code

    def send_header(self, key, value):
        pass

    def end_headers(self):
        pass

    def log_message(self, fmt, *args):
        pass

    def _json(self, status, payload):
        self.status = status
        self.response_body = payload
        return status, payload

    def _error(self, status, message, err_type="invalid_request_error"):
        self.status = status
        self.response_body = {"error": {"message": message, "type": err_type}}
        return status, self.response_body


class PanelSessionsTests(unittest.TestCase):
    def test_revoke_others_keeps_caller_and_drops_other_tokens(self):
        sessions = wb_settings.PanelSessions()
        keep = sessions.create()
        other = sessions.create()
        sessions.revoke_others(keep)
        self.assertTrue(sessions.valid(keep))
        self.assertFalse(sessions.valid(other))

    def test_revoke_others_with_missing_or_none_token_clears_all(self):
        sessions = wb_settings.PanelSessions()
        tok = sessions.create()
        sessions.revoke_others("unknown-token")
        self.assertFalse(sessions.valid(tok))
        tok2 = sessions.create()
        sessions.revoke_others(None)
        self.assertFalse(sessions.valid(tok2))


class PanelPasswordEndpointTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp(prefix="wb-panel-pwd-http-")
        self.orig_dir = proxy.ACCOUNTS_DIR
        self.orig_panel = proxy.PANEL
        proxy.ACCOUNTS_DIR = self.directory
        proxy.PANEL = wb_settings.PanelSessions()
        with proxy._login_lock:
            proxy._login_attempts.clear()

    def tearDown(self):
        proxy.ACCOUNTS_DIR = self.orig_dir
        proxy.PANEL = self.orig_panel
        shutil.rmtree(self.directory, ignore_errors=True)

    def _post(self, path, payload, token=""):
        body = json.dumps(payload).encode("utf-8")
        headers = {"X-Panel-Token": token} if token else {}
        req = _Dispatch(path, body=body, headers=headers)
        req.do_POST()
        return req.status, req.response_body

    def test_change_password_flow_keeps_caller_session_and_rejects_old_admin(self):
        status, login_res = self._post("/panel/login", {"password": "admin"})
        self.assertEqual(200, status)
        caller_tok = login_res["token"]
        other_tok = proxy.PANEL.create()

        # Wrong current password -> 401 current password is wrong, caller token remains valid.
        status, wrong_res = self._post(
            "/panel/password", {"current": "badpass", "new": "Secret99!"}, token=caller_tok
        )
        self.assertEqual(401, status)
        self.assertEqual("current password is wrong", wrong_res["error"]["message"])
        self.assertTrue(proxy.PANEL.valid(caller_tok))

        # Valid change to non-default -> 200, caller token stays valid, other session revoked.
        status, ok_res = self._post(
            "/panel/password", {"current": "admin", "new": "Secret99!"}, token=caller_tok
        )
        self.assertEqual(200, status)
        self.assertFalse(ok_res["using_default_password"])
        self.assertEqual(caller_tok, ok_res["token"])
        self.assertTrue(proxy.PANEL.valid(caller_tok))
        self.assertFalse(proxy.PANEL.valid(other_tok))

        # Subsequent login: admin fails, Secret99! succeeds.
        status, _ = self._post("/panel/login", {"password": "admin"})
        self.assertEqual(401, status)
        status, new_login = self._post("/panel/login", {"password": "Secret99!"})
        self.assertEqual(200, status)
        self.assertFalse(new_login["using_default_password"])


if __name__ == "__main__":
    unittest.main()
