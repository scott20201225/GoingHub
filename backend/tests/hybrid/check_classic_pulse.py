"""Issue #107: classic console navigation with a real isolated panel and Chrome."""
import json
import re
import time
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from test_compatibility import sandbox
import wb_ledger


def seed(gateway):
    ledger = wb_ledger.Ledger(gateway.usage_dir, lambda *_: "cn")
    row = dict(at=int(time.time()), account="mock-cn-acct-1", realm="cn", model="pulse-fixture",
               key="k_test_1", request_id="pulse-107", status=200, outcome="completed",
               prompt_tokens=31, completion_tokens=12, total_tokens=43)
    ledger.append((json.dumps(row) + "\n").encode())


def check(browser, url, width):
    page = browser.new_page(viewport={"width": width, "height": 840}, service_workers="block")
    page.set_default_timeout(8000)
    errors, reads = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(url + "/")
               else route.abort())
    page.on("response", lambda r: reads.append(urlsplit(r.url).path) if r.status == 200 else None)
    loc = page.locator
    pulse = loc("#pulse")

    def navigate(name):
        menu = loc("#btnConsoleNav")
        if menu.is_visible() and menu.get_attribute("aria-expanded") != "true":
            menu.click()
        button = loc("#btnNav" + name)
        button.click()
        expect(button).to_have_attribute("aria-current", "page")

    def overview():
        expect(pulse).to_be_visible()
        expect(loc("#gatewayModelsSection")).to_be_hidden()
        expect(loc("#recentRequestsSection")).to_be_hidden()
        expect(loc("#liveStrip.online")).to_be_visible()
        expect(loc("#liveRpm")).to_have_text(re.compile(r"^\d+$"))
        expect(loc("#liveTpm")).to_have_text(re.compile(r"^\d+$"))
        expect(loc("#liveChats")).to_have_text(re.compile(r"^\d+ / \d+$"))
        expect(loc("#pulseMetrics [data-metric=requests] b")).to_have_text("1")
        expect(loc("#pulseMetrics [data-metric=total_tokens] b")).to_have_text("43")
        expect(loc("#pulsePlot .pulse-bar").first).to_be_visible()
        expect(loc("#pulseHealth")).to_be_visible()
        expect(loc("#pulseHealth .pulse-count b")).to_have_text(["2", "0", "0"])
        overflow = pulse.evaluate("""p => [p,...p.querySelectorAll('section,#pulseMetrics,#pulsePlot')]
          .filter(e => e.scrollWidth > e.clientWidth + 1 || e.getBoundingClientRect().left < -1 ||
                  e.getBoundingClientRect().right > innerWidth + 1)
          .map(e => [e.id || e.className,e.scrollWidth,e.clientWidth,e.getBoundingClientRect().right])""")
        assert not overflow, (width, overflow)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"), width

    try:
        page.goto(url + "/?ui=classic&tab=gateway&view=cn", wait_until="domcontentloaded")
        page.fill("#panelPwdInput", "admin")
        loc('button[onclick="submitPanelLogin()"]').click()
        page.wait_for_function("PANEL_READY && VIEW_REALM === 'cn'")
        assert page.evaluate("window.__NEXT_UI__ === false")
        expect(loc("html")).to_have_attribute("data-console-layout", "on")
        overview()
        assert {"/usage/live", "/usage/timeseries"} <= set(reads)
        loc("#pulseMetrics [data-metric=total_tokens]").click()
        bar = loc('#pulsePlot .pulse-bar[aria-label$=" 43"]')
        expect(bar).to_be_visible()
        # Scrolling can put the pointer over another hour and override focus.
        # Use the populated bucket, never the current hour or a fixed index.
        label = bar.get_attribute("aria-label")
        bar.hover()
        expect(loc("#pulseValue")).to_have_text(label)
        bar.click()
        expect(loc("#pulseValue")).to_have_text(label)
        with page.expect_response(lambda r: r.url.startswith(url + "/usage/timeseries?")
                                  and "range=week" in r.url and r.status == 200):
            loc("#pulseRange [data-window=week]").click()
        expect(loc("#pulseMetrics [data-metric=total_tokens] b")).to_have_text("43")
        navigate("Models")
        expect(loc("#gatewayModelsSection")).to_be_visible()
        expect(loc("#modelsTable tbody tr").first).to_be_visible()
        expect(pulse).to_be_hidden()
        navigate("Requests")
        expect(loc("#recentRequestsSection")).to_be_visible()
        expect(loc("#recent")).to_contain_text("pulse-fixture")
        expect(pulse).to_be_hidden()
        navigate("Gateway")
        overview()
        assert not errors, errors
        print(f"PASS classic {width}px: overview -> models -> requests -> overview, 1 request / 43 tokens")
    finally:
        page.close()


if __name__ == "__main__":
    with sandbox("python") as (gw, upstream):
        assert gw.port != 8799 and upstream.port != 8799
        seed(gw)
        with gw, sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True, args=[
                "--disable-background-networking", "--no-proxy-server",
                "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"])
            try:
                for viewport in (1366, 390, 320):
                    check(browser, gw.base_url, viewport)
                assert upstream.state.snapshot()["total_calls"] == 0
            finally:
                browser.close()
