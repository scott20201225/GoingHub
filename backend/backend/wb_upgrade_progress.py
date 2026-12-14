"""Short-lived, read-only upgrade UI on the gateway's normal address.

The full wizard report belongs to the authenticated panel. This listener has
no session verifier, file routes, management commands or access to the ledger.
"""
from contextlib import contextmanager
import hmac
import json
import math
import os
import re
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer

_PHASES = frozenset(("check", "backup", "convert", "verify", "start", "health", "done", "failed"))
_JOB = re.compile(r"[0-9a-fA-F]{24}")


def _count(value):
    return value if type(value) is int and 0 <= value <= (1 << 53) - 1 else 0


def _public(read, supplied):
    try:
        # Snapshot once: never authorize counters from a different upgrade.
        state = dict(read())
        job = state.get("job")
        authorized = (type(job) is str and _JOB.fullmatch(job) and
                      len(supplied) == 1 and _JOB.fullmatch(supplied[0]) and
                      hmac.compare_digest(job, supplied[0]))
        phase, percent = state.get("phase"), state.get("percent")
        if type(phase) is not str or phase not in _PHASES:
            phase, percent = "check", 0
        if type(percent) not in (int, float) or (isinstance(percent, float) and not math.isfinite(percent)):
            percent = 0
        percent = min(100, max(0, percent))
    except Exception:
        # A temporary read failure is not an upgrade outcome. Never forward
        # exception details, request headers, or strings from the report.
        return None
    return dict(phase=phase, percent=percent,
                processed=_count(state.get("processed")) if authorized else 0,
                total=_count(state.get("total")) if authorized else 0)


_PAGE = """<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>WorkBuddy · 升级进度</title>
<style>
:root{color-scheme:light dark;--bg:#f4f6fb;--card:#fff;--ink:#19223b;--muted:#58657b;
 --track:#e5eaf4;--brand:#5046cc;--line:#dee4ef}
@media(prefers-color-scheme:dark){:root{--bg:#11151e;--card:#1a202e;--ink:#f2f5ff;
 --muted:#b1bfd5;--track:#303c53;--brand:#aba3ff;--line:#323e54}}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;min-height:100dvh;display:grid;place-items:center;padding:18px;
 background:var(--bg);color:var(--ink);font:15px/1.65 system-ui,sans-serif}
main{width:min(100%,480px);min-width:0;padding:clamp(20px,6vw,36px);background:var(--card);
 border:1px solid var(--line);border-radius:20px;box-shadow:0 12px 42px #1425500a}
header{font-weight:700;display:flex;gap:9px;align-items:center}
svg{width:28px;height:28px;color:var(--brand)}
h1{font-size:clamp(21px,5vw,26px);letter-spacing:-.02em;margin:24px 0 18px;line-height:1.3}
label{display:flex;align-items:center;justify-content:space-between;gap:12px;font-weight:600}
b{font-variant-numeric:tabular-nums;color:var(--brand)}
progress{display:block;border:0;width:100%;height:9px;border-radius:9px;overflow:hidden;
 appearance:none;background:var(--track);accent-color:var(--brand);margin:10px 0 20px}
progress::-webkit-progress-bar{background:var(--track)}
progress::-webkit-progress-value{background:var(--brand);border-radius:9px}
progress::-moz-progress-bar{background:var(--brand);border-radius:9px}
#counts{font-variant-numeric:tabular-nums;margin:-10px 0 16px;overflow-wrap:anywhere}
p{color:var(--muted);font-size:14px;margin:0}
a{display:inline-block;padding:10px 0 4px;font-weight:600;color:var(--brand);text-underline-offset:4px}
</style></head>
<body><main>
<header><svg viewBox="0 0 28 28" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2.4"
 stroke-linecap="round" stroke-linejoin="round"><path d="M5 12a9 9 0 0 1 15-5l3 3m0-6v6h-6M23 16a9 9 0 0 1-15 5l-3-3m0 6v-6h6"/></svg>WorkBuddy</header>
<h1 id="title">正在升级网关</h1>
<label for="bar"><span id="stage" role="status">检查配置</span><b id="pct">—</b></label>
<progress max="100" id="bar"></progress>
<p id="counts" hidden></p>
<p id="hint">请勿关闭网关进程。服务恢复后，本页将自动跳转，请重新登录查看报告。</p>
<a id="refresh" href="/">刷新页面</a>
</main>
<script>
(() => {
  const el = id => document.getElementById(id);
  let lang = new URLSearchParams(location.search).get('lang');
  try { lang ||= localStorage.getItem('wb-lang'); } catch {}
  lang = lang || navigator.language || 'en';
  const english = !/^zh/i.test(lang);
  const traditional = /^zh[-_](Hant|TW|HK|MO)/i.test(lang);
  const copy = english ? {
    processed:'Processed', title:'Upgrading the gateway', check:'Checking configuration', backup:'Creating a backup',
    convert:'Converting usage data', verify:'Verifying data', start:'Starting the gateway',
    health:'Checking gateway health', done:'Upgrade complete', failed:'Upgrade failed',
    reconnect:'Reconnecting to the gateway', refresh:'Refresh page',
    hint:'Keep the gateway process running. This page will reopen automatically. Sign in again to see the report.'
  } : traditional ? {
    processed:'已處理', title:'正在升級閘道', check:'檢查設定', backup:'建立備份', convert:'轉換用量資料',
    verify:'驗證資料', start:'啟動閘道', health:'檢查服務狀態', done:'升級完成', failed:'升級失敗',
    reconnect:'正在重新連線', refresh:'重新整理頁面',
    hint:'請勿關閉閘道程序。服務恢復後，本頁將自動跳轉，請重新登入查看報告。'
  } : {
    processed:'已处理', title:'正在升级网关', check:'检查配置', backup:'创建备份', convert:'转换用量数据',
    verify:'验证数据', start:'启动网关', health:'检查服务状态', done:'升级完成', failed:'升级失败',
    reconnect:'正在重新连接', refresh:'刷新页面',
    hint:'请勿关闭网关进程。服务恢复后，本页将自动跳转，请重新登录查看报告。'
  };
  document.documentElement.lang = english ? 'en' : traditional ? 'zh-Hant' : 'zh-CN';
  document.title = 'WorkBuddy · ' + copy.title;
  for (const id of ['title','hint','refresh']) el(id).textContent = copy[id];
  function stage(text) {
    if (el('stage').textContent !== text) el('stage').textContent = text;
  }
  stage(copy.check);
  let job = '';
  try {
    const value = sessionStorage.getItem("wbUpgradeJob");
    if (value && /^[a-f0-9]{24}$/i.test(value)) job = value;
  } catch {}
  function clearJob() {
    try {
      if (sessionStorage.getItem("wbUpgradeJob") === job) sessionStorage.removeItem("wbUpgradeJob");
    } catch {}
    job = '';
    el('counts').hidden = true;
    el('counts').textContent = '';
  }
  async function get(path) {
    const ctl = new AbortController();
    const timeout = setTimeout(() => ctl.abort(), 3000);
    try {
      const headers = path === '/upgrade/progress' && job ? {'X-WB-Upgrade-ID': job} : {};
      const r = await fetch(path, {headers, cache:'no-store', credentials:'omit', redirect:'error', signal:ctl.signal});
      if (r.status === 200) return await r.json();
    } catch {} finally { clearTimeout(timeout); }
    return null;
  }
  async function poll() {
    const data = await get('/upgrade/progress');
    const valid = data && typeof data.phase === 'string' &&
      ['check','backup','convert','verify','start','health','done','failed'].includes(data.phase) &&
      Number.isFinite(data.percent);
    if (valid) {
      const n = Math.max(0, Math.min(100, data.percent));
      el('bar').value = n;
      el('pct').textContent = Math.floor(n) + '%';
      stage(copy[data.phase]);
      const {processed, total} = data;
      const detail = job && Number.isSafeInteger(processed) && processed >= 0 &&
        Number.isSafeInteger(total) && total >= 0 && (processed > 0 || total > 0);
      el('counts').hidden = !detail;
      el('counts').textContent = detail ? copy.processed + ' ' + processed.toLocaleString() +
        (total > 0 ? ' / ' + total.toLocaleString() : '') : '';
      if (data.phase === 'failed' || data.phase === 'done') {
        el('title').textContent = copy[data.phase];
        clearJob();
      }
    } else {
      el('counts').hidden = true;
      stage(copy.reconnect);
    }
    if (!valid || ['start','health','done','failed'].includes(data.phase)) {
      const health = await get('/health');
      if (health && typeof health === 'object' && !health.upgrading && health.ok !== false) {
        clearJob();
        location.replace('/');
        return;
      }
    }
    setTimeout(poll, 1200);
  }
  poll();
})();
</script></body></html>""".encode("utf-8")


