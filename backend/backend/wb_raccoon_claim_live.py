# -*- coding: utf-8 -*-
"""Persistent-profile, Cookie-authenticated daily-claim runner for Raccoon.

Compared with the mock-first browser adapter this launcher:
  * keeps a long-lived Chromium profile (device fingerprint persistence);
  * authenticates with the official xhx_token/raccoon_token cookies instead of
    intercepting fetch() — the page bootstraps its own IAM session;
  * reuses the existing /raccoon/accounts/checkin probe for verification so the
    persisted account state stays the single source of truth.

Usage (own account only):
    python wb_raccoon_claim_live.py UID [--wait-human] [--headed]
        [--profile DIR] [--output FILE]
"""
import argparse
import json
import os
import random
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import wb_raccoon as R  # noqa: E402
from wb_raccoon_claim_browser import BrowserSession  # noqa: E402

EXECUTABLE = os.environ.get("WB_RACCOON_BROWSER", "")
ORIGIN = "https://xiaohuanxiong.com"
DEFAULT_PROFILE = os.path.expanduser("~/.local/share/wb-raccoon-claim")

# Device shapes tried in order. Each one keeps its own profile directory so the
# browser cache, storage and fingerprint stay consistent within a profile.
PROFILES = (
    {
        "name": "chrome-desktop", "user_agent": "", "viewport": {"width": 1366, "height": 900},
        "is_mobile": False, "has_touch": False, "device_scale_factor": 1,
    },
    {
        "name": "iphone-safari",
        "user_agent": ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) "
                       "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 "
                       "Mobile/15E148 Safari/604.1"),
        "viewport": {"width": 390, "height": 844},
        "is_mobile": True, "has_touch": True, "device_scale_factor": 3,
    },
    {
        "name": "android-webview",
        "user_agent": ("Mozilla/5.0 (Linux; Android 17; 23013RK75C Build/CP2A.260605.016; wv) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 "
                       "Chrome/159.0.8154.58 Mobile Safari/537.36"),
        "viewport": {"width": 412, "height": 915},
        "is_mobile": True, "has_touch": True, "device_scale_factor": 2.75,
    },
)


class ClaimPageTimeout(Exception):
    """官方页面没有在预算内出现领取结果，需要人工接管。"""


def load_account(accounts_dir, uid):
    cfg = R.load_config(accounts_dir)
    pool = R.pool_for(accounts_dir, trigger_auto=False)
    acct = pool.get(uid)
    if acct is None:
        raise RuntimeError("账号不在池中: %s" % uid)
    return cfg, acct


def account_token(acct):
    token = acct.access_token()
    if not token:
        raise RuntimeError("账号缺少 access_token")
    return token


def make_session(acct, profile_dir, headless, executable, profile=None,
                 home_path="/work/home"):
    """Start Chromium with the account's own proxy and persistent browser profile."""
    sync_playwright = __import__("playwright.sync_api",
                                 fromlist=["sync_playwright"]).sync_playwright
    shape = profile or PROFILES[0]
    dir_path = os.path.join(profile_dir, shape["name"])
    os.makedirs(dir_path, exist_ok=True)
    proxy = str(getattr(acct, "proxy", "") or "").strip()
    if proxy and not proxy.startswith(("http://", "https://", "socks4://", "socks5://")):
        raise ValueError("该账号的代理协议不受浏览器支持")
    pw = sync_playwright().start()
    try:
        kwargs = dict(
            locale="zh-CN", timezone_id="Asia/Shanghai",
            viewport=shape["viewport"], accept_downloads=False,
            args=["--window-size=1400,960", "--window-position=60,40"],
        )
        if shape.get("user_agent"):
            kwargs.update(user_agent=shape["user_agent"],
                          is_mobile=shape["is_mobile"],
                          has_touch=shape["has_touch"],
                          device_scale_factor=shape["device_scale_factor"])
        proxy_cfg = {"server": proxy} if proxy else None
        if proxy_cfg:
            kwargs["proxy"] = proxy_cfg
        context = pw.chromium.launch_persistent_context(
            dir_path, headless=headless, executable_path=executable, **kwargs)
        page = context.pages[0] if context.pages else context.new_page()
        context.add_cookies([{
            "name": name, "value": account_token(acct),
            "domain": ".xiaohuanxiong.com", "path": "/",
            "secure": True, "sameSite": "Lax",
        } for name in ("xhx_token", "raccoon_token")])
        session = BrowserSession(page, context=context, browser=None)
        session._pw = pw
        session.keep_open = True
        session.goto(ORIGIN + home_path)
        return session
    except Exception:
        pw.stop()
        raise


