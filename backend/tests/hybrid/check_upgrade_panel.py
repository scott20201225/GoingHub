"""Chrome acceptance for upgrade choices. Intercept all engine writes and shutdown."""
from playwright.sync_api import expect, sync_playwright

from check_panel import login
from test_compatibility import sandbox


def check(browser, url):
    page = browser.new_page(viewport={"width": 390, "height": 950}, service_workers="block")
    endpoint = url + "/settings/gateway"
    calls, dialogs, errors = [], [], []
    fixture = dict(running="python", saved=dict(mode="python"), sqlite=True, go_available=True,
                   uptime_s=90, generation=1, runtime=dict(ok=True, active_engine="python"))
    upgrade = dict(enabled=True, mode="python", next="python", locked=False,
                   reason="rollback", backup="archive-<b>test</b>.zip")
    response = dict(ok=True, restart_required=True)

    def intercept(route):
        req = route.request
        if not req.url.startswith(url + "/"):
            return route.abort()
        if req.url == endpoint and req.method == "GET":
            return route.fulfill(json=fixture)
        if req.url == endpoint + "/next-engine":
            calls.append((req.method, req.post_data_json))
            if not response.get("ok"):
                return route.fulfill(status=409, json={"error":{"message":"engine_selection_unavailable"}})
            upgrade["next"] = req.post_data_json["engine"]
            return route.fulfill(json=response)
        if req.url.startswith(endpoint) or req.url in (url + "/shutdown", url + "/settings/save"):
            errors.append(req.url)
            return route.abort()
        return route.continue_()

    def confirm(dialog):
        dialogs.append(dialog.message)
        if len(dialogs) == 1:
            dialog.dismiss()
        else:
            dialog.accept()

    page.on("dialog", confirm)
    page.route("**/*", intercept)
    page.on("pageerror", lambda e: errors.append(str(e)))
    login(page, url)
    # The compact layout normally scrolls and animates when settings groups
    # change. Keep pointer targets stationary for Chrome's native confirm.
    page.add_style_tag(content="* {scroll-behavior:auto!important;transition:none!important;animation:none!important}")
    loc = page.locator
    box = loc("#kernelUpgrade")
    go, back = loc("#kernelSwitchGo"), loc("#kernelRollback")
    status = loc("#kernelUpgradeStatus")

    def submit(button):
        expect(button).to_be_visible()
        expect(button).to_be_enabled()
        before = len(calls)
        with page.expect_response(endpoint + "/next-engine") as result:
            # Activate the real enabled DOM button atomically. A mobile
            # layout shift between mouse-down and mouse-up can lose a click.
            button.evaluate("button => button.click()")
            assert len(dialogs) == before + 2, (dialogs, errors)
        assert result.value.status == (200 if response.get("ok") else 409)
        assert len(calls) == before + 1

    def refresh():
        with page.expect_response(endpoint):
            loc("#kernelRefresh").click()
        expect(loc("#kernelRefresh")).to_be_enabled()

    expect(loc("#kernelApply")).to_be_enabled()
    expect(box).to_be_hidden()
    fixture["upgrade"] = upgrade
    refresh()
    expect(box).to_be_visible()
    expect(loc("#kernelApply")).to_be_disabled()
    expect(loc("#kernelModes")).to_be_hidden()
    expect(loc("#kernelSelftest")).to_be_visible()
    expect(loc("#kernelUpgradeBackup")).to_have_text(upgrade["backup"])
    expect(box.locator("bdi b")).to_have_count(0)
    expect(go).to_be_enabled()
    go.evaluate("button => button.click()")
    assert not calls and "手动重启" in dialogs[0]
    submit(go)
    expect(status).to_contain_text("手动重启容器或启动器")
    expect(loc("#kernelUpgradeNext")).to_have_text("Go")
    assert calls == [("POST", {"engine": "go"})]
    for lang, title, choice in [("en", "Upgrade check", "Switch to Go"),
                                ("zh-Hant", "升級檢查", "切回 Go"), ("zh", "升级检查", "切回 Go")]:
        page.evaluate("s=>WB_I18N.set(s)", lang)
        expect(box.locator("h3")).to_have_text(title)
        expect(go).to_have_text(choice)
        expect(loc("#kernelUpgradeNext")).to_have_text("Go")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        if lang == "en":
            assert not box.evaluate(r"e=>/[\u3400-\u9fff]/.test(e.innerText)")
    upgrade.update(reason="ready", locked=True, backup="", next="python")
    refresh()
    expect(go).to_be_disabled()
    expect(loc("#kernelUpgradeBackup")).to_have_text("暂无备份")
    upgrade["locked"] = False
    refresh()
    expect(go).to_be_enabled()
    for reason in ("missing_go", "auth", "settings", "accounts", "providers", "media",
                   "policy", "restore", "forced", "empty", "unknown", "legacy"):
        upgrade["reason"] = reason
        refresh()
        expect(go).to_be_disabled()
        assert loc("#kernelUpgradeReason").inner_text()
    loc("#kernelUpgradeLegacy").click()
    expect(loc("#usageDbSection")).to_be_visible()
    assert len(calls) == 1
    fixture.update(running="native", runtime=dict(ok=True, active_engine="go", managed_panel=True, panel_healthy=True))
    upgrade.update(mode="go", next="go", reason="policy")
    response.update(ok=False)
    # Install the new fixture before showing the group: visibility triggers
    # its own GET, which must not replay the previous legacy state.
    page.evaluate("nextSettingsGroup('kernel', null, {noScroll:true})")
    refresh()
    upgrade["locked"] = True
    refresh()
    expect(back).to_be_disabled()
    upgrade["locked"] = False
    refresh()
    expect(back).to_be_enabled()
    submit(back)
    expect(status).to_contain_text("无法确认")
    expect(loc("#kernelUpgradeNext")).to_have_text("Go")
    response.update(ok=True)
    submit(back)
    expect(status).to_contain_text("手动重启")
    upgrade.update(next="go", reason="ready")
    refresh()
    response.update(switching=True, restart_required=False)
    submit(back)
    expect(status).to_contain_text("正在自动回退")
    expect(back).to_be_disabled()
    expect(loc("#kernelRestartPanel")).to_be_disabled()
    prompt = dialogs[-1]
    assert "自动重启" in prompt and "当前账本" in prompt
    assert calls[1:] == [("POST", {"engine": "python"})] * 3
    page.wait_for_event("domcontentloaded", timeout=11000)
    expect(loc("#panelPwdInput")).to_be_visible()
    assert not errors, errors
    page.close()


if __name__ == "__main__":
    with sync_playwright() as p, sandbox("python") as (gw, _), gw:
        browser = p.chromium.launch(channel="chrome", headless=True)
        check(browser, gw.base_url)
        browser.close()
        print("PASS upgrade UI, legacy navigation, manual selection and automatic rollback")
