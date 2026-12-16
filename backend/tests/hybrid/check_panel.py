"""Isolated Chrome checks for engine selection, diagnostics and narrow tables."""
import argparse
from pathlib import Path

from playwright.sync_api import expect, sync_playwright
from test_compatibility import sandbox


def check_scroll(page):
    tables = page.locator("#kernelPanel .kp-table")
    expect(tables).to_have_count(2)
    for table in tables.all():
        # The first column must stay visible and the last must be fully reachable.
        assert table.evaluate("""box => {
          const first=box.querySelector('tbody td:first-child');
          const last=box.querySelector('tbody td:last-child');
          const x=first.getBoundingClientRect().left;
          box.scrollLeft=box.scrollWidth;
          const a=first.getBoundingClientRect(), b=last.getBoundingClientRect();
          const ok=box.scrollLeft>0 && Math.abs(a.left-x)<1 && a.right<=b.left+1 &&
                   b.right<=box.getBoundingClientRect().right+1 &&
                   getComputedStyle(box).overflowX==='auto';
          box.scrollLeft=0;
          return ok;
        }"""), "table clipped or row identity scrolled out of view"


def login(page, url):
    page.set_default_timeout(12000)
    page.goto(url + "/?tab=settings&group=kernel", wait_until="domcontentloaded")
    page.fill("#panelPwdInput", "admin")
    with page.expect_response("**/settings/gateway/onboarding") as resp:
        page.locator("button:has-text('进入面板')").click()
    page.wait_for_function("PANEL_READY")
    data = resp.value.json()
    wiz = page.locator("#gatewayWizard")
    if data.get("onboarding", {}).get("required"):
        wiz.wait_for(state="visible")
        wiz.locator("button:visible").filter(has_text="继续使用").click()
        dismiss = wiz.locator('button[data-wiz="dismiss"]')
        dismiss.wait_for(state="visible")
        dismiss.click()
        wiz.wait_for(state="hidden")
    else:
        expect(wiz).to_be_hidden()
    page.locator("#kernelPanel").wait_for(state="visible")


def check_subset(browser, binary):
    with sandbox("go", native=["messages"], overrides=binary) as (gw, _), gw:
        page = browser.new_page(viewport={"width": 390, "height": 950}, service_workers="block")
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)[:120]))
        page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(gw.base_url + "/") else r.abort())
        login(page, gw.base_url)
        expect(page.locator("#kernelRunningRoutes")).to_have_text("Messages")
        expect(page.locator("#kernelSavedRoutes")).to_have_text("Messages")
        expect(page.locator("#kernelHits td:nth-child(2)")).to_have_text(
            ["原生未开启", "原生未开启", "原生已开启", "—"])
        expect(page.locator("#kernelApply")).to_be_disabled()
        check_scroll(page)
        assert not errors, errors
        page.close()
        print("PASS Messages-only Go instance", flush=True)


