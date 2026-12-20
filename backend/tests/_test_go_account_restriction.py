"""Offline coverage for the managed Go panel's account restriction handler."""
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import patch
import json
import os
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
import wb_accounts
import wb_gateway_control


class RestrictControl(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = temp.name
        self.acc = wb_accounts.Account(dict(uid="test-user", accessToken="mock", realm="cn",
                                             enabled=True, tasksEnabled=True))
        self.path = Path(self.acc.save(self.root))
        pool = SimpleNamespace(dir=self.root, get=lambda u: self.acc if u == self.acc.uid else None)
        self.control = wb_gateway_control.GatewayControl(
            SimpleNamespace(POOL=pool, log=lambda *a, **kw: None), "epoch", ipc_token="internal")
        self.control.managed_panel = True
        self.headers = {"X-WB-Internal-Token": "internal", "X-WB-Internal-Epoch": "epoch"}
        self.payload = dict(epoch="epoch", status=403, code=11140, uid=self.acc.uid, realm=self.acc.realm)

    def post(self, **overrides):
        fake = SimpleNamespace(headers=self.headers, _payload_or_error=lambda: dict(self.payload, **overrides),
                               _json=lambda code, data: code, _error=lambda code, *args: code)
        return self.control.handle("POST", "/_internal/gateway/restrict-account", fake)

    def test_persists(self):
        with patch.dict(os.environ, WB_GO_PARENT="1"):
            self.assertEqual(self.post(), 200)
            stamp = self.acc.banned_at
            self.assertGreater(stamp, 0)
            self.assertEqual(self.post(), 200)
        data = json.loads(self.path.read_bytes())
        self.assertEqual(data['bannedAt'], stamp)
        self.assertTrue(data['accountBanned'])
        self.assertFalse(data['enabled'])
        self.assertFalse(data['tasksEnabled'])
        fresh = wb_accounts.Account(data)
        self.assertTrue(fresh.account_banned)
        self.assertFalse(fresh.enabled or fresh.tasks_enabled)
        self.assertEqual(fresh.restricted_until, 0)
        self.assertEqual(data['accessToken'], "mock")

    def test_require_exact_signal_and_private_control(self):
        self.assertEqual(self.post(code=10001), 400)
        self.assertEqual(self.post(status=429), 400)
        self.assertEqual(self.post(uid="other"), 404)
        self.assertEqual(self.post(epoch="other"), 409)
        self.headers['X-WB-Internal-Token'] = "wrong"
        self.assertEqual(self.post(), 403)
        self.assertTrue(self.acc.enabled and self.acc.tasks_enabled)
        self.assertFalse(self.acc.account_banned)

    def test_storage_error(self):
        with patch.object(self.acc, "save", side_effect=OSError("temporary")):
            self.assertEqual(self.post(), 503)
        self.assertFalse(self.acc.enabled or self.acc.tasks_enabled)
        self.assertEqual(self.post(), 200)
        self.assertTrue(json.loads(self.path.read_bytes())["accountBanned"])


if __name__ == '__main__':
    main()
