"""Unit tests for Issue #222: CodeArts keepalive must not report success on refresh failure."""

import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND = os.path.join(ROOT, "backend")
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

import wb_codearts  # noqa: E402
import wb_scheduler  # noqa: E402


def _make_account(uid, label="", expiring_soon=True, expired=False):
    acct = mock.Mock()
    acct.uid = uid
    acct.label = label or uid
    acct.disabled = False
    acct.needs_relogin = False
    acct.proxy = ""
    acct.auth = {"cloud_dragon_token": "tok-" + uid, "refresh_token": "rt-" + uid}
    acct._refresh_lock = threading.Lock()
    acct.expiring_soon.return_value = expiring_soon
    acct.expired.return_value = expired
    acct.pool = mock.Mock()
    return acct


class CodeArtsKeepaliveFailureTests(unittest.TestCase):
    def test_proactive_window_network_error_fallback_vs_keepalive_strict(self):
        acct = _make_account("ca-net", label="acct-net", expiring_soon=True, expired=False)
        pool = mock.Mock()
        pool.accounts = [acct]
        net_err = wb_codearts.CodeArtsUnavailable("connection reset")

        with mock.patch.object(wb_codearts, "refresh_token_for", side_effect=net_err):
            # Ordinary chat call keeps soft fallback in proactive window.
            self.assertFalse(wb_codearts._ensure_token(acct))

            with tempfile.TemporaryDirectory() as d, \
                    mock.patch.object(wb_codearts, "pool_for", return_value=pool), \
                    mock.patch.object(wb_codearts.time, "sleep"):
                res = wb_codearts.keepalive({"accounts_dir": d})

        self.assertFalse(res["ok"])
        self.assertEqual(res["refreshed"], 0)
        self.assertEqual(res["failed"], 1)
        self.assertEqual(res["uncertain"], 1)
        self.assertEqual(res["auth_rejected"], 0)
        self.assertEqual(len(res["errors"]), 1)
        self.assertEqual(res["errors"][0]["kind"], "uncertain")
        self.assertTrue(res["errors"][0]["token_state_uncertain"])
        self.assertIn("refresh_token", res["message"])
        self.assertIn("acct-net", res["message"])

    def test_proactive_window_502_reports_uncertain_failure(self):
        acct = _make_account("ca-502", label="acct-502", expiring_soon=True, expired=False)
        pool = mock.Mock()
        pool.accounts = [acct]
        err = wb_codearts.CodeArtsError("HTTP 502 bad gateway", status=502)

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(wb_codearts, "refresh_token_for", side_effect=err), \
                mock.patch.object(wb_codearts, "pool_for", return_value=pool), \
                mock.patch.object(wb_codearts.time, "sleep"):
            res = wb_codearts.keepalive({"accounts_dir": d})

        self.assertFalse(res["ok"])
        self.assertEqual(res["refreshed"], 0)
        self.assertEqual(res["failed"], 1)
        self.assertEqual(res["uncertain"], 1)
        self.assertEqual(res["errors"][0]["status"], 502)

    def test_proactive_window_auth_rejected_marks_needs_relogin(self):
        acct = _make_account("ca-auth", label="acct-auth", expiring_soon=True, expired=False)
        pool = mock.Mock()
        pool.accounts = [acct]
        err = wb_codearts.CodeArtsAuthError("invalid_grant: refresh_token has been used", status=400)

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(wb_codearts, "refresh_token_for", side_effect=err), \
                mock.patch.object(wb_codearts, "pool_for", return_value=pool), \
                mock.patch.object(wb_codearts.time, "sleep"):
            res = wb_codearts.keepalive({"accounts_dir": d})

        self.assertFalse(res["ok"])
        self.assertEqual(res["refreshed"], 0)
        self.assertEqual(res["failed"], 1)
        self.assertEqual(res["auth_rejected"], 1)
        self.assertEqual(res["uncertain"], 0)
        self.assertTrue(acct.needs_relogin)
        acct.pool.note_auth_failure.assert_called_once()
        self.assertIn("拒签需重登 1 个", res["message"])

    def test_mixed_pool_counts_only_actual_refreshes_and_reports_not_ok(self):
        ok_acct = _make_account("ca-ok", label="acct-ok", expiring_soon=True, expired=False)
        bad_acct = _make_account("ca-503", label="acct-503", expiring_soon=True, expired=False)
        pool = mock.Mock()
        pool.accounts = [ok_acct, bad_acct]

        def fake_refresh(auth, proxy=""):
            if auth["refresh_token"] == "rt-ca-ok":
                return {"credentials": {"security_token": "new-tok"}, "refresh_token": "new-rt"}
            raise wb_codearts.CodeArtsError("HTTP 503 unavailable", status=503)

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(wb_codearts, "refresh_token_for", side_effect=fake_refresh), \
                mock.patch.object(wb_codearts, "pool_for", return_value=pool), \
                mock.patch.object(wb_codearts.time, "sleep"):
            res = wb_codearts.keepalive({"accounts_dir": d})

        self.assertFalse(res["ok"])
        self.assertEqual(res["refreshed"], 1)
        self.assertEqual(res["failed"], 1)
        self.assertEqual(res["uncertain"], 1)
        ok_acct.update_auth.assert_called_once()
        bad_acct.update_auth.assert_not_called()

    def test_scheduler_logs_error_when_codearts_keepalive_not_ok(self):
        logs = []
        fake_res = {
            "ok": False,
            "refreshed": 0,
            "failed": 1,
            "message": "已检查 1 个账号，续期 0 个，失败 1 个",
        }
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(wb_codearts, "load_config", return_value={"enabled": True}), \
                mock.patch.object(wb_codearts, "keepalive", return_value=fake_res):
            pool = mock.Mock()
            pool.dir = d
            sched = wb_scheduler.Scheduler(pool)
            sched.log = logs.append
            refreshed = sched._run_codearts_keepalive(True)

        self.assertEqual(refreshed, 0)
        self.assertTrue(any("CodeArts 自动保活异常" in line and "失败 1 个" in line for line in logs), logs)


if __name__ == "__main__":
    unittest.main()