def check(browser, url, mobile, out, fixtures_only=False):
    width = 390 if mobile else 1410
    page = browser.new_page(viewport={"width": width, "height": 1000}, has_touch=mobile,
                            service_workers="block")
    errors, reads = [], []
    page.on("pageerror", lambda e: errors.append(str(e)[:120]))
    page.on("dialog", lambda d: d.accept())
    endpoint = url + "/settings/gateway"
    fixture = None

    def intercept(route):
        req = route.request
        if not req.url.startswith(url + "/"):
            return route.abort()
        if req.url == endpoint and req.method == "GET":
            reads.append(1)
            if fixture is not None:
                return route.fulfill(json=fixture)
        return route.continue_()

    page.route("**/*", intercept)
    login(page, url)
    assert page.locator("input[name=kernelMode]").evaluate_all("rs=>rs.map(r=>r.value)") == ["python", "native"]

    def running(name):
        expect(page.locator("#kernelRunning")).to_contain_text(name, timeout=30000)

    running("Python")
    expect(page.locator("#kernelForwarding")).to_be_hidden()
    page.locator("input[name=kernelMode][value=native]").check()
    page.click("#kernelSave")
    expect(page.locator("#kernelSaved")).to_contain_text("Go")
    running("Python")
    if not fixtures_only:
        page.click("#kernelApply")
        running("Go")
        expect(page.locator("#kernelRunningRoutes")).to_have_text("Chat · Responses · Messages")
        expect(page.locator("#kernelProcesses tr")).to_have_count(2)
        expect(page.locator("#kernelHits tr")).to_have_count(4)
    before = len(reads)
    page.wait_for_timeout(5500)
    assert 1 <= len(reads) - before <= 2, reads

    # Only the status GET is intercepted for the subset and older-runtime cases.
    # Use the current generation from the isolated instance. Never fake a save.
    fixture = page.evaluate("()=>getJSON('/settings/gateway')")
    if not fixtures_only:
        assert fixture["running"] == "native" and fixture["runtime"]["active_engine"] == "go"
    fixture.update(running="native", routes=["chat"], pending=True)
    fixture["saved"].update(mode="native", routes=["chat", "messages"])
    fixture["processes"]["go"] = dict(pid=4567, rss_bytes=12345678, cpu_pct=105.2,
                                      threads=8, connections=3)
    rt = fixture["runtime"]
    rt.update(ok=True, native_routes=["chat"], active_engine="go", inflight=3,
              ipc_calls=83, ipc_latency_ms=3, ipc_latency_max_ms=12, ipc_errors=1,
              goroutines=32, native_attempts=18, connections_new=2, connections_reused=8,
              hits=dict(native={"chat": 9}, delegate={"chat": 1, "responses": 3},
                        rejected={"chat": 5}))
    for key in ("outbound_active", "outbound_calls", "outbound_errors"):
        rt.pop(key, None)
    page.click("#kernelRefresh")
    expect(page.locator("#kernelRunningRoutes")).to_have_text("Chat")
    expect(page.locator("#kernelSavedRoutes")).to_have_text("Chat · Messages")
    counters = page.locator("#kernelOutbound strong")
    expect(counters).to_have_text(["—", "—", "—"])
    rt.update(prepare_ms=4, finish_ms=2, outbound_active=0, outbound_calls=73, outbound_errors=2)
    page.click("#kernelRefresh")
    expect(counters).to_have_text(["0", "73", "2"])
    expect(page.locator("#kernelMetrics strong")).to_have_text(
        ["2", "32", "18", "80.0%", "83", "3 ms", "12 ms", "1", "4 ms", "2 ms"])
    for lang, label, heading, enabled, disabled in [
            ("en", "Go native", "Go upstream forwarding", "Enabled", "Disabled"),
            ("zh-Hant", "Go 原生", "Go 上游轉送", "原生已開啟", "原生未開啟"),
            ("zh", "Go 原生", "Go 上游转发", "原生已开启", "原生未开启")]:
        page.evaluate("s=>window.WB_I18N.set(s)", lang)
        expect(page.locator("#kernelRunning")).to_have_text(label)
        expect(page.locator("#kernelForwarding h3")).to_have_text(heading)
        expect(page.locator("#kernelHits tr:first-child td")).to_have_text(
            ["Chat", enabled, "9", "1", "5", "90.0%"])
        expect(page.locator("#kernelHits tr:nth-child(2) td:nth-child(2)")).to_have_text(disabled)
        assert page.evaluate("document.body.scrollWidth <= innerWidth && document.documentElement.scrollWidth <= innerWidth")
        if lang == "en":
            assert not page.locator("#kernelPanel").evaluate(r"el=>/[\u3400-\u9fff]/.test(el.innerText)")
        if mobile:
            check_scroll(page)
        if out:
            page.evaluate("window.scrollTo(0,0)")
            height = page.evaluate("document.documentElement.scrollHeight")
            page.set_viewport_size({"width": width, "height": height})
            page.wait_for_timeout(300)
            page.screenshot(path=str(out / f"kernel-{width}-{lang}.png"))
            page.set_viewport_size({"width": width, "height": 1000})
    fixture = None
    page.click("#kernelRefresh")
    expect(page.locator("#kernelSavedRoutes")).not_to_have_text("Chat · Messages")
    page.locator("input[name=kernelMode][value=python]").check()
    page.click("#kernelSave" if fixtures_only else "#kernelApply")
    running("Python")
    expect(page.locator("#kernelSaved")).to_contain_text("Python")
    expect(page.locator("#kernelForwarding")).to_be_hidden()
    assert not errors, errors
    page.close()
    print(f"PASS {width}px ({'status fixtures' if fixtures_only else 'live switch + status fixtures'})", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path)
    parser.add_argument("--gateway-bin", type=Path)
    parser.add_argument("--fixtures-only", action="store_true", help="Skip switching the live engine")
    args = parser.parse_args()
    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
    binary = {"WB_GATEWAY_BIN": str(args.gateway_bin.resolve(strict=True))} if args.gateway_bin else {}
    with sync_playwright() as p:
        chrome = p.chromium.launch(channel="chrome", headless=True)
        with sandbox("python", overrides=binary) as (gw, upstream):
            for k in ("WB_GATEWAY_ENGINE", "WB_GATEWAY_NATIVE_ROUTES"):
                gw.env.pop(k, None)
            with gw:
                for small in (False, True):
                    check(chrome, gw.base_url, small, args.out, args.fixtures_only)
        if not args.fixtures_only:
            check_subset(chrome, binary)
        chrome.close()
