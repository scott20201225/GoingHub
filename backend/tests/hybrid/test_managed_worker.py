"""Go-parent protocol with a synthetic local admin server and isolated Python worker."""
from contextlib import closing
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import sqlite3
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _harness import BACKEND, build_synthetic_env
import wb_gateway_control as control
import wb_gateway_policy as policy

EPOCH = "synthetic-epoch"
TOKEN = "synthetic-internal"
LOCAL = "127.0.0.1"


class Admin(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if (self.headers.get("X-WB-Internal-Token") != TOKEN or
                self.headers.get("X-WB-Internal-Epoch") != EPOCH):
            return self.send_error(403)
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.server.calls.append((self.command, self.path))
        if self.path == "/status":
            data = dict(ok=True, independent=True, version=control.GATEWAY_VERSION,
                        managed_panel=True, panel_restarts=3, panel_healthy=True,
                        panel_pid=self.server.worker_pid, epoch=EPOCH, active_engine="go",
                        pending_settlements=0, deep_blocked=False,
                        hits={b: dict.fromkeys(control._ROUTES, 0) for b in control._BUCKETS})
        elif self.path in ("/reload", "/restart-panel"):
            data = dict(ok=True, epoch=EPOCH)
        else:
            return self.send_error(404)
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_GET


class ManagedWorker(unittest.TestCase):
    def test_worker(self):
        with tempfile.TemporaryDirectory() as root, ThreadingHTTPServer((LOCAL, 0), Admin) as admin:
            admin.calls = []
            thread = threading.Thread(target=admin.serve_forever, daemon=True)
            thread.start()
            try:
                self._exercise(root, admin)
            finally:
                admin.shutdown()
                thread.join(3)
            self.assertEqual([path for verb, path in admin.calls if verb == "POST"],
                             ["/reload", "/reload", "/restart-panel"])

    def _exercise(self, root, admin):
        url = "http://127.0.0.1:%d" % admin.server_port
        accounts, usage, env = build_synthetic_env(root, url, gateway_engine="go")
        ledger = Path(usage, "ledger.sqlite3")
        before = ledger.stat()
        Path(root, "sitecustomize.py").write_text(
            "import sys\n"
            "def guard(event, args):\n"
            "    if event in ('socket.connect','socket.bind') and args[1][0] != '127.0.0.1':\n"
            "        raise RuntimeError('nonlocal network disabled')\n"
            "sys.addaudithook(guard)\n", encoding="utf8")
        env.update(WB_RESIDENT_WORKER="1", WB_GO_PARENT="1", WB_GATEWAY_DEEP="1",
                   WB_GATEWAY_NATIVE_ROUTES="chat,responses,messages", PYTHONPATH=root,
                   WB_GATEWAY_BIN=str(Path(root, "missing")))
        args = [sys.executable, "-X", "utf8", "-u", str(Path(BACKEND, "wb_proxy.py")),
                "--host", LOCAL, "--port", str(admin.server_port),
                "--accounts-dir", accounts, "--usage-dir", usage, "--gateway-engine", "go"]
        with tempfile.TemporaryFile() as logs, subprocess.Popen(
                args, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=logs, cwd=BACKEND) as worker:
            admin.worker_pid = worker.pid
            try:
                info = dict(epoch=EPOCH, ipc_token=TOKEN, pid=os.getpid(), admin=url,
                            ledger_path=str(ledger), version=control.GATEWAY_VERSION)
                worker.stdin.write(json.dumps(info).encode() + b"\n")
                worker.stdin.flush()
                ready = queue.Queue()
                threading.Thread(target=lambda: ready.put(worker.stdout.readline()),
                                 daemon=True).start()
                line = ready.get(timeout=20)
                if not line:
                    logs.seek(0)
                    self.fail(logs.read().decode("utf8", "replace")[-1200:])
                self.assertRegex(line, rb"^WB_PANEL_READY=127\.0\.0\.1:\d+\r?\n$")
                port = int(line.split(b":")[1])
                self.assertNotEqual(port, admin.server_port)

                def request(path, body=None, *, internal=True, session=""):
                    headers = {"Content-Type": "application/json"}
                    if internal:
                        headers.update({"X-WB-Internal-Token": TOKEN, "X-WB-Client-IP": LOCAL})
                    if session:
                        headers["X-Panel-Token"] = session
                    with closing(http.client.HTTPConnection(LOCAL, port, timeout=5)) as conn:
                        conn.request("GET" if body is None else "POST", path,
                                     None if body is None else json.dumps(body), headers)
                        with conn.getresponse() as resp:
                            raw = resp.read()
                            return resp.status, json.loads(raw) if resp.status == 200 else {}

                self.assertEqual(request("/health", internal=False)[0], 404)
                self.assertEqual(request("/panel/login", {"password": "admin"}, internal=False)[0], 404)
                status, data = request("/panel/login", {"password": "admin"})
                self.assertEqual(status, 200)
                session = data["token"]
                base = "/settings/gateway"
                status, data = request(base, session=session)
                self.assertEqual(status, 200)
                runtime = data["runtime"]
                self.assertTrue(runtime["managed_panel"] and runtime["panel_healthy"])
                self.assertEqual((runtime["panel_restarts"], runtime["panel_pid"]), (3, worker.pid))
                self.assertNotIn(EPOCH, json.dumps(data))
                self.assertNotIn(TOKEN, json.dumps(data))
                self.assertEqual(request("/settings/save", {"enable_anthropic_messages": True},
                                         session=session)[0], 200)
                for verb in ("reload", "restart-panel"):
                    path = base + "/" + verb
                    self.assertEqual(request(path, {})[0], 401)
                    self.assertEqual(request(path, {}, session=session), (200, {"ok": True}))
                worker.stdin.close()
                self.assertEqual(worker.wait(timeout=10), 0)
                self.assertEqual(worker.stdout.read(), b"")
                self.assertTrue(os.path.samestat(before, ledger.stat()))
            finally:
                if not worker.stdin.closed:
                    worker.stdin.close()
                try:
                    worker.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    worker.kill()

    def test_missing_ledger_does_not_trigger_conversion(self):
        import wb_management_storage as storage
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"WB_GO_PARENT": "1"}):
            app = SimpleNamespace(ACCOUNTS_DIR=root, _USAGE_DB_LOCK=threading.Lock(),
                                  USAGE_LOG=str(Path(root, "usage.jsonl")))
            with patch.object(storage, "app", app, create=True), patch.object(
                    storage.wb_ledger, "convert") as convert:
                with self.assertRaises(RuntimeError):
                    storage._init_usage_index()
                convert.assert_not_called()
            self.assertFalse(Path(root, "ledger.sqlite3").exists())

    def test_actions_are_scoped_to_the_attached_parent(self):
        ctl = control.GatewayControl(SimpleNamespace(log=Mock()), EPOCH, ipc_token=TOKEN)
        with patch.object(ctl, "_admin", return_value={"ok": True, "epoch": "other"}) as admin:
            with self.assertRaises(ValueError):
                ctl.panel_action("restart-panel")
            ctl.managed_panel = True
            with self.assertRaises(ValueError):
                ctl.panel_action("drain")
            admin.assert_not_called()
            self.assertFalse(ctl.reload_settings())
            admin.assert_called_once_with("/reload", 5, {"epoch": EPOCH})

    def test_managed_save_keeps_go_rotation(self):
        import wb_accounts
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"WB_GO_PARENT": "1"}):
            path = Path(root, "imported.json")
            row = dict(uid="fixture", realm="cn", accessToken="old", refreshToken="previous")
            acct = wb_accounts.Account(row, str(path))
            row.update(accessToken="rotated", refreshToken="new", expiresAt=2000000000)
            path.write_text(json.dumps(row), encoding="utf8")
            self.assertFalse(acct.refresh())
            acct.enabled = False
            acct.save(root)
            saved = json.loads(path.read_text(encoding="utf8"))
            self.assertEqual(saved["accessToken"], "rotated")
            self.assertEqual(saved["refreshToken"], "new")
            self.assertFalse(saved["enabled"])
            self.assertFalse(Path(root, "fixture.json").exists())
            acct.access_token = "reimported"
            acct.save(root, replace_credentials=True)
            self.assertEqual(json.loads(path.read_text(encoding="utf8"))["accessToken"], "reimported")

    def test_observation_without_policy_or_renewal(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory, "events.sqlite3")
            store = SimpleNamespace(connection=lambda: sqlite3.connect(db))
            with closing(store.connection()) as cx:
                cx.execute("CREATE TABLE events(id INTEGER PRIMARY KEY,raw TEXT)")
                cx.execute("INSERT INTO events(raw) VALUES(?)", ('{"engine":"go"}',))
                cx.commit()
            app = SimpleNamespace(USAGE_LOG="unused", POOL=SimpleNamespace(accounts=[]),
                                  _after_usage_commit=Mock())
            ctl = SimpleNamespace(proxy=app, _admin=Mock())
            with patch.object(policy.wb_ledger, "store", return_value=store):
                observer = policy.UsageObserver(ctl)
            row = {"engine": "go", "total_tokens": 12}
            with closing(store.connection()) as cx:
                cx.execute("INSERT INTO events(raw) VALUES(?)", (json.dumps(row),))
                cx.commit()
            observer.tick()
            observer.tick()
            app._after_usage_commit.assert_called_once_with(row)
            ctl._admin.assert_not_called()
            self.assertFalse(hasattr(ctl, "publisher"))


if __name__ == "__main__":
    unittest.main()
