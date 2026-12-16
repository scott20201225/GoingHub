"""Chrome, isolated loopback panel and unified onboarding/migration flow."""
from playwright.sync_api import expect, sync_playwright

from test_compatibility import sandbox


def check(browser, url):
    page = browser.new_page(viewport={"width": 390, "height": 840}, service_workers="block")
    enabled = False
    confirmed = False
    confirmed_engine = None
    job = "abcdef0123456789abcdef01"
    wiz_data = dict(state="offer", storage="jsonl", reason="ready", accounts=7, requests=321,
                    tokens=981, credit=0.125, backup="copy-<b>x</b>.zip", phase="check",
                    percent=0, processed=0, total=321)
    calls, errors, polls = [], [], []
    onboarding_url = url + "/settings/gateway/onboarding"

    def make_snap():
        req = (not confirmed) or wiz_data["state"] in ("offer", "running", "done", "failed")
        return {
            "ok": True,
            "onboarding": {
                "required": req,
                "confirmed": confirmed,
                "confirmed_engine": confirmed_engine,
                "repo_profile": "hub",
                "recommended_engine": "python",
                "launch_mode": "unified" if enabled else "direct",
                "running_engine": "go" if wiz_data["state"] == "done" else "python",
                "target_engine": "go" if wiz_data["state"] == "done" else "python",
                "locked": False,
                "lock_reason": None,
                "go_available": True,
                "go_reason": wiz_data["reason"],
                "storage": wiz_data["storage"],
                "converted": wiz_data["storage"] == "sqlite",
                "wizard_converted": bool(wiz_data.get("converted_jsonl")),
                "accounts": wiz_data["accounts"],
                "requests": wiz_data["requests"],
                "tokens": wiz_data["tokens"],
                "credit": wiz_data["credit"],
                "usage_bytes": 10000 if wiz_data["storage"] == "jsonl" else 0,
                "wizard": wiz_data if enabled and wiz_data["state"] != "closed" else None,
            },
        }

    def intercept(route):
        nonlocal confirmed, confirmed_engine
        r = route.request
        if not r.url.startswith(url + "/"):
            return route.abort()
        if r.url == url + "/settings":
            settings = route.fetch().json()
            settings.pop("gateway_wizard", None)
            settings["usage_upgrade_bytes"] = 0
            if enabled:
                settings.update(gateway_wizard=True, usage_upgrade_bytes=0)
            return route.fulfill(json=settings)
        if r.url.startswith(onboarding_url):
            if r.method == "GET":
                return route.fulfill(json=make_snap())
            payload = r.post_data_json
            action = payload["action"]
            calls.append((action, payload.get("convert_sqlite")))
            if action == "choose_python":
                confirmed = True
                confirmed_engine = "python"
                wiz_data["state"] = "kept" if enabled else "closed"
                return route.fulfill(json={"ok": True, "result": "done",
                                           "restart_required": False, "switching": False,
                                           "onboarding": make_snap()["onboarding"]})
            if action == "review":
                wiz_data["state"] = "offer"
                return route.fulfill(json={"ok": True, "result": "review",
                                           "onboarding": make_snap()["onboarding"]})
            if action == "choose_go":
                if wiz_data["reason"] != "ready":
                    wiz_data.update(state="failed", phase="failed")
                    return route.fulfill(json={"ok": True, "result": "failed",
                                               "wizard": wiz_data,
                                               "onboarding": make_snap()["onboarding"]})
                wiz_data.update(state="running", job=job)
                return route.fulfill(json={"ok": True, "result": "converting",
                                           "wizard": wiz_data,
                                           "onboarding": make_snap()["onboarding"]})
            if action == "dismiss":
                confirmed = True
                confirmed_engine = "go" if wiz_data["state"] == "done" else "python"
                wiz_data["state"] = "closed" if wiz_data["state"] == "done" else "kept"
                return route.fulfill(json={"ok": True, "result": "done",
                                           "onboarding": make_snap()["onboarding"]})
        if r.url == url + "/upgrade/progress":
            polls.append(r.headers.get("x-wb-upgrade-id"))
            if len(polls) in (1, 2, 4):
                return route.abort()
            if len(polls) == 3:
                return route.fulfill(json=dict(phase="convert", percent=50, processed=160, total=321))
            wiz_data.update(state="done", phase="done", percent=100, storage="sqlite", converted_jsonl=True)
            return route.fulfill(json=dict(phase="done", percent=100, processed=321, total=321))
        if r.url == url + "/health" and polls:
            assert "x-wb-upgrade-id" not in r.headers
            return route.fulfill(json=dict(ok=len(polls) != 5, upgrading=len(polls) == 5))
        if r.method == "POST" and r.url.startswith(url + "/settings/"):
            errors.append(r.url)
            return route.abort()
        return route.continue_()

    page.route("**/*", intercept)
    page.on("pageerror", lambda e: errors.append(str(e)))
    loc = page.locator
    dialog = loc("#gatewayWizard")
    review = loc("#gwReview")

    def open_panel():
        if page.url.startswith(url):
            page.evaluate("panelClearToken()")
        page.set_default_timeout(7000)
        page.goto(url + "/?tab=settings&group=kernel", wait_until="domcontentloaded")
        page.fill("#panelPwdInput", "admin")
        loc('button[onclick="submitPanelLogin()"]').click()
        page.wait_for_function("PANEL_READY")
        expect(loc("#kernelPanel")).to_be_visible()
        page.evaluate("loadSettings(false)")

    open_panel()
    expect(dialog).to_be_visible()
    assert not loc("#goCoreNoticeDialog").count()
    assert not loc("#usageUpgrade").count()
    expect(loc("#gwAccounts")).to_contain_text("7")
    expect(loc("#gwRequests")).to_contain_text("321")
    expect(loc("#gwRecPython")).to_be_visible()
    expect(loc("#gwRecPython")).to_contain_text("稳定")
    expect(loc("#gwRecGo")).to_be_visible()
    expect(loc("#gwRecGo")).to_contain_text("性能好")
    expect(loc("#gwGoLink")).to_be_hidden()
    assert dialog.evaluate("d=>d.scrollWidth<=d.clientWidth + 1")

    # ESC cannot skip mandatory initial onboarding.
    page.keyboard.press("Escape")
    expect(dialog).to_be_visible()

    # Step 1 Python -> Step 2 JSONL choice -> Back -> Keep JSONL -> Step 3 Done.
    loc("#gwChoosePython").click()
    expect(loc("#gwStepStorage")).to_be_visible()
    loc("#gwStorageBack").click()
    expect(loc("#gwStepSelect")).to_be_visible()
    loc("#gwChoosePython").click()
    loc("#gwKeepJsonl").click()
    expect(loc("#gwStepDone")).to_be_visible()
    expect(loc("#gwChecklist")).to_contain_text("内核选择完成")
    dialog.locator('button[data-wiz="dismiss"]').click()
    expect(dialog).to_be_hidden()

    # Re-opening panel after confirmation shows zero popups.
    open_panel()
    expect(dialog).to_be_hidden()

    # Re-open unified wizard from Settings -> Go blocked -> failed -> review -> Go conversion.
    enabled = True
    wiz_data.update(storage="sqlite", reason="policy")
    review.click()
    expect(dialog).to_be_visible()
    expect(loc("#gwChooseGo")).to_be_disabled()
    page.evaluate("WB_I18N.set('zh-Hant')")
    expect(loc("#gwResult")).to_contain_text("不相容")
    page.evaluate("WB_I18N.set('en')")
    expect(loc("#gwResult")).to_contain_text("Incompatible")

    wiz_data.update(state="failed", reason="backup")
    open_panel()
    expect(loc("#gwResult")).to_contain_text("Backup failed")
    expect(loc("#gwBackup")).to_contain_text(wiz_data["backup"])
    assert not loc("#gwBackup b").count()

    wiz_data.update(storage="jsonl", reason="ready")
    dialog.locator('button[data-wiz="review"]').click()
    expect(loc("#gwChooseGo")).to_be_enabled()
    loc("#gwChooseGo").click()
    expect(loc("#gwProgress")).to_be_visible()
    assert page.evaluate("sessionStorage.wbUpgradeJob") == job
    expect(loc("#gwPhase")).to_contain_text("160 / 321", timeout=9000)
    expect(loc("#panelPwdInput")).to_be_visible(timeout=14000)
    assert page.evaluate("sessionStorage.getItem('wbUpgradeJob')") is None
    assert len(polls) >= 6 and set(polls) == {job}

    open_panel()
    expect(loc("#gwTitle")).to_have_text("Upgrade complete")
    expect(loc("#gwChecklist")).to_contain_text("SQLite conversion complete")
    expect(loc("#gwChecklist")).to_contain_text("321")
    dialog.locator('button[data-wiz="dismiss"]').click()
    expect(dialog).to_be_hidden()
    assert ("choose_python", False) in calls
    assert ("choose_go", None) in calls
    assert not errors, errors
    page.close()


if __name__ == "__main__":
    with sync_playwright() as p, sandbox("python") as (gw, _), gw:
        browser = p.chromium.launch(channel="chrome", headless=True)
        check(browser, gw.base_url)
        browser.close()
        print("PASS unified wizard UI, languages, XSS safety and handoff")
