"""Chrome, isolated loopback panel and simulated process handoff."""
from playwright.sync_api import expect, sync_playwright

from test_compatibility import sandbox


def check(browser, url):
    page = browser.new_page(viewport={"width": 390, "height": 840}, service_workers="block")
    enabled = False
    job = "abcdef0123456789abcdef01"
    data = dict(state="offer", storage="jsonl", reason="ready", accounts=7, requests=321,
                tokens=981, credit=0.125, backup="copy-<b>x</b>.zip", phase="check",
                percent=0, processed=0, total=321)
    calls, errors, polls = [], [], []
    wizard = url + "/settings/gateway/wizard"

    def intercept(route):
        r = route.request
        if not r.url.startswith(url + "/"):
            return route.abort()
        if r.url == url + "/settings":
            settings = route.fetch().json()
            settings.pop("gateway_wizard", None)
            settings["usage_upgrade_bytes"] = 0
            if enabled:
                settings.update(gateway_wizard=True, usage_upgrade_bytes=10000)
            return route.fulfill(json=settings)
        if r.url == wizard:
            action = r.post_data_json["action"] if r.method == "POST" else "get"
            calls.append(action)
            if action == "start":
                data.update(state="running", job=job)
            elif action != "get":
                data["state"] = dict(later="later", keep="kept", review="offer", dismiss="kept")[action]
            return route.fulfill(json=dict(ok=True, wizard=data))
        if r.url == url + "/upgrade/progress":
            polls.append(r.headers.get("x-wb-upgrade-id"))
            if len(polls) in (1, 2, 4):
                return route.abort()
            if len(polls) == 3:
                return route.fulfill(json=dict(phase="convert", percent=50, processed=160, total=321))
            data.update(state="done", phase="done", percent=100)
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

    def button(action):
        return dialog.locator(f'button[data-wiz="{action}"]')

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
    choice = loc("#goCoreNoticeDialog")
    expect(choice).to_be_visible()
    page.keyboard.press("Escape")
    expect(choice).to_be_visible()
    loc("#gcnSwitchPython").click()
    expect(choice).to_be_hidden()
    expect(review).to_be_hidden()
    assert not calls
    enabled = True
    open_panel()
    expect(dialog).to_be_visible()
    expect(loc("#usageUpgrade")).to_be_hidden()
    expect(loc("#gwAccounts")).to_have_text("7")
    expect(loc("#gwRequests")).to_have_text("321")
    expect(loc("#gwCredit")).to_have_text("0.125")
    expect(loc("#gwBackup")).to_contain_text(data["backup"])
    assert not loc("#gwBackup b").count()
    assert dialog.evaluate("d=>d.scrollWidth<=d.clientWidth")
    page.evaluate("WB_I18N.set('en')")
    expect(loc("#gwInfo")).to_contain_text("convert JSONL")
    button("later").click()
    expect(dialog).to_be_hidden()
    open_panel()
    expect(dialog).to_be_hidden()
    data.update(storage="sqlite", reason="policy")
    review.click()
    expect(button("start")).to_be_disabled()
    expect(loc("#gwInfo")).to_contain_text("without conversion")
    page.evaluate("WB_I18N.set('zh-Hant')")
    expect(loc("#gwResult")).to_contain_text("不相容")
    button("keep").click()
    expect(dialog).to_be_hidden()
    open_panel()
    expect(dialog).to_be_hidden()
    data.update(state="failed", reason="backup")
    open_panel()
    expect(loc("#gwResult")).to_contain_text("備份失敗")
    button("dismiss").click()
    expect(dialog).to_be_hidden()
    data.update(storage="jsonl", reason="ready")
    review.click()
    button("start").click()
    expect(loc("#gwProgress")).to_be_visible()
    assert page.evaluate("sessionStorage.wbUpgradeJob") == job
    expect(loc("#gwPhase")).to_contain_text("160 / 321", timeout=9000)
    expect(loc("#panelPwdInput")).to_be_visible(timeout=14000)
    assert page.evaluate("sessionStorage.getItem('wbUpgradeJob')") is None
    assert len(polls) >= 6 and set(polls) == {job}
    assert calls.count("start") == 1 and calls.count("review") == 2
    open_panel()
    expect(loc("#gwTitle")).to_have_text("升級成功")
    button("dismiss").click()
    expect(dialog).to_be_hidden()
    assert not errors, errors
    page.close()


if __name__ == "__main__":
    with sync_playwright() as p, sandbox("python") as (gw, _), gw:
        browser = p.chromium.launch(channel="chrome", headless=True)
        check(browser, gw.base_url)
        browser.close()
        print("PASS wizard, languages, choices, progress ticket, reconnect and reports")
