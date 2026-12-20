# -*- coding: utf-8 -*-
"""Optional Playwright adapter for wb_raccoon_claim_worker.

A BrowserSession is bound to a caller-supplied origin and isolated profile.
It never reads the gateway account directory. Importing this module does not
start a browser or install anything. Real-account wiring is intentionally not
included in the mock-first delivery.
"""
import json
import time

from wb_raccoon_claim_worker import ClaimPageError, ClaimPreparationError


class BrowserSession:
    def __init__(self, page, context=None, browser=None, clock=time.time):
        self.page = page
        self.context = context
        self.browser = browser
        self.clock = clock
        self._claim_response = None
        self._prepare_response = None
        self._closed = False

    @classmethod
    def launch(cls, origin, profile_dir, headless=False, executable_path="",
               timeout_ms=45000, home_path="/work/home"):
        """Launch an isolated browser only when the caller explicitly requests it."""
        sync_playwright = __import__("playwright.sync_api",
                                     fromlist=["sync_playwright"]).sync_playwright
        origin = str(origin or "").rstrip("/")
        if not origin.startswith(("http://", "https://")):
            raise ValueError("browser origin must be HTTP(S)")
        pw = sync_playwright().start()
        try:
            browser = pw.chromium.launch(
                headless=bool(headless),
                **({"executable_path": executable_path} if executable_path else {}),
            )
            context = browser.new_context(
                locale="zh-CN", timezone_id="Asia/Shanghai",
                viewport={"width": 1280, "height": 900},
            )
            page = context.new_page()
            page.set_default_timeout(int(timeout_ms))
            session = cls(page, context=context, browser=browser)
            session._pw = pw
            session.goto(origin + str(home_path or "/work/home"))
            return session
        except Exception:
            pw.stop()
            raise

    def goto(self, url):
        self.page.goto(url, wait_until="domcontentloaded")
        if "/login" in str(self.page.url):
            raise ClaimPageError("网页登录态失效，请先完成官方登录",
                                 kind="auth_required")

    def prepare(self):
        # The page itself calls prepare so its session, origin and client state
        # stay together; the token is returned only inside this browser context.
        self._prepare_response = None
        result = self.page.evaluate("""async () => {
          const response = await fetch('/api/web/points/v2/daily-claim/prepare', {
            method: 'POST', credentials: 'include',
            headers: {'Accept': 'application/json', 'Content-Type': 'application/json'},
            body: '{}'
          });
          const payload = await response.json().catch(() => ({}));
          return {httpStatus: response.status, ...payload};
        }""")
        data = result.get("data") if isinstance(result.get("data"), dict) else {}
        return {"code": result.get("code"), "claim_token": data.get("claim_token"),
                "points": data.get("points"), "raw": result}

    def claim_on_official_page(self, claim_token):
        """Click the official button; hand off any official human verification."""
        if not claim_token:
            raise ClaimPageError("缺少页面内领取令牌", kind="failed")
        # A token captured by a previous attempt is not replayed after expiry.
        self._claim_response = None
        self.page.evaluate("token => { window.__wbDailyClaim = {token, response: null}; }",
                           claim_token)
        self.page.on("response", self._on_response)
        try:
            button = self.page.get_by_role("button", name="领取积分", exact=True).first
            button.wait_for(state="visible", timeout=15000)
            button.click()
            deadline = self.clock() + 90
            while self.clock() < deadline:
                result = self._claim_response
                if isinstance(result, dict):
                    data = result.get("data") if isinstance(result.get("data"), dict) else {}
                    return {"code": result.get("code"), "status": data.get("status"),
                            "granted_points": data.get("granted_points"),
                            "available_points": data.get("available_points"),
                            "message": result.get("message") or ""}
                captcha = self.page.locator(
                    "#aliyunCaptcha-window-popup, [data-raccoon-daily-claim-captcha]")
                if captcha.count() and captcha.first.is_visible():
                    return {"code": 1000201, "status": "action_required"}
                if "/login" in str(self.page.url):
                    raise ClaimPageError("网页登录态失效，请先完成官方登录",
                                         kind="auth_required")
                time.sleep(0.25)
            return {"code": 1000205, "status": "processing"}
        finally:
            try:
                self.page.remove_listener("response", self._on_response)
            except Exception:
                pass

    def _on_response(self, response):
        try:
            url = str(response.url).split("?", 1)[0]
            if url.endswith("/api/web/points/v2/daily-claim/prepare"):
                body = response.body()
                self._prepare_response = json.loads(body.decode("utf-8")) if body else {}
                return
            if url.endswith("/api/web/points/v2/daily-claim"):
                body = response.body()
                payload = json.loads(body.decode("utf-8")) if body else {}
                self._claim_response = {"httpStatus": response.status, **payload}
        except Exception:
            # The polling path also reads the response captured by page JS.
            pass

    def close(self):
        # On action_required the caller may choose to keep this session alive
        # for a later join; run() closes only sessions it owns after completion.
        if self._closed:
            return
        self._closed = True
        errors = []
        for obj, method in ((self.context, "close"), (self.browser, "close"),
                            (getattr(self, "_pw", None), "stop")):
            if obj is None:
                continue
            try:
                getattr(obj, method)()
            except Exception as exc:
                errors.append(str(exc))
        if errors:
            raise ClaimPageError("浏览器关闭失败", kind="unavailable",
                                 retry=False)