def identity(session, token=""):
    data = session.page.evaluate("""async (token) => {
      const r = await fetch('/api/web/auth/v1/user_info', {credentials: 'include',
        headers: token ? {Authorization: `Bearer ${token}`} : {}});
      const d = await r.json().catch(() => ({}));
      return {code: d.code, id: String(d.data?.id || d.data?.user_id || ''),
              name: d.data?.name || '', url: location.href};
    }""", token)
    return data


def claim_state(session, token=""):
    return session.page.evaluate("""async (token) => {
      const r = await fetch('/api/web/office/v3/setting_info', {credentials: 'include',
        headers: token ? {Authorization: `Bearer ${token}`} : {}});
      const d = await r.json().catch(() => ({}));
      const c = d.data?.daily_point_claim;
      return c && typeof c === 'object'
        ? {enabled: c.enabled === true, status: c.status || 'unknown', data: c}
        : {enabled: false, status: 'unknown', data: c || null};
    }""", token)


def prepare(session, token):
    return session.page.evaluate("""async (token) => {
      const r = await fetch('/api/web/points/v2/daily-claim/prepare', {
        method: 'POST', credentials: 'include',
        headers: {'Accept': 'application/json', 'Content-Type': 'application/json',
                  'Authorization': `Bearer ${token}`}, body: '{}'});
      const d = await r.json().catch(() => ({}));
      return {httpStatus: r.status, ...d};
    }""", token)


def click_account_card(session, name=""):
    """官方首页领取卡片在账号菜单内；点击头像区域的昵称/余额。"""
    page = session.page
    try:
        if name:
            target = page.get_by_text(name, exact=True).first
            if target.count():
                target.click(timeout=6000)
                return
    except Exception:
        pass
    # 退化：找余额数字按钮（例如 "9627 积分"）
    try:
        balance = page.get_by_text("积分", exact=False).first
        if balance.count():
            balance.click(timeout=6000)
    except Exception:
        pass


def attempt(session, acct, nickname=""):
    """一次官方页面领取尝试：prepare → 点击领取 → 读取响应。"""
    page = session.page
    page.wait_for_timeout(6000)
    click_account_card(session, nickname)
    button = page.get_by_role("button", name="领取积分", exact=True).first
    button.wait_for(state="visible", timeout=15000)
    prepared = prepare(session, account_token(acct))
    data = prepared.get("data") or {}
    result = {"prepare": {"code": prepared.get("code"),
                          "httpStatus": prepared.get("httpStatus"),
                          "message": prepared.get("message") or prepared.get("msg") or "",
                          "has_token": bool(data.get("claim_token"))}}
    if not data.get("claim_token"):
        result["claim"] = {"code": prepared.get("code"), "status": "not_attempted"}
        return result
    try:
        page.keyboard.press("Escape")
        page.wait_for_timeout(300)
    except Exception:
        pass
    result["claim"] = session.claim_on_official_page(data["claim_token"])
    return result


