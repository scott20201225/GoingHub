"""Exercise packaged Windows launchers with inert scripts and no listening sockets."""
import contextlib
import io
import json
import os
import runpy
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))
BAT = ("start-wb-proxy", "start-wb-proxy-visible", "start-wb-proxy-lan",
       "start-wb-proxy-lan-visible", "restart-wb-proxy", "start-workbuddy-all",
       "start-go-panel")
STUB = """
import json, os, sys
from pathlib import Path
root = Path(__file__).parent
probe = '--probe-only' in sys.argv
if probe and Path(__file__).name != 'wb_proxy.py':
    sys.exit(1)
if probe:
    sys.exit(0 if (root/'started').exists() else 3)
result = [Path(__file__).name, Path(sys.executable).stem, sys.argv[1:], os.getenv('API_KEY')]
temp = root / 'tmp'
temp.write_text(json.dumps(result))
temp.replace(root / 'started')
"""


class Package(unittest.TestCase):
    def test_siblings(self):
        files = (ROOT / "release/portable.txt").read_text(encoding="utf8").splitlines()
        for name in [n + ".bat" for n in BAT] + ["wb_upgrade.py", "wb_proxy.py", "console_tail.py"]:
            self.assertIn(name, files)
            source = BACKEND if name.endswith(".py") else ROOT
            self.assertTrue((source / name).is_file())

    def test_health_signatures(self):
        deps = ("wb_accounts", "wb_identity", "wb_pricing")
        with patch.dict(sys.modules, dict.fromkeys(deps, SimpleNamespace())):
            cli = runpy.run_path(str(BACKEND / "wb_gateway_cli.py"))
        args = SimpleNamespace(host="127.0.0.1", port=25347)
        app = SimpleNamespace(_SilentListener=cli["_SilentListener"], launcher_hint=str, port_owner_hint=str)
        cli["initialize"](app)
        go = dict(engine="go", autonomous=True, panel=True, ok=True)
        with contextlib.redirect_stdout(io.StringIO()):
            for data in (go, {"accounts": 0}):
                app._probe_health = lambda *a: data
                self.assertTrue(cli["_probe_running_instance"](args))
            for data in ({"ok": True}, {"upgrading": True, "ok": False}, dict(go, ok=False),
                         dict(go, service="other"), dict(go, autonomous=False)):
                app._probe_health = lambda *a: data
                with self.assertRaises(SystemExit) as exc:
                    cli["_probe_running_instance"](args)
                self.assertEqual(exc.exception.code, 1)

    @unittest.skipUnless(os.name == "nt", "Windows creation flags")
    def test_hidden_go_subprocess(self):
        deps = ("wb_data_backup", "wb_gateway_supervisor", "wb_ledger", "wb_settings", "wb_usage_io")
        with patch.dict(sys.modules, dict.fromkeys(deps, SimpleNamespace())):
            upgrade = runpy.run_path(str(BACKEND / "wb_upgrade.py"))
        with patch.object(sys, "executable", "pythonw.exe"):
            self.assertEqual(upgrade["_creation_flags"](), subprocess.CREATE_NO_WINDOW)
        with patch.object(sys, "executable", "python.exe"):
            self.assertEqual(upgrade["_creation_flags"](), 0)


