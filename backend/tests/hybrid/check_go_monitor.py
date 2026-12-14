"""Managed Go monitor on a real isolated panel with synthetic control replies."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import time

from playwright.sync_api import expect, sync_playwright

from check_panel import check_scroll, login
from test_compatibility import gateway_binary_path, sandbox


def check(browser, url):
    page = browser.new_page(viewport={"width": 1360, "height": 950}, service_workers="block")
    errors, actions, dialogs = [], [], []
    page.on("pageerror", lambda e: errors.append(str(e)))
    endpoint = url + "/settings/gateway"
    runtime = dict(ok=True, independent=True, managed_panel=True, panel_healthy=True,
                   panel_pid=234, panel_restarts=3, goroutines=17, deep_settled=43,
                   connections_new=3, connections_reused=9, settlement_failures=1,
                   queued=2, hits=dict(native=dict(chat=4)), native_routes=["chat"])
    fixture = dict(ok=True, running="native", saved=dict(mode="python"), generation=1,
                   sqlite=True, go_available=True, fallback=False, pending=True, uptime_s=61,
                   ledger=dict(pending=4, unresolved=0), runtime=runtime,
                   live=dict(active_chats=2, queued_chats=5, chat_limit=7,
                             ready_accounts=6, account_capacity=12),
                   processes=dict(go=dict(pid=123, cpu_pct=111.2, rss_bytes=10485760,
                                          threads=10, connections=8),
                                  python=dict(pid=234, cpu_pct=9.5, rss_bytes=2097152,
                                              threads=4, connections=2)))
    retry = False

    def intercept(route):
        nonlocal retry
        req = route.request
        if not req.url.startswith(url + "/"):
            return route.abort()
        if req.url == endpoint and req.method == "GET":
            if retry:
                retry = False
                return route.fulfill(status=503, body="restarting")
            return route.fulfill(json=fixture)
        if req.url.startswith(endpoint):
            action = req.url[len(endpoint):]
            actions.append((req.method, action, req.post_data_json))
            if action == "/restart-panel":
                retry = True
                runtime.update(panel_healthy=False, panel_pid=0)
            elif len(actions) > 1:
                return route.fulfill(status=503, json={"error":{"message":"internal diagnostic"}})
            return route.fulfill(json={"ok": True})
        return route.continue_()

    def confirm(dialog):
        dialogs.append(dialog.message)
        if len(dialogs) == 1:
            dialog.dismiss()
        else:
            dialog.accept()

    page.on("dialog", confirm)
    page.route("**/*", intercept)
    login(page, url)
    loc = page.locator
    refresh = loc("#kernelRefresh")
    restart = loc("#kernelRestartPanel")
    reload_config = loc("#kernelReload")
    status = loc("#kernelManagedStatus")
    expect(loc("#kernelManaged")).to_be_visible()
    expect(loc("#kernelModes")).to_be_hidden()
    expect(loc("#kernelModes")).to_have_js_property("disabled", True)
    for name in ("Apply", "Save", "Fallback"):
        expect(loc("#kernel" + name)).to_be_disabled()
    expect(loc("#kernelSelftest")).to_be_visible()
    expect(loc("#kernelGoPid")).to_have_text("PID 123")
    expect(loc("#kernelPanelPid")).to_have_text("PID 234")
    expect(loc("#kernelPanelRestarts")).to_have_text("3")
    expect(loc("#kernelStore")).to_have_text("SQLite")
    expect(loc("#kernelProcesses tr:first-child td")).to_have_text(
        ["Go · 123", "111.2%", "10.0 MiB", "10", "8"])
    expect(loc("#kernelProcesses tr:last-child td")).to_have_text(
        ["Python · 234", "9.5%", "2.0 MiB", "4", "2"])
    for label, value in [("对话并发", "2 / 7"), ("排队中", "5"), ("可用账号", "6"),
                         ("账号池容量", "12"), ("待结算", "4"), ("Go 独立结算", "43"),
                         ("未决账单", "0"), ("结算失败", "1"), ("Go 协程", "17"),
                         ("连接复用率", "75.0%")]:
        expect(loc("#kernelLive > div").filter(has_text=label).locator("strong")).to_have_text(value)
    for lang, main, health, action in [
            ("en", "Go main process", "Healthy", "Restart panel"),
            ("zh-Hant", "Go 主程式", "面板正常", "重啟管理面板"),
            ("zh", "Go 主程序", "面板正常", "重启管理面板")]:
        page.evaluate("lang=>WB_I18N.set(lang)", lang)
        expect(loc("#kernelRunning")).to_have_text(main)
        expect(loc("#kernelPanelHealth")).to_have_text(health)
        expect(restart).to_have_text(action)
        if lang == "en":
            assert not loc("#kernelPanel").evaluate(r"e=>/[\u3400-\u9fff]/.test(e.innerText)")
        page.set_viewport_size({"width":390, "height":950})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        check_scroll(page)
        page.set_viewport_size({"width":1360, "height":950})
    restart.click()
    assert not actions
    reload_config.click()
    expect(status).to_have_text("Go 已重新加载配置。")
    restart.click()
    expect(restart).to_be_disabled()
    expect(reload_config).to_be_disabled()
    expect(loc("#kernelPanelHealth")).to_have_text("面板异常", timeout=7000)
    expect(status).to_have_text("正在等待管理面板恢复…")
    runtime.update(panel_pid=456, panel_restarts=4, panel_healthy=True)
    expect(status).to_have_text("管理面板已重启。")
    expect(loc("#kernelPanelRestarts")).to_have_text("4")
    expect(loc("#kernelPanelPid")).to_have_text("PID 456")
    expect(loc("#kernelProcesses tr:last-child td")).to_have_text(
        ["Python · 456", "—", "—", "—", "—"])
    reload_config.click()
    expect(status).to_contain_text("重新加载失败")
    assert actions == [("POST", "/" + action, {}) for action in ("reload", "restart-panel", "reload")]

    # Keep management metrics visible even if this build omits hit breakdowns.
    runtime.pop("hits")
    fixture["ledger"]["unresolved"] = 2
    fixture["live"].update(active_chats=None, queued_chats=None, account_capacity=None)
    runtime.update(deep_chat_active=98, deep_queued=99)
    refresh.click()
    expect(loc("#kernelRoutes")).to_be_hidden()
    expect(loc("#kernelNotice")).to_contain_text("未决账单")
    expect(loc("#kernelLive")).to_contain_text("75.0%")
    expect(loc("#kernelLive > div").filter(has_text="对话并发").locator("strong")).to_have_text("— / 7")
    expect(loc("#kernelLive > div").filter(has_text="排队中").locator("strong")).to_have_text("—")

    fixture.update(runtime={"ok": True}, running="python", pending=False, ledger={})
    refresh.click()
    expect(loc("#kernelManaged")).to_be_hidden()
    expect(loc("#kernelModes")).to_be_visible()
    expect(loc("#kernelApply")).to_be_enabled()
    expect(loc("#kernelSaved")).to_have_text("Python 经典")
    assert not errors, errors
    page.close()


def check_go(browser):
    """Use only the sandbox's private accounts, ledger, network guard and ephemeral listener."""
    with sandbox("go") as (gw, upstream):
        root = Path(gw.acc_dir).parent
        args = [gateway_binary_path(), "--autonomous", "--panel", "--python", sys.executable,
                "--app-dir", gw.repo_dir, "--accounts-dir", gw.acc_dir,
                "--usage-dir", gw.usage_dir, "--listen", "127.0.0.1:0"]
        ready = root / "ready.log"
        with ready.open("wb") as output, subprocess.Popen(
                args, cwd=root, env=gw.env, stdin=subprocess.DEVNULL,
                stdout=output, stderr=subprocess.DEVNULL) as proc:
            page = browser.new_page(service_workers="block")
            try:
                deadline = time.monotonic() + 20
                while b"\n" not in ready.read_bytes():
                    assert proc.poll() is None and time.monotonic() < deadline, "Go did not start"
                    time.sleep(.1)
                info = json.loads(ready.read_bytes().splitlines()[0])
                assert info["autonomous"] and info["ready"]
                host, port = info["listen_addr"].rsplit(":", 1)
                assert host == "127.0.0.1" and int(port) > 0
                url = "http://" + info["listen_addr"]
                page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(url + "/") else r.abort())
                page.on("dialog", lambda d: d.accept())

                def wait_worker(healthy):
                    deadline = time.monotonic() + 25
                    while page.request.get(url + "/health", max_redirects=0).json()["panel"] is not healthy:
                        assert time.monotonic() < deadline, "unexpected worker status"
                        page.wait_for_timeout(100)

                wait_worker(True)
                login(page, url)
                go = page.locator("#kernelGoPid")
                panel = page.locator("#kernelPanelPid")
                restarts = page.locator("#kernelPanelRestarts")
                expect(go).to_have_text("PID " + str(proc.pid))
                expect(restarts).to_have_text("0")
                previous = panel.inner_text()
                assert previous.startswith("PID ") and previous != go.inner_text()
                page.click("#kernelReload")
                expect(page.locator("#kernelManagedStatus")).to_have_text("Go 已重新加载配置。")
                page.click("#kernelRestartPanel")
                wait_worker(False)
                wait_worker(True)
                # A replacement process can require a fresh panel session.
                page.wait_for_function("!PANEL_READY || document.getElementById('kernelPanelRestarts').textContent==='1'")
                if not page.evaluate("PANEL_READY"):
                    login(page, url)
                expect(restarts).to_have_text("1")
                expect(panel).not_to_have_text(previous)
                expect(go).to_have_text("PID " + str(proc.pid))
                expect(page.locator("#kernelPanelHealth")).to_have_text("面板正常")
                assert not upstream.state.snapshot()["total_calls"]
                page.evaluate("postJSON('/shutdown', {})")
                assert proc.wait(timeout=20) == 0
            finally:
                page.close()
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--go", action="store_true", help="Also exercise an isolated Go parent and worker")
    options = parser.parse_args()
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=True)
        with sandbox("python") as (gw, _), gw:
            check(browser, gw.base_url)
        print("PASS managed Go monitor, recovery, controls, translations and legacy mode")
        if options.go:
            check_go(browser)
            print("PASS managed Go parent with worker restart on loopback")
        browser.close()
