# -*- coding: utf-8 -*-
"""Raccoon daily-claim worker: official-page automation with human handoff.

This module deliberately has no account-pool lookup and no scheduler. A caller
injects a Probe, a BrowserSession and (only when needed) a session factory.
The real browser implementation lives in wb_raccoon_claim_browser.py; tests
use only local fakes. No captcha solving, stealth flags, profile rotation or
captcha token transport is implemented here.
"""
import threading
import time

OUTCOMES = {
    "claimed", "already_claimed", "not_claimable", "action_required",
    "processing", "unknown", "auth_required", "cooldown", "busy",
    "unavailable", "failed", "not_eligible",
}
SUCCESS = {"claimed", "already_claimed"}
TERMINAL = SUCCESS | {"not_claimable", "auth_required", "cooldown",
                      "unavailable", "failed", "not_eligible"}


class ClaimError(Exception):
    kind = "failed"
    retry = False

    def __init__(self, message, kind=None, retry=None, code=None):
        super().__init__(str(message))
        self.kind = kind or self.kind
        self.retry = self.retry if retry is None else bool(retry)
        self.code = code


class ClaimProbeError(ClaimError):
    pass


class ClaimPreparationError(ClaimError):
    pass


class ClaimPageError(ClaimError):
    pass


def outcome(status, message, **fields):
    if status not in OUTCOMES:
        raise ValueError("unknown claim outcome: %s" % status)
    value = {"ok": status in SUCCESS, "status": status, "message": str(message)}
    value.update(fields)
    return value


def error_kind(code):
    """Official daily-claim error code -> next state, never blind resubmission."""
    table = {
        1000201: ("action_required", "验证码未通过，请在官方页面重新完成验证"),
        1000202: ("unavailable", "官方验证码暂不可用"),
        1000203: ("not_eligible", "领取令牌已过期，请重新准备"),
        1000204: ("already_claimed", "今日每日积分已领取"),
        1000205: ("processing", "上游正在处理，等待核验"),
        1000206: ("failed", "上游领取失败"),
        1000207: ("not_eligible", "领取令牌已过期，请重新准备"),
    }
    return table.get(code, ("failed", "上游返回未知领取错误"))


