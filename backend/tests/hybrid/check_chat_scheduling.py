"""Chrome functional checks for 并发与调度. Uses temporary accounts and loopback only."""
import argparse
import json
from pathlib import Path

from playwright.sync_api import expect, sync_playwright
from test_compatibility import sandbox


def check_layout(panel):
    # Also detect clipped content when the page itself hides horizontal overflow.
    issues = panel.evaluate("""root => {
      const box = root.getBoundingClientRect(), bad = [];
      if (document.documentElement.scrollWidth > innerWidth + 1) bad.push("viewport");
      for (const el of [root, ...root.querySelectorAll('*')]) {
        const r = el.getBoundingClientRect();
        if (!r.width || !r.height) continue;
        if (r.left < Math.max(0, box.left) - 1 ||
            r.right > Math.min(innerWidth, box.right) + 1 ||
            (el.clientWidth && el.scrollWidth > el.clientWidth + 1))
          bad.push([el.id || el.className || el.tagName, r.left, r.right,
                    el.clientWidth, el.scrollWidth]);
      }
      for (const row of root.querySelectorAll('.schedule-metrics,.schedule-inputs,.schedule-modes')) {
        const cells = Array.from(row.children, e => e.getBoundingClientRect());
        for (const [i, a] of cells.entries()) {
          for (const b of cells.slice(i + 1)) {
            if (Math.min(a.right, b.right) - Math.max(a.left, b.left) > 1 &&
                Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top) > 1)
              bad.push(row.className + " overlap");
          }
        }
      }
      return bad;
    }""")
    assert not issues, f"scheduling overflow: {issues}"


