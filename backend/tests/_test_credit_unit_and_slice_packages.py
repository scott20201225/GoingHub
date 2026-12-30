# -*- coding: utf-8 -*-
"""P0 regression tests: CapacityUnit filtering & CapacityType=4 daily slice packages."""
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND = os.path.join(ROOT, "backend")
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

import wb_accounts


class CreditUnitAndSliceTests(unittest.TestCase):
    def test_is_credit_unit(self):
        for u in ("", None, "credits", "credits", "credit", "CREDITS"):
            self.assertTrue(wb_accounts.is_credit_unit(u), repr(u))
        for u in ("point", "points", "tokens", "calls"):
            self.assertFalse(wb_accounts.is_credit_unit(u), repr(u))

    def test_parse_package_account_filters_point_and_clamps_invalid_numbers(self):
        with tempfile.TemporaryDirectory() as tmp:
            acc = wb_accounts.Account({
                "uid": "u1", "realm": "cn", "accessToken": "tok",
                "product": "workbuddy", "enabled": True,
            }, path=os.path.join(tmp, "u1.json"))

            point_pkg = acc._parse_package_account({
                "PackageName": "Buddy AI体验版资源点包",
                "PackageCode": "TCACA_code_051_VwOZaK8JIX",
                "CapacityUnit": "point",
                "OriginUnit": "point",
                "CapacityType": 4,
                "CapacitySize": 15000,
                "CapacityRemain": 15000,
                "CapacityUsed": 0,
                "CycleEndTime": "2026-12-31 23:59:59",
            })
            self.assertEqual(point_pkg["unit"], "point")
            self.assertEqual(point_pkg["origin_unit"], "point")
            self.assertFalse(point_pkg["is_credit_unit"])
            self.assertEqual(point_pkg["remain"], 15000.0)

            bad_pkg = acc._parse_package_account({
                "PackageName": "Bad Credit Pack",
                "PackageCode": "P_BAD",
                "CapacityUnit": "credits",
                "CapacitySize": float("nan"),
                "CapacityRemain": -50,
                "CapacityUsed": float("inf"),
            })
            self.assertTrue(bad_pkg["is_credit_unit"])
            self.assertEqual(bad_pkg["size"], 0.0)
            self.assertEqual(bad_pkg["remain"], 0.0)
            self.assertEqual(bad_pkg["used"], 0.0)

    def test_cn_detailed_excludes_point_and_exposes_daily_slice(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "u-cn.json")
            acc = wb_accounts.Account({
                "uid": "u-cn", "realm": "cn", "accessToken": "tok",
                "product": "workbuddy", "enabled": True,
            }, path=path)

            summary_res = {
                "code": 0,
                "data": {
                    "IsPaidUser": True,
                    "Packages": [
                        {"PackageCode": "P_BASE", "CapacityUnit": "credits",
                         "CycleTotalCapacity": 500, "CycleUsedCapacity": 376, "CycleRemainCapacity": 124},
                        {"PackageCode": "TCACA_code_051_VwOZaK8JIX", "CapacityUnit": "point",
                         "CycleTotalCapacity": 15000, "CycleUsedCapacity": 0, "CycleRemainCapacity": 15000},
                        {"PackageCode": "P_SLICE", "CapacityUnit": "credits",
                         "CycleTotalCapacity": 100, "CycleUsedCapacity": 60, "CycleRemainCapacity": 40},
                    ],
                },
            }
            free_res = {
                "code": 0,
                "data": {
                    "TotalCount": 3,
                    "Accounts": [
                        {
                            "AccountId": "a1", "PackageName": "体验版基础包", "PackageCode": "P_BASE",
                            "CapacityUnit": "credits", "CapacityType": 1,
                            "CycleCapacitySize": 500, "CycleCapacityRemain": 124, "CycleCapacityUsed": 376,
                            "CycleEndTime": "2026-12-31 23:59:59",
                            "DeductionEndTime": int((time.time() + 3600) * 1000),
                        },
                        {
                            "AccountId": "a2", "PackageName": "Buddy AI体验版资源点包",
                            "PackageCode": "TCACA_code_051_VwOZaK8JIX",
                            "CapacityUnit": "point", "OriginUnit": "point", "CapacityType": 4,
                            "CapacitySize": 15000, "CapacityRemain": 15000, "CapacityUsed": 0,
                            "CycleEndTime": "2026-12-31 23:59:59",
                        },
                        {
                            "AccountId": "a3", "PackageName": "日切片积分包", "PackageCode": "P_SLICE",
                            "CapacityUnit": "credits", "CapacityType": 4,
                            "CycleCapacitySize": 100, "CycleCapacityRemain": 40, "CycleCapacityUsed": 60,
                            "SlicePeriodUsageDetails": [
                                {
                                    "SliceStartTime": "2026-12-30 00:00:00",
                                    "SliceEndTime": "2026-12-30 12:30:00",
                                    "SliceCapacitySize": 100,
                                    "SliceCapacityRemain": 40,
                                    "SliceCapacityUsed": 60,
                                }
                            ],
                            "CycleEndTime": "2026-12-31 23:59:59",
                        },
                    ],
                },
            }

            def fake_http_json(url, *args, **kwargs):
                if url.endswith(wb_accounts.RESOURCE_SUMMARY_PATH):
                    return summary_res
                if url.endswith(wb_accounts.RESOURCE_FREE_PACKAGES_PATH):
                    return free_res
                if url.endswith(wb_accounts.RESOURCE_PAID_PACKAGES_PATH):
                    return {"code": 0, "data": {"TotalCount": 0, "Accounts": []}}
                if url.endswith(wb_accounts.CHECKIN_STATUS_PATH):
                    return {"code": 0, "data": {"today_checked_in": False}}
                return {"code": 0, "data": {}}

            with mock.patch.object(wb_accounts, "http_json", side_effect=fake_http_json):
                res = acc._fetch_credits_cn_detailed()
            self.assertTrue(res["ok"])
            credits = res["credits"]
            # 124 + 40 = 164 credits (15000 point excluded)
            self.assertEqual(credits["remain"], 164.0)
            self.assertEqual(credits["size"], 600.0)
            self.assertEqual(credits["used"], 436.0)
            self.assertEqual(credits["resource_points_remain"], 15000.0)
            self.assertEqual(len(credits["packages"]), 2)
            self.assertTrue(all(p["unit"] == "credits" for p in credits["packages"]))
            self.assertEqual(len(credits["daily_slice_packages"]), 1)
            slice_pkg = credits["daily_slice_packages"][0]
            self.assertEqual(slice_pkg["capacity_type"], 4)
            self.assertEqual(slice_pkg["slice_period"]["end_time"], "2026-12-30 12:30:00")
            self.assertEqual(slice_pkg["slice_period"]["remain"], 40.0)

    def test_expiry_helpers_ignore_non_credit_units(self):
        acc = wb_accounts.Account({
            "uid": "u2", "realm": "cn", "accessToken": "tok",
            "product": "workbuddy", "enabled": True,
        })
        acc.credits = {
            "remain": 164, "used": 436, "size": 600, "updated_at": time.time(),
            "packages": [
                {"name": "point pack", "unit": "point", "remain": 15000, "days_left": 0.5, "status": 0},
                {"name": "credit pack", "unit": "credits", "remain": 40, "days_left": 5.0, "status": 0},
            ],
        }
        self.assertAlmostEqual(acc.soonest_expiring_days(), 5.0)
        self.assertEqual(acc.soonest_expiring_remain(), 40.0)
        epochs = acc._expiry_epochs_cached()
        self.assertEqual(len(epochs), 1)
        self.assertEqual(epochs[0][1], 40.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
