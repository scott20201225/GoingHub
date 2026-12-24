"""P1 regression tests for Python core/accounts/HTTP fixes.

Covers:
  1. Retired Account instances cannot clobber a re-login file or resurrect a deleted file.
  2. Credits fetch transient 401/refresh/retry failures do not permanently park a healthy account.
  3. Backup import failing after reading the request body does not re-drain the socket.
  4. WB_POOL_SCOPE=media keeps panel management routes working while blocking public text discovery.

Run with: python tests/_test_p1_core.py
"""
import email
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

from _isolated_dirs import isolated_data_dirs  # noqa: E402

_TMP = isolated_data_dirs("wb-p1-core-")

import wb_accounts  # noqa: E402
import wb_proxy as proxy  # noqa: E402
import wb_settings  # noqa: E402


def _http_401(body=b"Unauthorized"):
    return urllib.error.HTTPError(
        "https://example.invalid/billing", 401, "Unauthorized", {}, io.BytesIO(body)
    )


class AccountRetiredSaveTests(unittest.TestCase):
    def test_stale_save_does_not_clobber_relogin_or_resurrect(self):
        with tempfile.TemporaryDirectory() as d:
            pool = wb_accounts.AccountPool(d, log=lambda _m: None)
            old = wb_accounts.Account({
                "uid": "u1", "realm": "cn",
                "accessToken": "old-token", "refreshToken": "old-rt",
            })
            pool.add(old)
            new = wb_accounts.Account({
                "uid": "u1", "realm": "cn",
                "accessToken": "new-token", "refreshToken": "new-rt",
            })
            pool.add(new)
            path = new.path
            self.assertTrue(os.path.exists(path))

            # A background thread holding the old instance writes after re-login.
            old.access_token = "stale-token"
            old.save(d)
            with open(path, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["accessToken"], "new-token")

            # Removing the account retires the old instance; stale save must not resurrect.
            self.assertTrue(pool.remove("u1"))
            self.assertFalse(os.path.exists(path))
            old.access_token = "resurrected"
            old.save(d)
            self.assertFalse(os.path.exists(path))

    def test_concurrent_stale_save_and_replacement_keeps_latest(self):
        with tempfile.TemporaryDirectory() as d:
            pool = wb_accounts.AccountPool(d, log=lambda _m: None)
            old = wb_accounts.Account({
                "uid": "u2", "realm": "cn",
                "accessToken": "v0", "refreshToken": "rt0",
            })
            pool.add(old)
            stop = threading.Event()
            errors = []

            def writer():
                try:
                    i = 0
                    while not stop.is_set() and i < 80:
                        old.access_token = "stale-%d" % i
                        old.save(d)
                        i += 1
                except Exception as exc:  # pragma: no cover - failure path
                    errors.append(exc)

            t = threading.Thread(target=writer)
            t.start()
            new = wb_accounts.Account({
                "uid": "u2", "realm": "cn",
                "accessToken": "final", "refreshToken": "rt-final",
            })
            pool.add(new)
            stop.set()
            t.join(timeout=5)
            self.assertEqual(errors, [])
            with open(new.path, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["accessToken"], "final")


class CreditsTransientFailureTests(unittest.TestCase):
    def _account(self):
        return wb_accounts.Account({
            "uid": "credit-u1", "realm": "cn",
            "accessToken": "at-1", "refreshToken": "rt-1",
            "expiresAt": time.time() + 3600,
        })

    def test_401_refresh_transient_failure_does_not_park_account(self):
        acc = self._account()
        acc.refresh = mock.Mock(return_value=False)
        with mock.patch.object(wb_accounts, "http_json", side_effect=_http_401()):
            res = acc._fetch_credits_cn_detailed()
        self.assertFalse(res["ok"])
        self.assertFalse(acc.token_expired)
        self.assertFalse(res.get("need_relogin"))
        self.assertTrue(acc.refresh.called)

    def test_non_auth_error_containing_401_digits_does_not_refresh(self):
        acc = self._account()
        acc.refresh = mock.Mock(return_value=True)
        with mock.patch.object(wb_accounts, "http_json",
                               side_effect=RuntimeError("timeout on port 40199")):
            res = acc._fetch_credits_fallback()
        self.assertFalse(res["ok"])
        self.assertFalse(acc.token_expired)
        self.assertFalse(acc.refresh.called)

    def test_post_refresh_transient_retry_does_not_park_account(self):
        acc = self._account()

        def fake_refresh():
            acc.token_expired = False
            return True

        acc.refresh = mock.Mock(side_effect=fake_refresh)
        with mock.patch.object(wb_accounts, "http_json",
                               side_effect=[_http_401(), RuntimeError("502 bad gateway")]):
            res = acc._fetch_credits_cn_detailed()
        self.assertFalse(res["ok"])
        self.assertFalse(acc.token_expired)
        self.assertFalse(res.get("need_relogin"))

    def test_post_refresh_auth_rejection_marks_relogin(self):
        acc = self._account()
        acc.refresh = mock.Mock(side_effect=lambda: (setattr(acc, "token_expired", False), True)[1])
        with mock.patch.object(wb_accounts, "http_json",
                               side_effect=[_http_401(), _http_401()]):
            res = acc._fetch_credits_cn_detailed()
        self.assertFalse(res["ok"])
        self.assertTrue(acc.token_expired)
        self.assertTrue(res.get("need_relogin"))

    def test_refresh_auth_rejection_marks_relogin(self):
        acc = self._account()

        def fake_refresh():
            acc.token_expired = True
            acc.refresh_revoked = True
            acc.last_auth_error = "HTTP 401: 12153 externalRevocation"
            return False

        acc.refresh = mock.Mock(side_effect=fake_refresh)
        with mock.patch.object(wb_accounts, "http_json", side_effect=_http_401()):
            res = acc._fetch_credits_cn_detailed()
        self.assertFalse(res["ok"])
        self.assertTrue(acc.token_expired)
        self.assertTrue(res.get("need_relogin"))