def _run_profile(uid, acct, profile_dir, executable, headless, shape, home_path,
):
    """一个设备画像走一遍：登录态校验 → 读状态 → 点领取（验证转人工）→ 回读。"""
    token = account_token(acct)
    out = {"profile": shape["name"], "stage": "start"}
    session = make_session(acct, profile_dir, headless, executable, shape, home_path,
)
    try:
        info = identity(session, token)
        out["identity"] = {k: (v[:8] if k == "id" else v) for k, v in info.items()}
        if info.get("id") != uid:
            out["stage"] = "identity_mismatch"
            return out, session
        before = claim_state(session, token)
        out["before"] = before
        if before.get("status") == "claimed":
            out["stage"] = "already_claimed"
            return out, session
        if before.get("status") != "claimable":
            out["stage"] = "not_claimable"
            return out, session
        try:
            out.update(attempt(session, acct, info.get("name") or ""))
        except ClaimPageTimeout:
            out["claim"] = {"code": 1000205, "status": "processing"}
        after = claim_state(session, token)
        out["after"] = after
        code = (out.get("claim") or {}).get("code")
        if after.get("status") == "claimed":
            out["stage"] = "claimed"
        elif code == 1000201:
            out["stage"] = "human_required"
        else:
            out["stage"] = "unconfirmed"
        return out, session
    except Exception as exc:
        out.update(stage="error", error=str(exc)[:700])
        return out, session


def _close(session):
    try:
        session.keep_open = False
        session.close()
    except Exception:
        pass


def run(uid, accounts_dir, profile_dir, executable, headless, wait_human,
        output, home_path="/work/home", profiles=None):
    cfg, acct = load_account(accounts_dir, uid)
    result = {"target": uid, "stage": "start", "profile_dir": profile_dir,
              "attempts": []}
    if acct.cool_until and acct.cool_until > time.time():
        result.update(stage="cooldown", ok=False,
                      message="账号处于风控冷却期，未启动领取")
        _save(output, result)
        return result
    shapes = list(profiles or PROFILES)
    for shape in shapes:
        attempt_out, session = _run_profile(
            uid, acct, profile_dir, executable, headless, shape, home_path,
            )
        result["attempts"].append(attempt_out)
        result["profile"] = shape["name"]
        stage = attempt_out.get("stage")
        if stage in ("claimed", "already_claimed"):
            result.update(stage=stage, ok=True,
                          claim=attempt_out.get("claim"),
                          after=attempt_out.get("after") or attempt_out.get("before"))
            _close(session)
            _save(output, result)
            return result
        if stage == "human_required" and wait_human:
            result.update(stage="human_required", ok=False,
                          claim=attempt_out.get("claim"),
                          after=attempt_out.get("after"))
            _save(output, result)
            print("HUMAN_REQUIRED: 请在打开的浏览器中完成验证", flush=True)
            deadline = time.time() + 900
            while time.time() < deadline:
                time.sleep(5)
                after = claim_state(session, account_token(acct))
                if after.get("status") == "claimed":
                    result.update(stage="claimed", ok=True, after=after)
                    _save(output, result)
                    _close(session)
                    return result
            result["message"] = "等待人工验证超时"
            _close(session)
            _save(output, result)
            return result
        _close(session)
        time.sleep(random.uniform(1.0, 3.0))
    if any(a.get("stage") == "human_required" for a in result["attempts"]):
        result.update(stage="human_required", ok=False,
                      message="官方验证未通过，请在小浣熊客户端完成人机验证")
    else:
        result.update(stage="failed", ok=False, message="全部设备画像均未领到")
    _save(output, result)
    return result


def _save(path, result):
    if not path:
        return
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("uid")
    parser.add_argument("--accounts-dir", required=True)
    parser.add_argument("--profile", default=DEFAULT_PROFILE)
    parser.add_argument("--executable", default=EXECUTABLE)
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--wait-human", action="store_true")
    parser.add_argument("--output", default="")
    parser.add_argument("--home-path", default="/work/home")
    parser.add_argument("--profiles", default="",
                        help="逗号分隔的设备画像顺序，默认 chrome-desktop,iphone-safari,android-webview")
    args = parser.parse_args(argv)
    shapes = None
    if args.profiles:
        wanted = [p.strip() for p in args.profiles.split(",") if p.strip()]
        shapes = [p for p in PROFILES if p["name"] in wanted] or None
    result = run(args.uid, args.accounts_dir, args.profile, args.executable,
                 headless=not args.headed, wait_human=args.wait_human,
                 output=args.output, home_path=args.home_path, profiles=shapes)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