def check(page, gw, mobile, screenshot):
    url = gw.base_url
    settings = Path(gw.acc_dir) / "settings.json"
    errors, writes = [], []
    save_url = url + "/settings/save"
    fail_next = False

    def intercept(route):
        nonlocal fail_next
        req = route.request
        if not req.url.startswith(url + "/"):
            return route.abort()
        if req.url.startswith(url + "/v1/") and req.method != "GET":
            errors.append("unexpected inference attempt")
            return route.abort()
        # The unrelated task widget may poll before the panel has logged in.
        if req.url.split("?")[0] == url + "/v1/media/tasks":
            return route.fulfill(json={"tasks": [], "stats": {}})
        if req.url == save_url:
            writes.append(req.post_data_json)
            if fail_next:
                fail_next = False
                return route.fulfill(json={"ok": False})
        route.continue_()

    def console(msg):
        if msg.type == "error":
            errors.append((msg.location["url"].split("?")[0], msg.text))

    page.route("**/*", intercept)
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", console)
    page.set_default_timeout(10000)
    page.goto(url + "/?tab=settings&group=stability", wait_until="domcontentloaded")
    page.fill("#panelPwdInput", "admin")
    page.locator("button:has-text('进入面板')").click()
    page.wait_for_function("PANEL_READY")
    panel = page.locator("#chatScheduling")
    limit = panel.locator("#setChatLimit")
    wait = panel.locator("#setChatWaitSeconds")
    account = panel.locator("#setAccountConcurrent")
    submit = panel.locator("#saveChatSchedule")

    def mode(value):
        return panel.locator(f'input[name=chatMode][value="{value}"]')

    def verify(value, cap, seconds, per_account):
        expect(mode(value)).to_be_checked()
        expect(submit).to_be_disabled()
        expect(account).to_be_enabled()
        expect(account).to_have_value(str(per_account))
        expect(limit).to_have_value(str(cap))
        expect(wait).to_have_value(str(seconds))
        expect(limit).to_be_enabled(enabled=value == "fixed")
        expect(wait).to_be_enabled(enabled=value != "inherit")
        check_layout(panel)

    def save(value, cap, seconds, per_account):
        before = len(writes)
        with page.expect_response(save_url) as saved:
            submit.click()
        response = saved.value
        assert response.ok, (response.status, response.text()[:240])
        result = response.json()
        expected = dict(mode=value, limit=cap, wait_seconds=seconds, account_limit=per_account)
        assert result["ok"] and result["chat_concurrency"] == expected, result
        assert len(writes) == before + 1 and set(writes[-1]) == {"chat_concurrency"}, writes
        sent = writes[-1]["chat_concurrency"]
        disk = json.loads(settings.read_text(encoding="utf-8-sig"))
        assert sent["mode"] == disk["chat_concurrency"]["mode"] == value
        assert sent["account_limit"] == disk["account_max_concurrent"] == per_account
        for field in ("limit", "wait_seconds"):
            if value == "fixed" or (value == "auto" and field == "wait_seconds"):
                assert sent[field] == disk["chat_concurrency"][field] == expected[field]
        verify(value, cap, seconds, per_account)
        with page.expect_response(url + "/settings") as read:
            page.reload(wait_until="domcontentloaded")
        assert read.value.json()["chat_concurrency"] == expected
        page.wait_for_function("PANEL_READY")
        verify(value, cap, seconds, per_account)

    expect(panel).to_be_visible()
    expect(panel.locator("h2")).to_contain_text("并发与调度")
    assert page.evaluate("innerWidth") == page.viewport_size["width"]
    panel.scroll_into_view_if_needed()
    verify("inherit", 48, 12, 0)
    mode("fixed").check()
    expect(limit).to_be_editable()
    expect(wait).to_be_editable()
    limit.fill("17")
    wait.fill("1.5")
    account.fill("3")
    # Invalid edits must stay local. A native validity failure focuses the input.
    for field, invalid, valid in [(limit, "4097", "17"), (limit, "1.5", "17"),
                                  (wait, "-1", "1.5"), (account, "11", "3")]:
        field.fill(invalid)
        submit.click()
        expect(field).to_be_focused()
        assert not field.evaluate("e => e.validity.valid")
        field.fill(valid)
    assert not writes, writes
    mode("auto").check()
    mode("fixed").check()
    expect(limit).to_have_value("17")
    expect(wait).to_have_value("1.5")
    check_layout(panel)

    # Fail one save locally and retry through the real sandbox API.
    before = settings.read_bytes()
    fail_next = True
    with page.expect_response(save_url):
        submit.click()
    expect(page.locator("#toastBox")).to_contain_text("保存失败")
    expect(submit).to_be_enabled()
    expect(limit).to_have_value("17")
    assert len(writes) == 1 and settings.read_bytes() == before
    save("fixed", 17, 1.5, 3)
    expect(panel.locator("#chatActive")).to_have_text("0 / 17")
    expect(panel.locator("#chatReady")).to_have_text("2")
    expect(panel.locator("#chatCapacity")).to_have_text("6")
    expect(panel.locator("#chatQueued")).to_have_text("0")
    rows = panel.locator(".schedule-inputs label").evaluate_all(
        "nodes => new Set(nodes.map(n => Math.round(n.getBoundingClientRect().top))).size")
    assert rows == (3 if mobile else 1), f"unexpected input rows: {rows}"
    check_layout(panel)
    if screenshot and not mobile:
        panel.screenshot(path=str(screenshot), animations="disabled")
    mode("auto").check()
    expect(limit).to_be_disabled()
    wait.fill("0")
    account.fill("1")
    save("auto", 32, 0, 1)
    mode("inherit").check()
    account.fill("0")
    save("inherit", 48, 12, 0)
    expect(panel.locator("#chatActive")).to_have_text("0 / 48")
    expect(panel.locator("#chatCapacity")).to_have_text("不限")
    assert not errors, errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshot", type=Path, help="Optional desktop component PNG")
    args = parser.parse_args()
    env = {"WB_MAX_CONCURRENT_CHAT": "48", "WB_CHAT_SLOT_WAIT": "12"}
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True, args=[
            "--disable-background-networking", "--no-proxy-server",
            "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"])
        for width, height, mobile in [(1440, 960, False), (390, 844, True)]:
            with sandbox("python", overrides=env) as (gw, upstream):
                # The credits widget expects the structured snapshot, while the
                # shared chat harness only needs a synthetic numeric balance.
                for path in Path(gw.acc_dir).glob("mock-cn-acct-*.json"):
                    data = json.loads(path.read_text(encoding="utf-8"))
                    data["credits"] = {"remain": 500, "packages": []}
                    path.write_text(json.dumps(data), encoding="utf-8")
                with gw:
                    page = browser.new_page(viewport=dict(width=width, height=height),
                                            is_mobile=mobile, has_touch=mobile, service_workers="block")
                    try:
                        check(page, gw, mobile, args.screenshot)
                        assert not upstream.state.snapshot()["total_calls"], "unexpected mock inference"
                    finally:
                        page.close()
            print(f"PASS chat scheduling {width}x{height}", flush=True)
        browser.close()


if __name__ == "__main__":
    main()
