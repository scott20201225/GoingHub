"""Offline Windows update from the v2.6.1 tag to a synthetic v2.6.2.

py -3.11 -B tests/hybrid/check_online_upgrade.py path/to/current-portable.zip

Only the old listener and GitHub transport are stand-ins. The detached helper,
checksum, backup, installation, BAT restart, panel login and wizard are real.
"""
import ctypes
import hashlib
import http.client as http_client
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = Path(__file__).resolve().parents[2]
HOST = "127.0.0.1"
VERSION = "2.6.2"
ASSET = f"workbuddy2api-hub-v{VERSION}.zip"
MANIFEST = "release-manifest.json"
BAT = "start-wb-proxy.bat"
PACKAGE = os.getenv("WB_TEST_PORTABLE_ZIP")

# Applied to all Python descendants, including the detached updater. Keep
# asset_urls and download untouched. Redirect only the two exact release URLs.
GUARD = r"""
import os, sys, shlex, urllib.request
from pathlib import Path
base = Path(os.environ["TEMP"])
allowed = {int(os.environ["TEST_PORT"]), int(os.environ["TEST_HTTP"])}
def audit(event, args):
    if event in ("socket.connect", "socket.bind", "socket.sendto"):
        addr = args[-1]
        if not isinstance(addr, tuple) or addr[0] != "127.0.0.1" or addr[1] not in allowed:
            raise OSError("sandbox endpoint refused")
    elif event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"):
        if args[0] != "127.0.0.1":
            raise OSError("sandbox DNS refused")
    elif event == "subprocess.Popen":
        exe = Path(args[0] or shlex.split(args[1], posix=False)[0].strip(chr(34))).stem.lower()
        if exe == "taskkill" and args[1] != "taskkill /PID " + os.environ["TEST_PID"] + " /F":
            raise OSError("only the fixture listener may be stopped")
        if exe == "cmd" and Path(sys.argv[0]).name == "wb_update_apply.py":
            (base / "restart.txt").write_text(args[1], encoding="utf8")
        elif exe.startswith("wb-gateway") and "--check-config" not in args[1]:
            raise OSError("only offline config inspection permitted")
sys.addaudithook(audit)
if Path(sys.argv[0]).name == "wb_update_apply.py":
    original = urllib.request.urlopen
    def local(req, *args, **kw):
        if isinstance(req, urllib.request.Request):
            prefix = "https://github.com/niyouqianma/workbuddy2api-hub/releases/download/v2.6.2/"
            name = req.full_url.removeprefix(prefix)
            if name not in ("workbuddy2api-hub-v2.6.2.zip", "SHA256SUMS"):
                raise OSError("unexpected asset")
            req = urllib.request.Request("http://127.0.0.1:" + os.environ["TEST_HTTP"] + "/" + name,
                                         headers=dict(req.header_items()))
        return original(req, *args, **kw)
    urllib.request.urlopen = local
"""

# Wait for job assignment before starting any helper. Keep this process alive
# and listening until the real v2.6.1 helper stops its own caller by PID.
OLD = r"""
import os, socket, sys, sitecustomize
import wb_update_portable as update
os.environ["TEST_PID"] = str(os.getpid())
port = int(os.environ["TEST_PORT"])
with socket.socket() as listener:
    listener.bind(("127.0.0.1", port))
    listener.listen()
    for line in sys.stdin:
        state = update.request_install(line.strip(), "2.6.1", port=port)
        print(state["state"], flush=True)
"""


