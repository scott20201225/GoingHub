"""Managed Go-parent manual credential refresh delegation (#156)."""
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
import wb_management_accounts


class _FakeAccount:
    def __init__(self, uid="u1", *, is_api_key=False, refresh_token="rt-1"):
        self.uid = uid
        self.is_api_key = is_api_key
        self.refresh_token = refresh_token
        self.last_error = ""
        self.group = ""
        self.synced = 0
        self.saved = 0

    def sync_managed_credential(self):
        self.synced += 1
        return True

    def refresh(self):
        raise AssertionError("Python refresh() must not run under WB_GO_PARENT=1")

    def save(self, _dir):
        self.saved += 1
        raise AssertionError("Python save() must not overwrite Go credential on refresh")


class _FakePool:
    def __init__(self, accounts):
        self.accounts = list(accounts)
        self._by_uid = {a.uid: a for a in accounts}

    def get(self, uid):
        return self._by_uid.get(uid)


class _FakeControl:
    def __init__(self, result=(True, ""), exc=None):
        self.managed_panel = True
        self.result = result
        self.exc = exc
        self.calls = []

    def refresh_account(self, uid):
        self.calls.append(uid)
        if self.exc is not None:
            raise self.exc
        return self.result


class ManagedRefreshTests(unittest.TestCase):
    def test_delegates_to_go_and_syncs_credential(self):
        acc = _FakeAccount("u-go-1")
        ctl = _FakeControl(result=(True, ""))
        app = SimpleNamespace(POOL=_FakePool([acc]), ACCOUNTS_DIR=".", _HYBRID_CONTROL=ctl)
        with patch.dict(os.environ, {"WB_GO_PARENT": "1"}):
            res = wb_management_accounts.accounts_refresh(app, {"uid": "u-go-1"})
        self.assertEqual(ctl.calls, ["u-go-1"])
        self.assertEqual(acc.synced, 1)
        self.assertEqual(acc.saved, 0)
        self.assertEqual(res["results"], [{"uid": "u-go-1", "ok": True, "error": ""}])

    def test_reports_go_error_and_api_key_cleanly(self):
        key_acc = _FakeAccount("u-key", is_api_key=True, refresh_token="")
        err_acc = _FakeAccount("u-err", refresh_token="rt-2")
        ctl = _FakeControl(exc=ValueError("gateway unavailable"))
        app = SimpleNamespace(POOL=_FakePool([key_acc, err_acc]), ACCOUNTS_DIR=".", _HYBRID_CONTROL=ctl)
        with patch.dict(os.environ, {"WB_GO_PARENT": "1"}):
            res = wb_management_accounts.accounts_refresh(app, {"uids": ["u-key", "u-err"]})
        self.assertEqual(ctl.calls, ["u-err"])
        self.assertEqual(err_acc.synced, 1)
        self.assertFalse(res["results"][0]["ok"])
        self.assertIn("API Key", res["results"][0]["error"])
        self.assertFalse(res["results"][1]["ok"])
        self.assertIn("自动刷新", res["results"][1]["error"])


if __name__ == "__main__":
    unittest.main()
