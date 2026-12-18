"""「未活跃打卡一键打卡」的服务端名单过滤（POST /accounts/daily-chat 的 uids）。

面板只把今天还没打过卡的国际版账号列进 uids；服务端必须严格按这份名单执行：
多打一个就白烧一个账号的额度（重复打卡不给积分），漏打一个则那天的积分悄悄丢掉。
名单是调用方的明确意图，所以空名单等于「一个都不打」，不能回落成「全部账号」。

Run with: python tests/_test_daily_chat_pending_route.py
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import wb_proxy


class FakeAccount(object):
    def __init__(self, uid, realm="intl", enabled=True, nickname=None,
                 tasks_enabled=None):
        self.uid = uid
        self.realm = realm
        self.enabled = enabled
        self.tasks_enabled = (enabled if tasks_enabled is None
                              else tasks_enabled)
        self.nickname = nickname
        self.calls = 0

    def task_active(self):
        return bool(self.tasks_enabled)

    def daily_chat(self, trigger="unknown"):
        self.calls += 1
        return {"ok": True, "msg": "已打卡 (%s)" % trigger}


class FakePool(object):
    def __init__(self, accounts):
        self.accounts = accounts

    def get(self, uid):
        for account in self.accounts:
            if account.uid == uid:
                return account
        return None

    def task_accounts(self, realm=None):
        return [a for a in self.accounts
                if (not realm or a.realm == realm) and a.task_active()]

    def list_public(self, realm=None):
        return []


class RouteTests(unittest.TestCase):
    class Handler(wb_proxy.Handler):
        def __init__(self):
            self.captured = None

        def _json(self, code, obj):
            self.captured = (code, obj)

        def _error(self, code, message, err_type="server_error"):
            self.captured = (code, {"error": message})

    def setUp(self):
        self.accounts = [
            FakeAccount("i1", nickname="国际一"),
            FakeAccount("i2", nickname="国际二"),
            FakeAccount("i3", nickname="国际三"),
            FakeAccount("i-off", enabled=False),
            FakeAccount("c1", realm="cn"),
        ]
        self.pool = FakePool(self.accounts)
        for target, value in (("POOL", self.pool),
                              ("log", lambda *a, **k: None),
                              ("account_views", lambda realm=None: [])):
            patcher = mock.patch.object(wb_proxy, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def call(self, payload, web=False):
        handler = self.Handler()
        if web:
            handler._route_accounts_daily_chat_web(payload)
        else:
            handler._route_accounts_daily_chat(payload)
        code, body = handler.captured
        self.assertEqual(code, 200)
        return body

    def called(self):
        return [a.uid for a in self.accounts if a.calls]

    def test_daily_chat_route_is_retired_for_list_single_empty_and_all(self):
        for payload in ({"uids": ["i2", "i3"]}, {"uids": []}, {"uid": "i3"}, {}, {"uids": "i1"}):
            body = self.call(payload)
            self.assertIs(body["ok"], False)
            self.assertIs(body["retired"], True)
            self.assertEqual(body["results"], [])
            self.assertIn("已取消", body["error"])
        self.assertEqual(self.called(), [])

    def test_daily_chat_web_route_is_also_retired(self):
        for payload in ({"uid": "i1"}, {}):
            body = self.call(payload, web=True)
            self.assertIs(body["ok"], False)
            self.assertIs(body["retired"], True)
            self.assertEqual(body["results"], [])
        self.assertEqual(self.called(), [])


if __name__ == "__main__":
    unittest.main()
