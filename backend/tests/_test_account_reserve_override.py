"""单账号保留积分覆盖（reserveCreditsOverride）回归测试。

验证：
  1. 未配置 / None 时继承全局与分版本 limits.reserve_credits；
  2. 设为 0 时覆盖全局保留积分，允许用到 0（remain == 0 或 5 时仍 ready，不触发 reserve_blocked）；
  3. 设为正整数（如 25）时覆盖全局/分版本配置，在付费模型上按 25 拦截、免费模型仍豁免；
  4. to_dict() / save() / 重新加载 / normalise_import_row() 完整保留 0 与正整数；
  5. AccountPool.set_reserve_credits_override(uid, ...) 落盘并立即重算生效；
  6. /accounts/set HTTP 路由校验（0、正整数、空串/None、布尔/负数/非整数 400、nothing-to-update 提示）。
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import wb_accounts
import wb_proxy
import wb_settings


def _jwt(uid):
    import base64

    def b64(obj):
        return base64.urlsafe_b64encode(
            json.dumps(obj).encode("utf-8")
        ).rstrip(b"=").decode("ascii")

    return f"{b64({'alg': 'none'})}.{b64({'sub': uid, 'exp': 4102444800})}.sig"


def _write_account(directory, uid, remain, override=None, realm="cn"):
    data = {
        "uid": uid,
        "nickname": f"acct-{uid}",
        "accessToken": _jwt(uid),
        "realm": realm,
        "enabled": True,
        "credits": {"remain": remain, "used": 0, "size": 100},
    }
    if override is not None:
        data["reserveCreditsOverride"] = override
    path = os.path.join(directory, f"{uid}.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    return path


class ReserveCreditsOverrideTests(unittest.TestCase):
    def test_normalise_reserve_override_handles_edge_values(self):
        norm = wb_accounts.normalise_reserve_override
        self.assertEqual(norm(0), 0)
        self.assertEqual(norm("0"), 0)
        self.assertEqual(norm(20), 20)
        self.assertEqual(norm(" 25 "), 25)
        self.assertEqual(norm(12.0), 12)
        self.assertIsNone(norm(None))
        self.assertIsNone(norm(""))
        self.assertIsNone(norm("   "))
        self.assertIsNone(norm(True))
        self.assertIsNone(norm(False))
        self.assertIsNone(norm(-1))
        self.assertIsNone(norm(12.5))
        self.assertIsNone(norm("12.5"))
        self.assertIsNone(norm("abc"))

    def test_zero_override_allows_draining_to_zero_while_others_inherit(self):
        with tempfile.TemporaryDirectory(prefix="reserve-ovr-") as directory:
            wb_settings.set_reserve_credits(directory, 20)
            _write_account(directory, "u-zero", remain=0, override=0, realm="intl")
            _write_account(directory, "u-inherit", remain=15, override=None, realm="intl")
            _write_account(directory, "u-custom", remain=25, override=30, realm="cn")

            pool = wb_accounts.AccountPool(directory)
            pool.load()
            pool.apply_reserve_credits(
                values={"global": 20, "intl": 20, "cn": 10},
                free_models={"intl": ["free-model"], "cn": ["cn-free"]},
            )

            u_zero = pool.get("u-zero")
            self.assertEqual(u_zero.reserve_credits_override, 0)
            self.assertEqual(u_zero.reserve_credits, 0)
            self.assertFalse(u_zero.reserve_blocked())
            self.assertTrue(u_zero.ready())
            self.assertEqual(u_zero.public()["reserveCreditsOverride"], 0)
            self.assertEqual(u_zero.public()["reserveCredits"], 0)
            self.assertFalse(u_zero.public()["reserveBlocked"])

            u_inherit = pool.get("u-inherit")
            self.assertIsNone(u_inherit.reserve_credits_override)
            self.assertEqual(u_inherit.reserve_credits, 20)
            self.assertTrue(u_inherit.reserve_blocked())
            self.assertFalse(u_inherit.ready())
            self.assertTrue(u_inherit.ready("free-model"))
            self.assertIsNone(u_inherit.public()["reserveCreditsOverride"])

            u_custom = pool.get("u-custom")
            self.assertEqual(u_custom.reserve_credits_override, 30)
            self.assertEqual(u_custom.reserve_credits, 30)
            self.assertTrue(u_custom.reserve_blocked())
            self.assertFalse(u_custom.ready("paid-model"))
            self.assertTrue(u_custom.ready("cn-free"))

    def test_persistence_and_import_preserve_zero_and_positive(self):
        with tempfile.TemporaryDirectory(prefix="reserve-persist-") as directory:
            acc = wb_accounts.Account({
                "uid": "u-save",
                "accessToken": _jwt("u-save"),
                "realm": "cn",
                "reserveCreditsOverride": 0,
            })
            self.assertEqual(acc.to_dict()["reserveCreditsOverride"], 0)
            acc.save(directory)

            reloaded = wb_accounts.AccountPool(directory)
            reloaded.load()
            got = reloaded.get("u-save")
            self.assertEqual(got.reserve_credits_override, 0)

            imported_zero = wb_accounts.normalise_import_row({
                "uid": "u-imp-zero",
                "accessToken": _jwt("u-imp-zero"),
                "realm": "cn",
                "reserveCreditsOverride": 0,
            })
            self.assertEqual(imported_zero["reserveCreditsOverride"], 0)

            imported_pos = wb_accounts.normalise_import_row({
                "uid": "u-imp-pos",
                "accessToken": _jwt("u-imp-pos"),
                "realm": "cn",
                "reserveCreditsOverride": "18",
            })
            self.assertEqual(imported_pos["reserveCreditsOverride"], 18)

            imported_none = wb_accounts.normalise_import_row({
                "uid": "u-imp-none",
                "accessToken": _jwt("u-imp-none"),
                "realm": "cn",
                "reserveCreditsOverride": "",
            })
            self.assertIsNone(imported_none["reserveCreditsOverride"])

    def test_set_reserve_credits_override_recomputes_and_persists(self):
        with tempfile.TemporaryDirectory(prefix="reserve-set-") as directory:
            wb_settings.set_reserve_credits(directory, 20)
            _write_account(directory, "u-set", remain=15, override=None, realm="cn")

            pool = wb_accounts.AccountPool(directory)
            pool.load()
            pool.apply_reserve_credits()
            self.assertTrue(pool.get("u-set").reserve_blocked())

            pub = pool.set_reserve_credits_override("u-set", 0)
            self.assertEqual(pub["reserveCreditsOverride"], 0)
            self.assertEqual(pub["reserveCredits"], 0)
            self.assertFalse(pub["reserveBlocked"])

            pub = pool.set_reserve_credits_override("u-set", 25)
            self.assertEqual(pub["reserveCreditsOverride"], 25)
            self.assertEqual(pub["reserveCredits"], 25)
            self.assertTrue(pub["reserveBlocked"])

            pub = pool.set_reserve_credits_override("u-set", None)
            self.assertIsNone(pub["reserveCreditsOverride"])
            self.assertEqual(pub["reserveCredits"], 20)
            self.assertTrue(pub["reserveBlocked"])

    def test_route_accounts_set_validation_and_updates(self):
        class Request(object):
            _route_accounts_set = wb_proxy.Handler._route_accounts_set

            def __init__(self):
                self.status = None
                self.body = None

            def _error(self, status, message, kind=""):
                self.status, self.body = status, {"error": message}
                return status, self.body

            def _json_panel(self, status, payload):
                self.status, self.body = status, payload
                return status, self.body

        with tempfile.TemporaryDirectory(prefix="reserve-route-") as directory:
            wb_settings.set_reserve_credits(directory, 20)
            _write_account(directory, "u-http", remain=10, override=None, realm="cn")
            pool = wb_accounts.AccountPool(directory)
            pool.load()
            pool.apply_reserve_credits()

            with mock.patch.object(wb_proxy, "POOL", pool), \
                 mock.patch.object(wb_proxy, "log"):
                req = Request()
                req._route_accounts_set({"uid": "u-http", "reserveCreditsOverride": 0})
                self.assertEqual(req.status, 200)
                self.assertEqual(req.body["account"]["reserveCreditsOverride"], 0)
                self.assertEqual(req.body["account"]["reserveCredits"], 0)
                self.assertFalse(req.body["account"]["reserveBlocked"])

                req = Request()
                req._route_accounts_set({"uid": "u-http", "reserveCreditsOverride": "30"})
                self.assertEqual(req.status, 200)
                self.assertEqual(req.body["account"]["reserveCreditsOverride"], 30)
                self.assertEqual(req.body["account"]["reserveCredits"], 30)
                self.assertTrue(req.body["account"]["reserveBlocked"])

                req = Request()
                req._route_accounts_set({"uid": "u-http", "reserveCreditsOverride": None})
                self.assertEqual(req.status, 200)
                self.assertIsNone(req.body["account"]["reserveCreditsOverride"])
                self.assertEqual(req.body["account"]["reserveCredits"], 20)

                for bad in (-1, True, "abc", 1.5):
                    req = Request()
                    req._route_accounts_set({"uid": "u-http", "reserveCreditsOverride": bad})
                    self.assertEqual(req.status, 400, f"expected 400 for {bad!r}")

                req = Request()
                req._route_accounts_set({"uid": "u-http"})
                self.assertEqual(req.status, 400)
                self.assertIn("reserveCreditsOverride", req.body["error"])


if __name__ == "__main__":
    unittest.main()