class _Handler(BaseHTTPRequestHandler):
    timeout = 3

    def log_message(self, *args):
        # The original dashboard URL may include login parameters.
        pass

    def _send(self, status, body, mime="application/json"):
        self.close_connection = True
        self.send_response_only(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                         "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_error(self, code, message=None, explain=None):
        # BaseHTTPRequestHandler otherwise echoes untrusted method names.
        self._send(405 if code == 501 else code, b'{}')

    def do_GET(self):
        path = self.path.partition("?")[0]
        if path == "/":
            self._send(200, _PAGE, "text/html")
        elif path == "/health":
            # The listener is available but the gateway is not ready yet.
            self._send(200, b'{"ok":false,"upgrading":true}')
        elif path == "/upgrade/progress":
            public = _public(self.server.read, self.headers.get_all("X-WB-Upgrade-ID", []))
            if public is None:
                self._send(503, b'{}')
            else:
                self._send(200, json.dumps(public, separators=(",", ":")).encode("ascii"))
        else:
            self._send(404, b'{}')


class _Server(ThreadingHTTPServer):
    # Windows permits two listeners on the same port with SO_REUSEADDR.
    allow_reuse_address = os.name != "nt"
    daemon_threads = True
    block_on_close = False

    def server_bind(self):
        # HTTPServer.server_bind performs reverse DNS. No name service is
        # needed for this temporary listener.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address):
        # The browser can cancel a pending poll while ownership changes.
        pass


@contextmanager
def serving(host, port, read):
    """Serve public progress until exit, then release the port before returning."""
    if not callable(read):
        raise TypeError("read must be callable")
    if ":" in host:
        class Server(_Server):
            address_family = socket.AF_INET6
    else:
        Server = _Server
    with Server((host, port), _Handler) as server:
        server.read = read
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.025},
                                  name="upgrade-progress", daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            # Drop the job callback even for a client still sending headers.
            server.read = lambda: None
            worker.join()