class StrictRFile(object):
    """Fails if a handler tries to read the body again after it was consumed."""

    def __init__(self, data):
        self._buf = io.BytesIO(data)
        self._size = len(data)
        self.bytes_read = 0
        self.read_calls = 0

    def read(self, n=-1):
        self.read_calls += 1
        if self.bytes_read >= self._size:
            raise AssertionError("blocked reading already-consumed request body")
        chunk = self._buf.read(n)
        self.bytes_read += len(chunk)
        return chunk


class PanelRequest(proxy.Handler):
    def __init__(self, path, headers=None, command="GET", body=b"", rfile=None):
        self.path = path
        self.command = command
        self.request_version = "HTTP/1.1"
        self.close_connection = True
        raw = "".join("%s: %s\r\n" % item for item in (headers or {}).items())
        self.headers = email.message_from_string(raw)
        self.rfile = rfile if rfile is not None else io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.status = None
        self.client_address = ("127.0.0.1", 0)

    def send_response(self, code, message=None):
        self.status = code

    def send_header(self, key, value):
        pass

    def end_headers(self):
        pass

    def log_message(self, fmt, *args):
        pass

    def run(self):
        getattr(self, "do_" + self.command)()
        raw = self.wfile.getvalue().decode("utf-8", "replace")
        try:
            payload = json.loads(raw) if raw else None
        except ValueError:
            payload = None
        return self.status, payload, raw


class DataBackupImportBodyTests(unittest.TestCase):
    def test_corrupt_zip_import_does_not_reredrain_body(self):
        with tempfile.TemporaryDirectory() as d:
            accounts = os.path.join(d, "accounts")
            usage = os.path.join(d, "usage")
            os.makedirs(accounts, exist_ok=True)
            os.makedirs(usage, exist_ok=True)
            token = proxy.PANEL.create()
            bad_body = b"this is definitely not a zip archive"
            rfile = StrictRFile(bad_body)
            req = PanelRequest(
                "/settings/data-backup/import",
                headers={
                    "X-Panel-Token": token,
                    "Content-Type": "application/zip",
                    "Content-Length": str(len(bad_body)),
                },
                command="POST",
                rfile=rfile,
            )
            with mock.patch.multiple(proxy, ACCOUNTS_DIR=accounts, USAGE_DIR=usage):
                status, payload, _raw = req.run()
            self.assertEqual(status, 400, (status, payload))
            self.assertEqual(rfile.bytes_read, len(bad_body))
            # With _body_consumed tracked, _discard_body does not attempt a second read.
            self.assertEqual(rfile.read_calls, 1)


class MediaPoolPanelRoutesTests(unittest.TestCase):
    def _dispatch(self, path, headers=None, command="GET", body=b"", pool=None):
        req = PanelRequest(path, headers=headers, command=command, body=body)
        with mock.patch.dict(os.environ, {"WB_POOL_SCOPE": "media", "WB_PANEL_LOOPBACK_OPEN": "1"}), \
                mock.patch.multiple(
                    proxy, ACCOUNTS_DIR=_TMP.name + "/accounts",
                    POOL=pool, API_KEY=None, fetch_models=lambda realm=None: [],
                ):
            return req.run()

    def test_media_panel_usage_routes_not_blocked(self):
        headers = {"X-Panel-Token": proxy.PANEL.create()}
        for path in ("/usage/recent", "/usage/analytics", "/usage/board",
                     "/activity/history", "/usage"):
            status, payload, _raw = self._dispatch(path, headers=headers)
            err = (payload or {}).get("error") if isinstance(payload, dict) else None
            if isinstance(err, dict):
                self.assertNotEqual(err.get("type"), "pool_boundary",
                                    "%s blocked by pool boundary: %s" % (path, payload))
            if path != "/usage/board":
                self.assertEqual(status, 200, "%s -> %s %s" % (path, status, payload))
                if payload is not None:
                    self.assertNotIn("error", payload)

    def test_media_panel_account_post_not_blocked(self):
        pool = wb_accounts.AccountPool(_TMP.name + "/accounts", log=lambda _m: None)
        status, payload, _raw = self._dispatch(
            "/accounts/refresh",
            headers={"X-Panel-Token": proxy.PANEL.create(),
                     "Content-Type": "application/json"},
            command="POST",
            body=b"{}",
            pool=pool,
        )
        self.assertEqual(status, 200, (status, payload))

    def test_media_public_text_discovery_still_blocked(self):
        headers = {"X-Panel-Token": proxy.PANEL.create()}
        status, payload, _raw = self._dispatch("/v1/models", headers=headers)
        self.assertEqual(status, 503, (status, payload))
        self.assertEqual(payload["error"]["type"], "pool_boundary")


if __name__ == "__main__":
    unittest.main()
