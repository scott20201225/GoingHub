# -*- coding: utf-8 -*-
"""离线验证：仅在国际版账号收到 HTTP 429 / 14017 时按需补地区激活并重试。"""
import io
import json
import os
import sys
import tempfile
import urllib.error
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))
_TMP = tempfile.mkdtemp(prefix="wb-trial-14017-")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "accounts")
os.environ["WB_PROXY_USAGE_DIR"] = _TMP
os.makedirs(os.environ["ACCOUNTS_DIR"], exist_ok=True)

import wb_accounts  # noqa: E402
import wb_proxy  # noqa: E402
import wb_classic_probe  # noqa: E402

PASS = FAIL = 0


def check(name, got, want):
    global PASS, FAIL
    ok = got == want
    print("%s %s: got=%r want=%r" % ("PASS" if ok else "FAIL", name, got, want))
    if ok:
        PASS += 1
    else:
        FAIL += 1


# 1. 错误码识别（嵌套 error.data.code / 平铺 code / 非 14017 不误判）
NESTED_14017 = json.dumps({
    "error": {
        "data": {
            "code": 14017,
            "msg": "The trial version is not yet activated. Please log out..."
        }
    }
})
FLAT_14017 = json.dumps({"code": 14017, "msg": "trial not activated"})
OTHER_429 = json.dumps({"code": 6004, "msg": "rate limit"})
CREDITS_429 = json.dumps({"code": 14018, "msg": "credits exhausted"})

check("嵌套 error.data.code 解析出 14017", wb_proxy.rate_limit_code(NESTED_14017), 14017)
check("嵌套 14017 命中判定", wb_proxy.rate_limit_is_trial_not_activated(NESTED_14017), True)
check("平铺 14017 命中判定", wb_proxy.rate_limit_is_trial_not_activated(FLAT_14017), True)
check("6004 限流不误判 14017", wb_proxy.rate_limit_is_trial_not_activated(OTHER_429), False)
check("14018 积分耗尽不误判 14017", wb_proxy.rate_limit_is_trial_not_activated(CREDITS_429), False)


class _DummyAccount:
    def __init__(self, uid="u-14017", realm="intl", token="tok-abc"):
        self.uid = uid
        self.nickname = "tester"
        self.realm = realm
        self.access_token = token
        self.proxy = ""
        self.product = "cli"
        self.fails = 0
        self.successes = 0
        self.model_cap_marks = {}
        self.last_error_args = None

    def chat_base_url(self):
        return "https://www.workbuddy.ai"

    def is_cli_identity(self):
        return True

    def headers(self, purpose="chat", model=None):
        return {"Authorization": "Bearer " + self.access_token}

    def note_success(self, model=None):
        self.successes += 1

    def note_error(self, *a, **k):
        self.fails += 1
        self.last_error_args = (a, k)

    def note_model_cap(self, model, reset_at):
        return True

    def note_balance_cooled(self, *a, **k):
        self.fails += 1


# 2. activate_intl_trial：非 intl 账号直接跳过
wb_accounts.reset_intl_trial_activation_cooldown()
cn_acc = _DummyAccount(uid="u-cn", realm="cn")
check("国内版账号不触发国际激活", wb_accounts.activate_intl_trial(cn_acc)["reason"], "not_intl")

# 3. activate_intl_trial：完整 5 步（region required -> 补 HK -> 重新激活 -> 领 trial）+ 10 分钟防重入冷却
calls = []


def _fake_register_json(base, path, token, method="GET", body=None,
                        extra_headers=None, proxy="", timeout=15.0):
    calls.append((method, path))
    if path.startswith("/auth/realms/copilot/overseas/user/register"):
        reg_count = sum(1 for _, p in calls if p.startswith("/auth/realms/copilot/overseas/user/register"))
        if reg_count == 1:
            return 200, {"code": 500, "msg": "register failed:register region required"}, ""
        return 200, {"code": 200, "msg": "register success"}, ""
    if path == "/billing/area/get-country-code":
        inner = json.dumps({"code": 0, "data": {"list": [
            {"EnName": "Hong Kong, China", "Name": "中国香港", "IOS2": "HK", "Code": "852"},
            {"EnName": "Singapore", "Name": "新加坡", "IOS2": "SG", "Code": "65"},
        ]}})
        return 200, {"code": 0, "msg": "OK", "data": inner}, ""
    if path == "/console/login/account":
        return 200, {"code": 0, "msg": "OK"}, ""
    if path == "/billing/ide/trial":
        return 200, {"code": 0, "msg": "OK"}, ""
    return 404, {}, ""