class DailyClaimWorker:
    """One account, one official-page claim at a time."""

    def __init__(self, probe, browser=None, session_factory=None, cooldown=False,
                 clock=time.time, wait=time.sleep, max_attempts=2,
                 processing_attempts=2, processing_wait=1.0):
        self.probe = probe
        self.browser = browser
        self.session_factory = session_factory
        self.cooldown = bool(cooldown)
        self.clock = clock
        self.wait = wait
        self.max_attempts = max(1, int(max_attempts))
        self.processing_attempts = max(1, int(processing_attempts))
        self.processing_wait = max(0.0, float(processing_wait))
        self.events = []
        self._thread = None
        self._lock = threading.Lock()
        self.session = None

    def _event(self, phase, **fields):
        entry = {"phase": phase, "at": self.clock()}
        entry.update(fields)
        self.events.append(entry)

    def _status(self):
        state = self.probe.daily_claim_state()
        enabled = state.get("enabled") is True
        status = state.get("status")
        if enabled and status in ("claimable", "claimed"):
            return status
        # Existing gateway bill evidence remains authoritative for legacy accounts.
        if self.probe.daily_grant_confirmed():
            return "claimed"
        return "not_claimable" if not enabled else "unknown"

    def _claimed_result(self, status="claimed"):
        state = self.probe.daily_claim_state()
        data = state.get("data") if isinstance(state.get("data"), dict) else {}
        points = data.get("points")
        return outcome(status, "今日每日积分已领取" if status == "claimed"
                       else "今日每日积分此前已领取", points=points)

    def _session(self):
        if self.browser is not None:
            return self.browser
        if self.session_factory is None:
            raise ClaimPageError("未配置领取浏览器工作器", kind="unavailable")
        return self.session_factory()

    def _await_processing(self):
        for index in range(self.processing_attempts):
            if index:
                self.wait(self.processing_wait)
            status = self._status()
            self._event("verify", status=status)
            if status == "claimed":
                return self._claimed_result()
            if status != "unknown":
                return outcome("unknown", "领取结果待确认，未重复提交", claim_status=status)
        return outcome("unknown", "领取结果仍待确认，未重复提交")

    def run(self):
        if self.cooldown:
            return outcome("cooldown", "账号处于风控冷却期，未启动领取")
        try:
            status = self._status()
        except ClaimError as exc:
            return outcome(exc.kind, str(exc), code=exc.code)
        except Exception as exc:
            return outcome("failed", "每日积分状态读取失败：%s" % exc)
        self._event("probe", status=status)
        if status == "claimed":
            return self._claimed_result("already_claimed")
        if status != "claimable":
            return outcome("not_claimable", "当前没有可领取的每日积分", claim_status=status)

        session = None
        try:
            session = self._session()
            if getattr(session, "keep_open", False):
                self.session = session
            return self._claim_with_retries(session)
        except ClaimError as exc:
            self._event("error", kind=exc.kind)
            if exc.kind == "not_eligible" and exc.retry:
                return self._await_processing()
            return outcome(exc.kind, str(exc), code=exc.code)
        except Exception as exc:
            return outcome("failed", "领取工作器异常：%s" % exc)
        finally:
            self.session = session
            if session is not None and not getattr(session, "keep_open", False):
                try:
                    session.close()
                except Exception:
                    pass

    def _claim_with_retries(self, session):
        for attempt in range(1, self.max_attempts + 1):
            self._event("prepare", attempt=attempt)
            prepared = session.prepare()
            code = prepared.get("code")
            if code == 1000204:
                return self._claimed_result("already_claimed")
            if code in (1000205,):
                return self._await_processing()
            if code in (1000203, 1000207):
                if attempt < self.max_attempts:
                    continue
                raise ClaimPreparationError("领取令牌多次过期", kind="not_eligible")
            if code not in (None, 0, "0"):
                kind, message = error_kind(code)
                raise ClaimPreparationError(message, kind=kind, code=code)
            token = prepared.get("claim_token")
            if not token:
                raise ClaimPreparationError("领取准备未返回 claim_token", kind="failed")

            # The official page owns its own prepare/captcha/claim JavaScript.
            # We only click its claim button and observe the resulting response.
            self._event("page_claim", attempt=attempt)
            result = session.claim_on_official_page(token)
            code = result.get("code")
            if code in (0, "0"):
                return self._verify_after_claim()
            if code == 1000204:
                return self._claimed_result("already_claimed")
            if code in (1000203, 1000207) and attempt < self.max_attempts:
                continue
            if code == 1000205:
                return self._await_processing()
            kind, message = error_kind(code)
            if kind == "action_required":
                self._event("human_required", code=code)
                session.keep_open = True
                return outcome("action_required",
                               "请在已打开的官方页面完成人机验证；网关将等待核验",
                               code=code)
            raise ClaimPageError(message or result.get("message") or "领取失败",
                                 kind=kind, code=code)
        return outcome("failed", "领取准备多次失败，未重复提交")

    def _verify_after_claim(self):
        self._event("verify", status="claimed_response")
        try:
            status = self._status()
        except Exception:
            status = "unknown"
        if status == "claimed":
            return self._claimed_result()
        # A claimed response without visible status is not proof of idempotency:
        # do not send another claim, report the confirmation gap explicitly.
        return outcome("unknown", "已收到领取回执，但状态尚未确认；未重复提交",
                       claim_status=status)

    def run_async(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._thread = threading.Thread(target=self.run,
                                            name="raccoon-daily-claim", daemon=True)
            self._thread.start()
            return True

    def join(self, timeout=None):
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
