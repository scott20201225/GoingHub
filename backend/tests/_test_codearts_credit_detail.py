"""CodeArts 明细积分：套餐有效期、积分构成、活动积分到期。

上游没有「逐个积分包」的清单接口；这里锁定的是我们确实能拿到的三种到期
信息：套餐 start_date/end_date、聚合 remain/expiring、活动 extra.endTime。
"""
import calendar
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "backend"))

from _isolated_dirs import isolated_data_dirs  # noqa: E402

_TMP = isolated_data_dirs("wb-codearts-credit-detail-")
ACCOUNTS = os.environ["ACCOUNTS_DIR"]

import wb_codearts as C  # noqa: E402
import wb_codearts_crypto as crypto  # noqa: E402
from _fake_codearts import start_server, stop_server  # noqa: E402

PASS = FAIL = 0


def check(label, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  [PASS] " + label)
    else:
        FAIL += 1
        print("  [FAIL] " + label + ("  " + str(extra) if extra else ""))


def local_stamp(utc_iso):
    """独立算一遍 UTC -> 本地时间，验证 _campaign_expiry 的换算口径。"""
    stamp = calendar.timegm(time.strptime(utc_iso, "%Y-%m-%dT%H:%M:%SZ"))
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stamp))


srv, base, state = start_server()
C.SNAP_HOST = base
C.SNAP_MANAGER = base + "/snap-manager"
C.STS_HOST = base
C.BENEFIT_HOST = base
C.PORTAL_HOST = base + "/portal"
try:
    C.save_config(ACCOUNTS, {"enabled": True})
    auth = {
        "user_id": "u1", "user_name": "账号一", "domain_id": "d1",
        "cloud_dragon_token": state.token,
        "access_key_id": state.api_key, "secret_access_key": state.secret_key,
        "expiration": state.expiration, "refresh_token": state.refresh_token,
        "code_verifier": "v", "client_id": C.CLIENT_ID,
        "dpop_private_key": crypto.jwk_from_keypair(*crypto.generate_keypair()),
    }
    C.pool_for(ACCOUNTS).add(C.save_auth(ACCOUNTS, auth))
    cfg = C.load_config(ACCOUNTS)

    print("== 时间换算 ==")
    check("UTC -> 本地秒级时间戳",
          C._campaign_expiry("2026-12-31T00:00:00Z")
          == local_stamp("2026-12-31T00:00:00Z"))
    check("空值返回空串", C._campaign_expiry("") == "")
    check("非法输入原样返回", C._campaign_expiry("not-a-date") == "not-a-date")

    print("== 明细积分 ==")
    res = C.credit_detail(cfg, "u1")
    check("ok", res.get("ok") is True)
    pkg = res.get("package") or {}
    check("套餐名", pkg.get("name") == "体验版", pkg)
    check("套餐状态", pkg.get("status") == "normal", pkg)
    check("套餐有效期",
          pkg.get("start_date") == "2026-10-31"
          and pkg.get("end_date") == "2026-12-01", pkg)
    credits = res.get("credits") or {}
    check("合计剩余", abs((credits.get("total") or {}).get("remain", 0) - 4499.19) < 1e-6)
    check("基础套餐剩余",
          abs((credits.get("basic") or {}).get("remain", 0) - 500.0) < 1e-6)
    check("赠送剩余",
          abs((credits.get("bonus") or {}).get("remain", 0) - 3999.19) < 1e-6)
    check("按需为 0", (credits.get("on_demand") or {}).get("remain") == 0)
    check("带说明（不伪造逐条记录）", "不提供逐条发放记录" in (res.get("note") or ""))
    check("活动接口无错误", not res.get("campaign_error"), res.get("campaign_error"))
    camps = res.get("campaigns") or []
    check("活动条数", len(camps) == 1, camps)
    if camps:
        c = camps[0]
        check("活动标题", c.get("title") == "每日签到", c)
        check("活动到期时间",
              c.get("expires_at") == local_stamp("2026-12-31T00:00:00Z"), c)
        check("活动开始时间",
              c.get("starts_at") == local_stamp("2026-01-01T00:00:00Z"), c)

    print("== 账号不存在 ==")
    try:
        C.credit_detail(cfg, "nope")
        check("应抛 CodeArtsNotFound", False)
    except C.CodeArtsNotFound:
        check("应抛 CodeArtsNotFound", True)
finally:
    stop_server(srv)

print("\nPASS=%d FAIL=%d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