@unittest.skipUnless(os.name == "nt", "requires cmd.exe")
class WindowsLaunch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "WorkBuddy (old)"
        runtime = self.root / "python"
        runtime.mkdir(parents=True)
        home = Path(sys.base_prefix)
        # Store launchers are app execution aliases and cannot be copied.
        store = "windowsapps" in str(home).lower()
        if not store:
            for exe in ("python.exe", "pythonw.exe"):
                shutil.copyfile(home / exe, runtime / exe)
        for bat in BAT:
            target = self.root / (bat + ".bat")
            shutil.copyfile(ROOT / target.name, target)
            if store:
                code = target.read_text("ascii")
                for exe in ("python.exe", "pythonw.exe"):
                    code = code.replace("python\\" + exe if bat == "start-go-panel" else
                                        "%HERE%python\\" + exe, str(Path(sys.executable).with_name(exe)))
                target.write_text(code, encoding="mbcs")
        for name in ("wb_proxy.py", "wb_upgrade.py", "console_tail.py"):
            (self.root / name).write_text(STUB if name != "console_tail.py" else
                "from pathlib import Path\nimport sys\nPath(__file__).with_name('viewer').write_text(' '.join(sys.argv[1:]))")
        self.env = dict(os.environ, PYTHONHOME=str(home), PYTHONPATH="", PYTHONDONTWRITEBYTECODE="1",
                        PATH=str(home) + os.pathsep + os.environ["PATH"], API_KEY="inherited",
                        WB_LAUNCH_MODE="", WORKBUDDY_PYTHON="", WORKBUDDY_PROBE_PYTHON="",
                        WORKBUDDY_LAUNCH_SKIP_WINDOW="1")

        if store:
            self.env.pop("PYTHONHOME")

    def launch(self, bat, args="", *, lan=False, silent=False, key="inherited", port="8788",
               script="wb_upgrade.py", viewer=False):
        out = self.root / "started"
        out.unlink(missing_ok=True)
        proc = subprocess.run(["cmd.exe", "/d", "/c", bat + ".bat", *args.split()],
                              cwd=self.root, env=self.env, input=b"\r\n", capture_output=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        deadline = time.monotonic() + 4
        tail = self.root / "viewer"
        while (not out.exists() or viewer and not tail.exists()) and time.monotonic() < deadline:
            time.sleep(.03)
        self.assertTrue(out.exists(), proc.stdout + proc.stderr)
        self.assertEqual(json.loads(out.read_text()),
                         [script, "pythonw" if silent else "python", ["--port", port] + ["--lan"] * lan, key])
        self.assertEqual(tail.exists(), viewer)
        if viewer:
            self.assertEqual(tail.read_text(), "--port " + port)
            tail.unlink()

    def test_visible_and_legacy(self):
        self.launch("start-wb-proxy-visible")
        self.launch("start-wb-proxy-lan-visible", "25341 sample", lan=True, port="25341", key="sample")
        (self.root / "wb_upgrade.py").unlink()
        self.launch("start-wb-proxy-lan-visible", "25342 old", lan=True, port="25342",
                    key="old", script="wb_proxy.py")

    def test_silent_and_log_viewer(self):
        self.launch("start-wb-proxy", "25343", port="25343", silent=True, viewer=True)
        self.launch("start-wb-proxy-lan", lan=True, silent=True, viewer=True)

    def test_workbench_and_direct(self):
        self.launch("start-workbuddy-all", "25344", port="25344", silent=True)
        self.launch("start-go-panel", "--port 25345 --lan", port="25345", lan=True)

    def test_restart_mock_processes(self):
        bat = self.root / "restart-wb-proxy.bat"
        code = bat.read_text("ascii")
        # Never enumerate or terminate real processes, even if the launcher changes.
        self.assertEqual(code.count("Get-CimInstance Win32_Process"), 1)
        self.assertEqual(code.count("taskkill.exe /T /F /PID $p.ProcessId"), 1)
        fake = ("@(foreach ($path in 'wb_proxy.py','wb_upgrade.py','other\\wb_proxy.py','wb_proxy.py.bak') "
                "{ [pscustomobject]@{Name='pythonw.exe'; ProcessId=$path; "
                "CommandLine='pythonw '+[char]34+$env:WB_RESTART_ROOT+$path+[char]34+' --port 25346'} })")
        code = code.replace("Get-CimInstance Win32_Process", fake).replace(
            "taskkill.exe /T /F /PID $p.ProcessId", "Add-Content -Path stopped -Value $p.ProcessId")
        bat.write_text(code, encoding="ascii")
        self.env["WB_LAUNCH_MODE"] = "console"
        self.launch("restart-wb-proxy", "25346 example", port="25346", lan=True, key="example")
        self.assertEqual((self.root / "stopped").read_text().splitlines(), ["wb_upgrade.py", "wb_proxy.py"])


if __name__ == "__main__":
    unittest.main()
