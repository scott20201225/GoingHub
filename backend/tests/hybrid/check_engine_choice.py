"""Check engine selection with a local launcher and temporary data."""
import json

from playwright.sync_api import expect, sync_playwright

from test_upgrade_launcher import Upgrade, auto
from test_gateway_switch import GatewaySwitch, instance
import wb_wizard


def check_supervised(browser):
    """Go owns the port even when its Python supervisor has saved Python for later."""
    switch = GatewaySwitch()
    with instance() as (gw, _, panel):
        native = switch.change(gw, panel, switch.status(gw, panel), "native")
        switch.change(gw, panel, native, "python", apply=False)
        page = browser.new_page(service_workers="block")
        page.set_default_timeout(15000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        unavailable = True
        stalled = []

        def intercept(route):
            url = route.request.url
            if not url.startswith(gw.base_url + "/"):
                return route.abort()
            if url == gw.base_url + "/settings/gateway" and unavailable:
                if unavailable == "timeout":
                    stalled.append(route)
                    return
                return route.fulfill(json=dict(state="running", running="python",
                                               runtime=dict(ok=False, active_engine="unavailable")))
            if url == gw.base_url + "/settings":
                # Reproduce the stale Beta 3 hint even with a fixed backend.
                response = route.fetch()
                return route.fulfill(response=response, json=dict(response.json(), gateway_runtime_engine="python"))
            return route.continue_()

        page.route("**/*", intercept)
        page.goto(gw.base_url + "/?tab=settings&group=kernel", wait_until="domcontentloaded")
        page.fill("#panelPwdInput", "admin")
        page.locator('button[onclick="submitPanelLogin()"]').click()
        expect(page.locator("#gcnCurrent")).to_have_text("暂时无法确认当前内核")
        expect(page.locator("#gcnGo")).to_be_hidden()
        expect(page.locator("#gcnSwitchPython")).to_be_hidden()
        unavailable = "timeout"
        page.locator("#gcnAck").click()
        expect(page.locator("#gcnCurrent")).to_have_text("正在检测当前内核…")
        expect(page.locator("#gcnAck")).to_be_visible(timeout=12000)
        expect(page.locator("#gcnCurrent")).to_have_text("暂时无法确认当前内核")
        assert stalled
        unavailable = False
        for route in stalled:
            route.abort()
        page.locator("#gcnAck").click()
        expect(page.locator("#gcnCurrent")).to_have_text("当前使用 Go 原生内核")
        expect(page.locator("#gcnDetail")).to_contain_text("下次启动已选择 Python")
        expect(page.locator("#gcnRollback")).to_contain_text("无需先切换到 Python 内核")
        expect(page.locator("#gcnEvidence")).to_contain_text("未发现历史数据丢失、重复记账或配置被自动覆盖")
        expect(page.locator("#gcnBackup")).to_contain_text("完整备份")
        expect(page.locator("#gcnGo")).to_have_text("继续使用 Go")
        page.locator("#gcnGo").click()
        page.locator("#kernelRefresh").click()
        expect(page.locator("#kernelRunning")).to_contain_text("Go")
        expect(page.locator("#kernelSaved")).to_contain_text("Python")
        assert not errors, errors
        page.close()


def check(browser, locked):
    test = Upgrade()
    test.setUp()
    try:
        with auto.MockUpstreamServer(host=test.host, seed=260) as upstream:
            _, _, env = auto.build_synthetic_env(str(test.base), upstream.base_url, api_key=auto.KEY, gateway_engine="go")
            test.env["WB_DOCKER_UPGRADE"] = "1"
            if locked:
                test.env["WB_GATEWAY_ENGINE"] = "go"
            else:
                state = wb_wizard._offer(test.a, test.u, json.loads(test.cfg.read_text(encoding="utf8")))
                state.update(state="done", phase="done", percent=100, storage="sqlite")
                wb_wizard._write(test.a, state)
            base = f"http://{test.host}:{test.port}"
            page = browser.new_page(viewport={"width": 375, "height": 760}, service_workers="block")
            page.set_default_timeout(15000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base + "/") else route.abort())
            page.add_init_script("localStorage.setItem('wb-go-maintenance-notice','always')")
            page.add_init_script("localStorage.setItem('wb-engine-choice:maintenance-v3','2.7.4:python')")
            choice = page.locator("#goCoreNoticeDialog")
            go = page.locator("#gcnGo")
            python = page.locator("#gcnSwitchPython")

            def login(engine):
                test.login(engine)
                page.goto(base, wait_until="domcontentloaded")
                page.wait_for_function("PANEL_READY || document.querySelector('#panelPwdInput').offsetWidth")
                if page.locator("#panelPwdInput").is_visible():
                    page.fill("#panelPwdInput", "admin")
                    page.locator('button[onclick="submitPanelLogin()"]').click()
                page.wait_for_function("PANEL_READY")

            with test.server(env):
                login("go")
                if not locked:
                    report = page.locator("#gatewayWizard")
                    expect(report).to_be_visible()
                    expect(choice).to_be_hidden()
                    report.locator('[data-wiz="dismiss"]').click()
                expect(choice).to_be_visible()
                expect(page.locator("#gcnCurrent")).to_have_text("当前使用 Go 原生内核")
                expect(go).to_have_text("继续使用 Go")
                for lang, backup in [("en", "back up all accounts"), ("zh-Hant", "完整備份"), ("zh", "完整备份")]:
                    page.evaluate("lang => WB_I18N.set(lang)", lang)
                    expect(page.locator("#gcnRollback")).to_contain_text("v2.6.1")
                    expect(page.locator("#gcnBackup")).to_contain_text(backup)
                    assert choice.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
                    expect(go).to_be_in_viewport()
                    expect(python).to_be_in_viewport()
                page.keyboard.press("Escape")
                expect(choice).to_be_visible()
                if locked:
                    expect(python).to_be_disabled()
                    go.click()
                    expect(choice).to_be_hidden()
                else:
                    page.once("dialog", lambda dialog: dialog.dismiss())
                    python.click()
                    expect(choice).to_be_visible()
                    page.once("dialog", lambda dialog: dialog.accept())
                    with page.expect_event("domcontentloaded", timeout=20000):
                        with page.expect_response("**/settings/gateway/next-engine") as switched:
                            python.click()
                        assert switched.value.json().get("switching"), switched.value.status
                    expect(page.locator("#panelPwdInput")).to_be_visible()
                    login("python")
                    expect(choice).to_be_hidden()
                    page.evaluate("localStorage.removeItem('wb-engine-choice:maintenance-v4')")
                    page.reload(wait_until="domcontentloaded")
                    expect(choice).to_be_visible()
                    expect(python).to_have_text("继续使用 Python")
                    expect(page.locator("#gcnCurrent")).to_have_text("当前使用 Python 经典内核")
                    expect(page.locator("#gcnRollback")).to_contain_text("直接回退到 v2.6.1")
                    page.once("dialog", lambda dialog: dialog.accept())
                    go.click()
                    expect(page.locator("#gcnAck")).to_be_visible()
                    page.click("#gcnAck")
            with test.server(env):
                login("go")
                page.evaluate("loadSettings(false)")
                expect(choice).to_be_hidden()
                assert not errors, errors
            page.close()
    finally:
        test.doCleanups()


if __name__ == "__main__":
    with sync_playwright() as playwright:
        chrome = playwright.chromium.launch(channel="chrome", headless=True)
        check_supervised(chrome)
        print("PASS supervised Go, failed status retry and pending Python", flush=True)
        for forced in (False, True):
            check(chrome, forced)
            print("PASS engine choice", "locked" if forced else "round trip", flush=True)
        chrome.close()
