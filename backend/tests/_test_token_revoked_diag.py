# -*- coding: utf-8 -*-
"""invalid_grant 吊销识别、不可续期标识与保活防误判测试。

Run with: python tests/_test_token_revoked_diag.py
"""
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import wb_accounts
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
            raise RuntimeError('HTTP 400 {"error":"invalid_grant","error_description":"refresh token revoked"}')

        wb_accounts.http_json = fail_invalid_grant
        self.assertFalse(acc.refresh())
        self.assertTrue(acc.refresh_revoked)
        self.assertTrue(acc.token_expired)
        self.assertTrue(acc.auth_failed_401)
        self.assertIn("invalid_grant", acc.last_error)

        pub = acc.public()
        self.assertTrue(pub["nonRenewable"])
        self.assertTrue(pub["refreshRevoked"])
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
