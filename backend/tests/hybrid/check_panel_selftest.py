"""Kernel UI checks. --go also exercises the actual Go API with loopback mocks."""
import argparse


from playwright.sync_api import expect, sync_playwright
from check_panel import login
from test_compatibility import KEY, MODEL, sandbox


def check(page, url):
    calls, dialogs, errors = [], [], []
    pending = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))

    def confirm(dialog):
        dialogs.append(dialog.message)
        if len(dialogs) == 1:
            dialog.dismiss()
        else:
            dialog.accept()

    def intercept(route):
        request = route.request
        if not request.url.startswith(url + "/"):
            return route.abort()
        if request.url == url + "/settings/gateway/selftest":
            assert request.method == "POST"
            calls.append(request.post_data_json)
            pending.append(route)
            return
        if "/v1/" in request.url and request.method != "GET":
            errors.append("browser attempted a direct upstream call")
            return route.abort()
        route.continue_()

    page.on("dialog", confirm)
    page.route("**/*", intercept)
    login(page, url)
    run = page.locator("#kernelTestRun")
    model = page.locator("#kernelTestModel")
    keys = page.locator("#kernelTestKey")
    realm = page.locator("#kernelTestRealm")
    expect(run).to_be_disabled()
    realm.select_option("intl", force=True)
    expect(keys).to_have_value("global")
    realm.select_option("cn", force=True)
    expect(keys).to_have_value("local")
    expect(keys.locator("option")).to_have_count(1)
    model.fill("  " + MODEL + "  ")
    expect(run).to_be_enabled()
    run.click()
    assert not calls and "扣费" in dialogs[0]
    with page.expect_request(url + "/settings/gateway/selftest"):
        run.click()
    expect(run).to_be_disabled()
    expect(model).to_be_disabled()
    expect(page.locator("#kernelApply")).to_be_disabled()
    run.evaluate("button=>button.click()")
    assert calls == [dict(model=MODEL, realm="cn", key_id="local")]
    assert KEY not in "".join(dialogs)
    pending.pop().fulfill(json=dict(engine="go", ok=False, checks=[
        dict(name="Chat Completions", ok=True, skipped=False, detail="HTTP 200", ms=12),
        dict(name="SSE", ok=True, skipped=False, detail="HTTP 200", ms=14),
        dict(name="Responses", ok=False, skipped=False, detail="<b>fixture</b>", ms=23),
        dict(name="Messages", ok=False, skipped=True, detail="disabled", ms=0),
        dict(name="SQLite", ok=True, skipped=False, detail="2/2", ms=0)]))
    checks = page.locator("#kernelTestChecks")
    expect(checks.locator("li")).to_have_count(5)
    expect(checks.locator("small b")).to_have_count(0)
    expect(checks).to_contain_text("<b>fixture</b>")
    for lang, label, skipped in [("zh-Hant","執行檢測","已略過"), ("en","Run self-test","Skipped"),
                                 ("zh","运行自检","已跳过")]:
        page.evaluate("lang => WB_I18N.set(lang)", lang)
        expect(run).to_have_text(label)
        expect(checks).to_contain_text(skipped)
        expect(keys).to_have_value("local")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert len(calls) == 1
    with page.expect_request(url + "/settings/gateway/selftest"):
        run.click()
    pending.pop().fulfill(status=503, json={"error":{"message":"fixture"}})
    expect(page.locator("#kernelTestStatus")).to_contain_text("未收到完整结果")
    expect(run).to_be_enabled()
    expect(checks).to_be_hidden()
    assert not errors and len(calls) == 2, errors


def check_go(browser):
    from test_deep_engine import DEEP, rows

    with sandbox("go", **DEEP) as (gw, _), gw:
        page = browser.new_page(service_workers="block")
        page.route("**/*", lambda route: route.continue_()
                   if route.request.url.startswith(gw.base_url + "/") else route.abort())
        page.on("dialog", lambda dialog: dialog.accept())
        login(page, gw.base_url)
        page.locator("#kernelTestRealm").select_option("cn", force=True)
        page.fill("#kernelTestModel", MODEL)
        expect(page.locator("#kernelTestKey")).to_have_value("k_test_1")
        assert not rows(gw)
        with page.expect_response(gw.base_url + "/settings/gateway/selftest") as pending:
            page.click("#kernelTestRun")
        response = pending.value
        assert response.request.post_data_json == dict(model=MODEL, realm="cn", key_id="k_test_1")
        result = response.json()
        assert response.status == 200 and result["ok"] and result["engine"] == "go"
        assert [c["name"] for c in result["checks"]] == [
            "Chat Completions", "SSE", "Responses", "Messages", "SQLite"]
        assert all(c["ok"] and not c["skipped"] for c in result["checks"])
        expect(page.locator("#kernelTestChecks li")).to_have_count(5)
        expect(page.locator("#kernelTestStatus")).to_have_attribute("data-result", "pass")
        assert len(rows(gw)) == 4
        page.close()
        print("PASS Go kernel self-test UI (4 loopback requests, 4 SQLite events)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--go", action="store_true", help="Also test local Go with synthetic accounts")
    args = parser.parse_args()
    keys = [dict(id=name, key=KEY + name, realm=realm, enabled=name != "off")
            for name, realm in [("local", "cn"), ("global", "intl"), ("off", "cn"), ("other", "raccoon")]]
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=True)
        with sandbox("python", settings={"api_keys": keys}) as (gw, _), gw:
            page = browser.new_page(viewport={"width": 390, "height": 900}, service_workers="block")
            check(page, gw.base_url)
            page.close()
            print("PASS kernel self-test UI (synthetic responses)")
        if args.go:
            check_go(browser)
        browser.close()
