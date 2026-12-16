"""Check unified engine selection with a local launcher and temporary data."""
import json

from playwright.sync_api import expect, sync_playwright

from test_upgrade_launcher import Upgrade, auto
import wb_wizard


def check_locked_and_settings_switch(browser, locked):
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
                state.update(state="done", phase="done", percent=100, storage="sqlite", target="go")
                wb_wizard._write(test.a, state)
            base = f"http://{test.host}:{test.port}"
            page = browser.new_page(viewport={"width": 375, "height": 760}, service_workers="block")
            page.set_default_timeout(15000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base + "/") else route.abort())
            wiz = page.locator("#gatewayWizard")
            go_btn = page.locator("#gwChooseGo")
            py_btn = page.locator("#gwChoosePython")

            def login(engine):
                test.login(engine)
                page.goto(base + "/?tab=settings&group=kernel", wait_until="domcontentloaded")
                page.wait_for_function("PANEL_READY || document.querySelector('#panelPwdInput').offsetWidth")
                if page.locator("#panelPwdInput").is_visible():
                    page.fill("#panelPwdInput", "admin")
                    page.locator('button[onclick="submitPanelLogin()"]').click()
                page.wait_for_function("PANEL_READY")

            with test.server(env):
                login("go")
                expect(wiz).to_be_visible()
                if not locked:
                    expect(page.locator("#gwChecklist")).to_contain_text("内核选择完成")
                    wiz.locator('button[data-wiz="dismiss"]').click()
                    expect(wiz).to_be_hidden()
                    # Reopen via Settings button to test rollback & language responsiveness
                    page.locator("#gwReview").click()
                    expect(wiz).to_be_visible()
                expect(page.locator("#gwCurrentEngine")).to_contain_text("Go")
                for lang, hint in [("en", "back up all accounts"), ("zh-Hant", "完整備份"), ("zh", "完整备份")]:
                    page.evaluate("lang => WB_I18N.set(lang)", lang)
                    expect(page.locator("#gwRollback")).to_contain_text("v2.6.1")
                    expect(page.locator("#gwBackupHint")).to_contain_text(hint)
                    assert wiz.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
                    go_btn.scroll_into_view_if_needed()
                    expect(go_btn).to_be_in_viewport()
                    py_btn.scroll_into_view_if_needed()
                    expect(py_btn).to_be_in_viewport()
                if locked:
                    page.keyboard.press("Escape")
                    expect(wiz).to_be_visible()
                    expect(py_btn).to_be_disabled()
                    go_btn.click()
                    wiz.locator('button[data-wiz="dismiss"]').click()
                    expect(wiz).to_be_hidden()
                else:
                    expect(py_btn).to_be_enabled()
                    with page.expect_event("domcontentloaded", timeout=20000):
                        with page.expect_response("**/settings/gateway/onboarding") as switched:
                            py_btn.click()
                        assert switched.value.json().get("switching"), switched.value.status
                    expect(page.locator("#panelPwdInput")).to_be_visible()
                    login("python")
                    expect(wiz).to_be_hidden()
                    # Confirm fresh browser context has zero repeat popups too.
                    ctx2 = browser.new_context(viewport={"width": 375, "height": 760}, service_workers="block")
                    page2 = ctx2.new_page()
                    page2.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base + "/") else route.abort())
                    page2.goto(base, wait_until="domcontentloaded")
                    page2.fill("#panelPwdInput", "admin")
                    page2.locator('button[onclick="submitPanelLogin()"]').click()
                    page2.wait_for_function("PANEL_READY")
                    page2.wait_for_timeout(800)
                    expect(page2.locator("#gatewayWizard")).to_be_hidden()
                    ctx2.close()
                assert not errors, errors
            page.close()
    finally:
        test.doCleanups()


if __name__ == "__main__":
    with sync_playwright() as playwright:
        chrome = playwright.chromium.launch(channel="chrome", headless=True)
        for forced in (False, True):
            check_locked_and_settings_switch(chrome, forced)
            print("PASS unified engine choice", "locked" if forced else "round trip", flush=True)
        chrome.close()