def prepare(base, package):
    app = base / "wb-proxy"
    app.mkdir()
    names = ["wb_update_portable.py", "wb_update_apply.py", "wb_proxy.py",
             BAT, "start-wb-proxy-visible.bat"]
    for name in names:
        data = subprocess.check_output(
            ["git", "show", "refs/tags/v2.6.1:" + name], cwd=ROOT, timeout=15,
            env=dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="file"))
        (app / name).write_bytes(data)
    (base / MANIFEST).write_text(json.dumps(dict(root=app.name, version="2.6.1", files=names)))
    with zipfile.ZipFile(package) as src, zipfile.ZipFile(base / ASSET, "x") as out:
        manifest = json.loads(src.read(MANIFEST))
        source = (ROOT / "backend" / "wb_proxy.py").read_bytes()
        server = re.search(rb'server_version = "wb-proxy/([^"]+)"', source)
        if not server or manifest["root"] != app.name or manifest["version"] != server[1].decode():
            raise ValueError("expected portable package matching this checkout")
        for entry in src.namelist():
            if entry.startswith("wb-proxy/python/"):
                src.extract(entry, base)
        manifest.update(tag="v" + VERSION, version=VERSION)
        out.writestr(MANIFEST, json.dumps(manifest))
        for name in manifest["files"]:
            path = "wb-proxy/" + name
            data = src.read(path)
            if "/" not in name and name.endswith((".py", ".bat")):
                source_dir = ROOT / "backend" if name.endswith(".py") else ROOT
                data = (source_dir / name).read_bytes()
            if name == "wb_proxy.py":
                data, count = re.subn(re.escape(server[0]),
                                      b'server_version = "wb-proxy/2.6.2"', data)
                if count != 1:
                    raise ValueError("expected one server version")
            out.writestr(path, data)
    return app


