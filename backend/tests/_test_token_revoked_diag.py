# -*- coding: utf-8 -*-
"""invalid_grant 吊销识别、不可续期标识与保活防误判测试。

Run with: python tests/_test_token_revoked_diag.py
"""
import io
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import wb_accounts
import wb_management_accounts
import wb_scheduler


class TokenRevokedDiagTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_http_json = wb_accounts.http_json

    def tearDown(self):
        wb_accounts.http_json = self._old_http_json
        self.tmp.cleanup()

    def test_is_refresh_revoked_error(self):
        self.assertTrue(wb_accounts.is_refresh_revoked_error('{"error":"invalid_grant"}'))
        self.assertTrue(wb_accounts.is_refresh_revoked_error("HTTP 400: refresh token revoked"))
        self.assertTrue(wb_accounts.is_refresh_revoked_error("OAuth Token has been revoked"))
        self.assertFalse(wb_accounts.is_refresh_revoked_error("HTTP 502 Bad Gateway"))

    def test_refresh_locked_marks_invalid_grant_and_persists_then_clears(self):
        path = os.path.join(self.tmp.name, "u1.json")
        acc = wb_accounts.Account({
            "uid": "u1-revoked",
            "accessToken": "at-1",
            "refreshToken": "rt-1",
            "expiresAt": time.time() + 3600,
            "realm": "intl",
            "domain": "auth.workbuddy.test",
        }, path=path)
        acc.save(self.tmp.name)

        def fail_invalid_grant(*args, **kwargs):
            raise RuntimeError('HTTP 400 {"error":"invalid_grant"}')

        wb_accounts.http_json = fail_invalid_grant
        self.assertFalse(acc.refresh())
        self.assertTrue(acc.refresh_revoked)
        self.assertTrue(acc.token_expired)
        self.assertTrue(acc.auth_failed_401)
        self.assertIn("invalid_grant", acc.last_error)

        pub = acc.public()
        self.assertTrue(pub["nonRenewable"])
        self.assertTrue(pub["refreshRevoked"])
        self.assertFalse(pub["refreshRevocationConfirmed"])
        self.assertTrue(pub["authFailed401"])
        self.assertEqual(pub["domain"], "auth.workbuddy.test")
        self.assertIsInstance(pub["accessTokenLeftSeconds"], int)

        with open(acc.path, encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertTrue(saved.get("refreshRevoked"))

        # Successful re-auth / refresh clears the revoked & 401 flags
        wb_accounts.http_json = lambda *a, **k: {
            "data": {"accessToken": "at-2", "refreshToken": "rt-2"}
        }
        acc.expires_at = time.time() + 7200
        self.assertTrue(acc.refresh())
        self.assertFalse(acc.refresh_revoked)
        self.assertFalse(acc.auth_failed_401)
        self.assertFalse(acc.token_expired)
        self.assertFalse(acc.public()["nonRenewable"])

    def test_revoked_before_local_expiry_survives_restart_until_relogin(self):
        pool = wb_accounts.AccountPool(self.tmp.name)
        data = {"uid": "revoked", "realm": "cn", "accessToken": "at-1",
                "refreshToken": "rt-1", "expiresAt": time.time() + 86400}
        acc = pool.add(wb_accounts.Account(data))
        body = {"code": 12153, "requestId": "private-id",
                "msg": "12153:refresh token failed:idsvc token: invalid_grant: refresh token revoked (http 401)"}
        exc = urllib.error.HTTPError("https://example.invalid", 401, "Unauthorized", {},
                                     io.BytesIO(json.dumps(body).encode()))
        with mock.patch.object(wb_accounts, "http_json", side_effect=exc) as send:
            self.assertFalse(acc.refresh())
            self.assertFalse(acc.enabled)
            acc.note_success()  # an older in-flight reply is not a new login
            self.assertTrue(acc.public()["refreshRevocationConfirmed"])
            acc = pool.load()[0]
            pub = acc.public()
            self.assertFalse(pub["enabled"])
            self.assertTrue(pub["refreshRevocationConfirmed"])
            self.assertTrue(pub["needRelogin"])
            self.assertGreater(pub["accessTokenLeftSeconds"], 0)
            self.assertEqual(pub["lastAuthError"], "HTTP 401: 12153 invalid_grant refresh token revoked")
            self.assertNotIn("private-id", json.dumps(pub))
            self.assertFalse(acc.ready())
            self.assertFalse(acc.task_active())
            self.assertFalse(acc.refresh())
            self.assertFalse(acc.fetch_credits()["ok"])
            send.assert_called_once()

        pool.add(wb_accounts.Account(dict(data, accessToken="at-2", refreshToken="rt-2")))
        fresh = pool.load()[0].public()
        self.assertTrue(fresh["enabled"])
        self.assertFalse(fresh["refreshRevocationConfirmed"])
        self.assertFalse(fresh["needRelogin"])
        self.assertIsNone(fresh["lastAuthError"])

    def test_legacy_revoked_record_auto_disables_on_load(self):
        pool = wb_accounts.AccountPool(self.tmp.name)
        path = os.path.join(self.tmp.name, "legacy-revoked.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({
                "uid": "legacy-revoked",
                "realm": "cn",
                "enabled": True,
                "accessToken": "at-1",
                "refreshToken": "rt-1",
                "expiresAt": time.time() + 3600,
                "refreshRevoked": True,
                "lastAuthError": "HTTP 401: 12153 invalid_grant refresh token revoked",
            }, fh)
        acc = pool.load()[0]
        self.assertFalse(acc.enabled)
        self.assertTrue(acc.refresh_revocation_confirmed)
        self.assertFalse(acc.public()["enabled"])

    def test_only_explicit_revocation_is_confirmed(self):
        for detail in ("HTTP 401", "HTTP 401: 12153", "HTTP 400: invalid_grant",
                       'HTTP 401: {"code":12153, "externalRevocation":false}',
                       'HTTP 401: {"requestId":"externalRevocation"}',
                       'HTTP 401: {"message":"externalRevocation=false"}',
                       "HTTP 401: externalRevocation=0", "HTTP 502: refresh token revoked"):
            with self.subTest(detail=detail):
                self.assertFalse(wb_accounts._refresh_revocation_diagnostic(detail))
        self.assertEqual(wb_accounts._refresh_revocation_diagnostic(
            'HTTP 401: {"data":{"externalRevocation":true}}'), "HTTP 401: externalRevocation")
        key = wb_accounts.Account({"uid": "api", "accessToken": "ck_123.secret",
                                   "refreshRevoked": True, "lastAuthError": "externalRevocation"})
        self.assertFalse(key.public()["refreshRevocationConfirmed"])

    def test_go_revocation_syncs_without_rotation_and_survives_panel_save(self):
        pool = wb_accounts.AccountPool(self.tmp.name)
        acc = pool.add(wb_accounts.Account({"uid": "managed", "accessToken": "at-1",
                                            "refreshToken": "rt-1", "expiresAt": time.time() + 3600}))
        data = acc.to_dict()

        def update(**changes):
            data.update(changes)
            with open(acc.path, "w", encoding="utf-8") as fh:
                json.dump(data, fh)

        with mock.patch.dict(os.environ, {"WB_GO_PARENT": "1"}):
            update(refreshRevoked=True, lastAuthError="HTTP 401: 12153 externalRevocation", lastAuthErrorAt=123)
            pub_after = pool.list_public()[0]
            self.assertTrue(pub_after["refreshRevocationConfirmed"])
            self.assertFalse(pub_after["enabled"])
            self.assertFalse(acc.sync_managed_credential())
            self.assertIn("吊销", acc.fetch_credits()["error"])
            control = mock.Mock(managed_panel=True)
            app = SimpleNamespace(POOL=pool, ACCOUNTS_DIR=self.tmp.name, _HYBRID_CONTROL=control)
            res = wb_management_accounts.accounts_refresh(app, {"uid": acc.uid})
            self.assertIn("吊销", res["results"][0]["error"])
            control.refresh_account.assert_not_called()
            handler = mock.Mock()
            wb_management_accounts.account_credits_detail(app, handler, {"uid": acc.uid})
            self.assertTrue(handler._json_panel.call_args[0][1]["refreshRevocationConfirmed"])
            acc.save(self.tmp.name)
            with open(acc.path, encoding="utf-8") as fh:
                saved = json.load(fh)
                self.assertTrue(saved["refreshRevoked"])
                self.assertFalse(saved["enabled"])
            update(accessToken="at-2", refreshToken="rt-2", refreshRevoked=False,
                   enabled=True, lastAuthError="", lastAuthErrorAt=0)
            self.assertTrue(acc.sync_managed_credential())
            self.assertFalse(acc.public()["needRelogin"])

    def test_missing_refresh_token_and_api_key_public_flags(self):
        no_rt = wb_accounts.Account({
            "uid": "u2-nort",
            "accessToken": "at-only",
            "expiresAt": time.time() + 1800,
            "realm": "cn",
        })
        pub_no_rt = no_rt.public()
        self.assertTrue(pub_no_rt["nonRenewable"])
        self.assertFalse(pub_no_rt["refreshRevoked"])
        self.assertGreater(pub_no_rt["accessTokenLeftSeconds"], 0)

        api_acc = wb_accounts.Account({"uid": "apikey-1", "accessToken": "ck_123.secret"})
        self.assertFalse(api_acc.public()["nonRenewable"])
        self.assertIsNone(api_acc.public()["accessTokenLeftSeconds"])

    def test_keepalive_due_confirmed_401_and_scheduler_skips_non_renewable(self):
        self.assertEqual(wb_scheduler.KEEPALIVE_LEAD_DEFAULT_HOURS, 48.0)
        far_future = time.time() + 30 * 86400
        self.assertFalse(wb_scheduler.keepalive_due(far_future))
        self.assertTrue(wb_scheduler.keepalive_due(far_future, confirmed_401=True))

        # Scheduler skips non-renewable accounts cleanly and refreshes confirmed-401 accounts
        revoked_acc = wb_accounts.Account({
            "uid": "u3-revoked-skip",
            "accessToken": "at-r",
            "refreshToken": "rt-r",
            "refreshRevoked": True,
            "realm": "cn",
            "tasksEnabled": False,
        })
        confirmed_401_acc = wb_accounts.Account({
            "uid": "u4-confirmed-401",
            "accessToken": "at-401",
            "refreshToken": "rt-401",
            "expiresAt": far_future,
            "realm": "intl",
            "tasksEnabled": False,
        })
        confirmed_401_acc.auth_failed_401 = True

        refresh_calls = []

        def track_refresh(acc_self):
            refresh_calls.append(acc_self.uid)
            acc_self.auth_failed_401 = False
            return True

        revoked_acc.refresh = lambda: track_refresh(revoked_acc)
        confirmed_401_acc.refresh = lambda: track_refresh(confirmed_401_acc)

        class _Pool(object):
            def __init__(self, accounts):
                self.dir = self_tmp
                self.accounts = accounts

        self_tmp = self.tmp.name
        sched = wb_scheduler.Scheduler(_Pool([revoked_acc, confirmed_401_acc]))
        # Run a keepalive cycle directly
        sched.keepalive_hours = [time.localtime().tm_hour]
        sched.checkin_hours = []
        sched.travel_hours = []
        sched.cat_hours = []
        sched.codearts_checkin_hours = []
        sched._run_cycle("test-keepalive", force=True)

        self.assertEqual(refresh_calls, ["u4-confirmed-401"])
        self.assertTrue(any("不可续期" in line for line in sched.logs))


if __name__ == "__main__":
    unittest.main()