intl_acc = _DummyAccount(uid="u-intl-1", realm="intl")
with mock.patch.object(wb_accounts, "_intl_register_json", side_effect=_fake_register_json):
    res1 = wb_accounts.activate_intl_trial(intl_acc)
    res2 = wb_accounts.activate_intl_trial(intl_acc)

check("5 步激活成功", res1["activated"], True)
check("补地区默认选 SG", res1["country"], "SG")
check("顺手领取试用包", res1["trial_claimed"], True)
check("激活调用顺序完整", [p.split("?")[0] for _, p in calls], [
    "/auth/realms/copilot/overseas/user/register",
    "/billing/area/get-country-code",
    "/console/login/account",
    "/auth/realms/copilot/overseas/user/register",
    "/billing/ide/trial",
])
check("冷却期内重复触发被拦截", res2["reason"], "cooldown")


# 4. probe_account：正常 200 和 429/6004 不触发激活；仅 429/14017 触发一次并重测成功
class _FakeResp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _http_err(code, body_str):
    return urllib.error.HTTPError(
        "https://www.workbuddy.ai/v2/chat/completions", code, "Err",
        {}, io.BytesIO(body_str.encode("utf-8")),
    )


# 4a: 429/6004 不应调用 activate_intl_trial，且带 resetAt 时记模型级撞线而非 60s 账号冷却
acc_6004 = _DummyAccount(uid="u-6004", realm="intl")
cap_reset_ts = 1798066970
cap_body = json.dumps({
    "code": 6004,
    "msg": "usage exceeds frequency limit, your usage will reset at 2026-12-24 07:02:50 UTC+8",
    "resetAt": cap_reset_ts,
})
with mock.patch.object(wb_classic_probe.wb_go_outbound, "urlopen",
                       side_effect=_http_err(429, cap_body)), \
     mock.patch.object(wb_accounts, "activate_intl_trial") as m_act, \
     mock.patch.object(wb_proxy, "schedule_window_probe") as m_probe, \
     mock.patch.object(wb_proxy, "note_limit_event") as m_lim, \
     mock.patch.object(wb_proxy, "_save_account_caps"):
    row_6004 = wb_classic_probe.probe_account(acc_6004, model="deepseek-v4.1-flash")
check("429/6004 不触发激活", m_act.call_count, 0)
check("429/6004 仍返回失败", row_6004["ok"], False)
check("429/6004 标记 modelCapped", row_6004.get("modelCapped"), True)
check("429/6004 返回上游 resetAt", row_6004.get("resetAt"), cap_reset_ts)
check("429/6004 写入模型级冷却而非整号 60s 冷却",
      acc_6004.last_error_args[1].get("model"), "deepseek-v4.1-flash-sg")
check("429/6004 透传 until=resetAt",
      acc_6004.last_error_args[1].get("until"), cap_reset_ts)
check("429/6004 记录 model_cap_marks",
      "deepseek-v4.1-flash-sg" in acc_6004.model_cap_marks, True)
check("429/6004 调度窗口探针与限额事件", (m_probe.call_count, m_lim.call_count), (1, 1))

# 4b: 429/14017 触发一次激活并自动重测成功
acc_14017 = _DummyAccount(uid="u-14017-probe", realm="intl")
seq = [_http_err(429, NESTED_14017), _FakeResp()]


def _open_seq(*a, **k):
    item = seq.pop(0)
    if isinstance(item, Exception):
        raise item
    return item


with mock.patch.object(wb_classic_probe.wb_go_outbound, "urlopen", side_effect=_open_seq), \
     mock.patch.object(wb_proxy, "aggregate_stream",
                       return_value={"choices": [{"message": {"content": "OK"}}]}), \
     mock.patch.object(wb_accounts, "activate_intl_trial",
                       return_value={"ok": True, "activated": True, "country": "HK", "trial_claimed": True}) as m_act2:
    row_ok = wb_classic_probe.probe_account(acc_14017, model="deepseek-v4.1-flash")

check("429/14017 触发一次激活", m_act2.call_count, 1)
check("429/14017 重测返回 ok=True", row_ok["ok"], True)
check("429/14017 带 trialActivated 标记", row_ok.get("trialActivated"), True)

print("\nPASSED: %d  FAILED: %d" % (PASS, FAIL))
if FAIL:
    sys.exit(1)
print("ALL PASS")
