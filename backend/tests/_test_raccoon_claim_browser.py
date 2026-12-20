# -*- coding: utf-8 -*-
"""Local Chromium integration for the daily-claim worker (fake site only).

Run with: python tests/_test_raccoon_claim_browser.py
The server, page, token, captcha and account are synthetic. No real upstream.
"""
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BROWSER_EXECUTABLE = os.environ.get("WB_TEST_BROWSER_EXECUTABLE", "")
sys.path.insert(0, os.path.join(ROOT, "backend"))

import wb_raccoon_claim_worker as W  # noqa: E402
from wb_raccoon_claim_browser import BrowserSession  # noqa: E402

try:  # CI runners ship neither Playwright nor a Chromium binary.
    import playwright  # noqa: F401
    HAS_PLAYWRIGHT = True
except Exception:
    HAS_PLAYWRIGHT = False

PAGE = """<!doctype html><html lang="zh"><head><meta charset="utf-8">
<title>Mock Raccoon Daily Claim</title></head><body>
<main><h1>每日积分</h1><button id="claim" type="button">领取积分</button>
<div id="state">claimable</div><div id="aliyunCaptcha-window-popup" hidden>请完成验证</div></main>
<script>
let claimed = false;
const log = [];
async function api(path, options = {}) {
  const response = await fetch(path, {...options, credentials: 'include'});
  const body = await response.json();
  log.push({path, body});
  return body;
}
document.getElementById('claim').onclick = async () => {
  const prepared = await api('/api/web/points/v2/daily-claim/prepare', {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'
  });
  if (prepared.code !== 0) return;
  const mode = new URLSearchParams(location.search).get('mode');
  if (mode === 'captcha') {
    document.getElementById('aliyunCaptcha-window-popup').hidden = false;
    document.getElementById('state').textContent = 'action_required';
    return;
  }
  const result = await api('/api/web/points/v2/daily-claim', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({claim_token: prepared.data.claim_token, captcha_param: null})
  });
  if (result.code === 0) {
    claimed = true;
    document.getElementById('state').textContent = 'claimed';
    document.getElementById('claim').textContent = '每日积分已领取';
  }
};
window.__mockClaimLog = log;
</script></body></html>"""


class State:
    mode = "auto"
    requests = []


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, value, status=200):
        raw = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        State.requests.append(("GET", self.path))
        if self.path.startswith("/work/home"):
            raw = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if self.path == "/api/web/office/v3/setting_info":
            status = "claimed" if State.mode == "auto" and any(
                path == "/api/web/points/v2/daily-claim" for _, path in State.requests) else "claimable"
            self._json({"code": 0, "data": {
                "daily_point_claim": {"enabled": True, "status": status, "points": 300},
                "available_points": 6300 if status == "claimed" else 6000,
            }})
            return
        self._json({"code": 404, "message": "not found"}, 404)

    def do_POST(self):
        size = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(size).decode()
        State.requests.append(("POST", self.path))
        if self.path == "/api/web/points/v2/daily-claim/prepare":
            self._json({"code": 0, "data": {"claim_token": "synthetic-token", "points": 300}})
            return
        if self.path == "/api/web/points/v2/daily-claim":
            self._json({"code": 0, "data": {
                "status": "claimed", "granted_points": 300, "available_points": 6300,
            }})
            return
        self._json({"code": 404, "message": "not found"}, 404)


class LocalProbe:
    def __init__(self, origin):
        self.origin = origin

    def daily_claim_state(self):
        import urllib.request
        with urllib.request.urlopen(self.origin + "/api/web/office/v3/setting_info") as response:
            data = json.load(response)["data"]
        claim = data["daily_point_claim"]
        return {"enabled": claim["enabled"], "status": claim["status"], "data": claim}

    def daily_grant_confirmed(self):
        return False


@unittest.skipUnless(HAS_PLAYWRIGHT and BROWSER_EXECUTABLE,
                     "Playwright/Chromium 未就绪（设置 WB_TEST_BROWSER_EXECUTABLE 后运行）")
class BrowserIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.origin = "http://127.0.0.1:%d" % cls.server.server_port

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(2)

    def setUp(self):
        State.mode = "auto"
        State.requests = []

    def test_official_page_auto_claim_and_readback(self):
        session = BrowserSession.launch(self.origin, profile_dir="", headless=True,
                                      executable_path=BROWSER_EXECUTABLE)
        try:
            session.keep_open = True
            worker = W.DailyClaimWorker(LocalProbe(self.origin), browser=session)
            result = worker.run()
            self.assertEqual(result["status"], "claimed", result)
            self.assertEqual(session.page.locator("#state").inner_text(), "claimed")
            paths = [path for _, path in State.requests]
            self.assertIn("/api/web/points/v2/daily-claim/prepare", paths)
            self.assertIn("/api/web/points/v2/daily-claim", paths)
            self.assertFalse(any("login/points/grant" in path for path in paths))
        finally:
            session.close()

    def test_captcha_pauses_without_solving(self):
        State.mode = "captcha"
        session = BrowserSession.launch(self.origin, profile_dir="", headless=True,
                                      executable_path=BROWSER_EXECUTABLE,
                                      home_path="/work/home?mode=captcha")
        worker = W.DailyClaimWorker(LocalProbe(self.origin), browser=session)
        try:
            result = worker.run()
            session.keep_open = True
            self.assertEqual(result["status"], "action_required", result)
            self.assertTrue(session.keep_open)
            self.assertTrue(session.page.locator("#aliyunCaptcha-window-popup").is_visible())
            paths = [path for _, path in State.requests]
            self.assertNotIn("/api/web/points/v2/daily-claim", paths)
            with open(os.path.join(ROOT, "backend", "wb_raccoon_claim_browser.py"), encoding="utf8") as source:
                self.assertNotIn("_drag_slider", source.read())
        finally:
            session.keep_open = False
            session.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
