# -*- coding: utf-8 -*-
"""Regression tests for Issue #64 (part 1): wb_quota_scan 401 -> auth_failed_401.

Run with: python tests/_test_quota_scan_401.py
"""
import os
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import wb_quota_scan
import wb_scheduler
import wb_window_probe


class _FakeAccount:
    def __init__(self, uid="u-401-test"):
        self.uid = uid
        self.access_token = "tok"
        self.expires_at = time.time() + 7 * 24 * 3600
        self.auth_failed_401 = False

    def refresh(self):
        return False

    def clear_model_cooldown(self, model):
        pass

    def note_error(self, *args, **kwargs):
        pass


class QuotaScan401Tests(unittest.TestCase):
    def test_scan_sets_auth_failed_401_only_on_401(self):
        with tempfile.TemporaryDirectory() as d:
            acc = _FakeAccount("u-401")
            with mock.patch.object(
                wb_window_probe,
                "probe",
                return_value=(False, None, "HTTP 401 Unauthorized"),
            ):
                res = wb_quota_scan._scan(d, acc, "claude-4.5-sonnet", lambda _: None, now=1000.0)
            self.assertEqual(res, "error")
            self.assertTrue(acc.auth_failed_401)
            self.assertTrue(
                wb_scheduler.keepalive_due(
                    acc.expires_at,
                    now=1000.0,
                    confirmed_401=acc.auth_failed_401,
                )
            )

            acc2 = _FakeAccount("u-authz")
            with mock.patch.object(
                wb_window_probe,
                "probe",
                return_value=(False, None, "Authorization expired"),
            ):
                wb_quota_scan._scan(d, acc2, "claude-4.5-sonnet", lambda _: None, now=1000.0)
            self.assertTrue(acc2.auth_failed_401)

    def test_scan_does_not_set_auth_failed_401_on_non_401_errors(self):
        non_401_details = [
            "HTTP 429 rate limited",
            "timeout after 4010ms",
            "HTTP 502 Bad Gateway",
            "connection reset by peer",
            "",
        ]
        with tempfile.TemporaryDirectory() as d:
            for detail in non_401_details:
                acc = _FakeAccount("u-non401")
                with mock.patch.object(
                    wb_window_probe,
                    "probe",
                    return_value=(False, None, detail),
                ):
                    wb_quota_scan._scan(d, acc, "claude-4.5-sonnet", lambda _: None, now=1000.0)
                self.assertFalse(acc.auth_failed_401, f"unexpected 401 mark for detail={detail!r}")


if __name__ == "__main__":
    unittest.main()