class Downloads(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.seen.append(self.path)
        if self.path == "/" + ASSET:
            data = self.server.asset
        elif self.path == "/SHA256SUMS":
            data = f"{self.server.digest}  {ASSET}\n".encode()
        else:
            return self.send_error(404)
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def stop_job(kernel, job):
    # Detached cmd and Python processes inherit this private Windows job.
    try:
        if not kernel.TerminateJobObject(job, 1):
            raise ctypes.WinError()
        info = (ctypes.c_ulong * 12)()
        for _ in range(100):
            if not kernel.QueryInformationJobObject(job, 1, info, ctypes.sizeof(info), None):
                raise ctypes.WinError()
            if not info[10]:  # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION.ActiveProcesses
                return
            time.sleep(.03)
        raise RuntimeError("sandbox children still active")
    finally:
        kernel.CloseHandle(job)


@unittest.skipUnless(os.name == "nt", "Windows portable BAT")
class OnlineUpgrade(unittest.TestCase):
    def test_online_upgrade(self):
        if not PACKAGE:
            self.fail("pass the M20.7 portable zip or set WB_TEST_PORTABLE_ZIP")
        base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="wb-ota-")))
        app = prepare(base, PACKAGE)
        old_bat = (app / BAT).read_bytes()
        self.assertNotEqual(old_bat, (ROOT / BAT).read_bytes())
        accounts, usage = app / "accounts", app / "usage"
        accounts.mkdir()
        usage.mkdir()
        (accounts / "settings.json").write_text(json.dumps(dict(
            api_keys=[], usage_db_enabled=False, scheduler_enabled=False, daily_activity=False,
            update_check_enabled=False, credits_refresh_hours=0, pricing_enabled=False)))
        journal = usage / "usage.jsonl"
        history = (json.dumps(dict(at=int(time.time()), request_id="offline-261", status=200,
                                   account="synthetic", model="fixture", realm="cn",
                                   prompt_tokens=9, completion_tokens=4, total_tokens=13,
                                   outcome="completed", credit=.125)) + "\n").encode()
        journal.write_bytes(history)
        http = self.enterContext(HTTPServer((HOST, 0), Downloads))
        http.asset = (base / ASSET).read_bytes()
        http.digest = "0" * 64
        http.seen = []
        with socket.socket() as s:
            s.bind((HOST, 0))
            port = s.getsockname()[1]
        self.assertNotIn(8799, (port, http.server_port))
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(http.shutdown)
        (base / "sitecustomize.py").write_text(GUARD, encoding="utf8")
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "SystemDrive", "ComSpec")}
        env.update({k: str(base) for k in ("APPDATA", "LOCALAPPDATA", "HOME", "USERPROFILE",
                                           "TEMP", "TMP", "TMPDIR", "PYTHONPATH")})
        env.update(PATH=str(Path(env["SystemRoot"]) / "System32"), PYTHONUTF8="1",
                   PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1", NO_PROXY="*",
                   ACCOUNTS_DIR=str(accounts), WB_PROXY_USAGE_DIR=str(usage),
                   TEST_HTTP=str(http.server_port), TEST_PORT=str(port),
                   WB_CREDITS_WARM_START="0", WB_PROXY_CATALOG_REMOTE="off", WB_USAGE_WARMUP="0")
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.restype = ctypes.c_void_p
        job = ctypes.c_void_p(kernel.CreateJobObjectW(None, None))
        if not job:
            raise ctypes.WinError()
        old = self.enterContext(subprocess.Popen(
            [app / "python/python.exe", "-u", "-c", OLD], cwd=app, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True))
        self.addCleanup(stop_job, kernel, job)
        if not kernel.AssignProcessToJobObject(job, ctypes.c_void_p(int(old._handle))):
            old.kill()
            raise ctypes.WinError()

        def install():
            old.stdin.write("v" + VERSION + "\n")
            old.stdin.flush()
            self.assertEqual(old.stdout.readline().strip(), "queued")
            deadline = time.monotonic() + 65
            while time.monotonic() < deadline:
                status = json.loads((app / "updates/status.json").read_bytes())
                if status["state"] in ("failed", "succeeded", "rolling_back", "rolled_back"):
                    return status
                time.sleep(.1)
            self.fail(status)

        failed = install()
        self.assertEqual(failed["state"], "failed", failed)
        self.assertIn("SHA-256", failed["message"])
        self.assertIsNone(old.poll())
        self.assertFalse((base / "restart.txt").exists())
        self.assertEqual((app / BAT).read_bytes(), old_bat)
        self.assertFalse((app / "wb_upgrade.py").exists())
        http.digest = hashlib.sha256(http.asset).hexdigest()
        result = install()
        self.assertEqual(result["state"], "succeeded", result)
        old.wait(timeout=5)
        self.assertEqual(http.seen, ["/" + ASSET, "/SHA256SUMS"] * 2)
        self.assertEqual((app / "updates" / ("backup-" + VERSION) / BAT).read_bytes(), old_bat)
        self.assertEqual((app / BAT).read_bytes(), (ROOT / BAT).read_bytes())
        self.assertIn(f"start-wb-proxy-visible.bat {port}", (base / "restart.txt").read_text())
        self.assertEqual(json.loads((base / MANIFEST).read_bytes())["version"], VERSION)

        def panel(path, body=None, token=""):
            conn = http_client.HTTPConnection(HOST, port, timeout=15)
            try:
                conn.request("POST" if body else "GET", path, json.dumps(body) if body else None,
                             {"Origin": f"http://{HOST}:{port}", "X-Panel-Token": token,
                              "Content-Type": "application/json"})
                reply = conn.getresponse()
                self.assertEqual(reply.status, 200, path)
                self.assertIn("wb-proxy/" + VERSION, reply.getheader("Server"))
                return json.loads(reply.read())
            finally:
                conn.close()

        token = panel("/panel/login", {"password": "admin"})["token"]
        self.assertTrue(panel("/settings", token=token)["gateway_wizard"])
        report = panel("/settings/gateway/wizard", token=token)
        self.assertTrue(report["ok"])
        wizard = report["wizard"]
        for key, value in dict(state="offer", storage="jsonl", requests=1, tokens=13,
                               credit=.125, reason="ready").items():
            self.assertEqual(wizard[key], value, wizard)
        self.assertEqual(journal.read_bytes(), history)


if __name__ == "__main__":
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
        PACKAGE = sys.argv.pop(1)
    unittest.main(verbosity=2)
