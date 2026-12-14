"""M1 supervisor failures, shutdown and legacy storage on isolated loopback."""
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import time
import unittest
from unittest.mock import Mock, call

if __package__:
    from .test_compatibility import AUTH, CHAT, request, sandbox
else:
    from test_compatibility import AUTH, CHAT, request, sandbox

from wb_gateway_supervisor import HybridSupervisor

try:
    import psutil
except ImportError:
    psutil = None


def owned_child(gw):
    """Only operate on the direct child proven by this instance's fresh status."""
    pid = gw.hybrid_status()["generation"]
    for child in psutil.Process(gw.proc.pid).children():
        if child.pid == pid and os.path.samefile(child.exe(), gw.env["WB_GATEWAY_BIN"]):
            return child
    raise AssertionError("fresh gateway child not found under test launcher")


class Lifecycle(unittest.TestCase):
    def assert_released(self, gw):
        with socket.socket() as sock:
            if os.name != "nt":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((gw.host, gw.port))
            sock.listen()

    def test_drain_failure_escalates_and_reaps(self):
        proxy = Mock()
        sup = HybridSupervisor(Mock(), proxy, "unused", [])
        sup.control = Mock()
        sup.control.ready_event.is_set.return_value = True
        sup.control.drain_go.side_effect = OSError("synthetic drain failure")
        child = sup.proc = Mock()
        child.poll.return_value = None
        child.stdin.close.side_effect = BrokenPipeError()
        timeout = subprocess.TimeoutExpired("synthetic", 3)
        child.wait.side_effect = [timeout, timeout, 1]
        sup.shutdown(0)
        sup.shutdown(30)
        sup._stop_child()
        sup.control.drain_go.assert_called_once_with(0)
        proxy.log.assert_called_once()
        self.assertEqual(child.mock_calls, [
            call.poll(), call.stdin.close(), call.wait(timeout=0),
            call.terminate(), call.wait(timeout=3), call.kill(), call.wait(timeout=3)])

    def test_rejected_shutdown_then_panel_exit(self):
        with sandbox("go") as (gw, up), gw:
            before = gw.hybrid_status()
            for headers in (AUTH, {"X-Panel-Token": "expired"}):
                self.assertEqual(request(gw, "/shutdown", {}, headers)[0], 401)
            time.sleep(.5)  # past the panel's deferred shutdown
            self.assertEqual(gw.hybrid_status()["generation"], before["generation"])
            panel = {"X-Panel-Token": gw._panel_login()}
            self.assertEqual(request(gw, "/shutdown", {}, panel),
                             (200, {"ok": True, "shutting_down": True}))
            self.assertEqual(gw.proc.wait(timeout=12), 0)
            self.assert_released(gw)
            self.assertEqual(up.state.snapshot()["total_calls"], 0)

    @unittest.skipUnless(psutil, "psutil needed to verify child ownership")
    def test_child_failure_stops_supervisor(self):
        with sandbox("go") as (gw, up), gw:
            child = owned_child(gw)
            child.kill()
            self.assertNotEqual(gw.proc.wait(timeout=10), 0)
            self.assertFalse(child.is_running())
            self.assert_released(gw)
            self.assertEqual(up.state.snapshot()["total_calls"], 0)

    @unittest.skipUnless(psutil, "psutil needed to verify child exit")
    def test_parent_loss_closes_listener(self):
        with sandbox("go") as (gw, up), gw:
            child = owned_child(gw)
            gw.proc.kill()
            gw.proc.wait(timeout=5)
            try:
                child.wait(timeout=8)
            finally:
                if child.is_running():
                    child.kill()
                    child.wait(timeout=5)
            self.assert_released(gw)
            self.assertEqual(up.state.snapshot()["total_calls"], 0)

    @unittest.skipIf(os.name == "nt", "Windows terminate bypasses POSIX signal handlers")
    def test_sigterm(self):
        with sandbox("go") as (gw, _), gw:
            gw.hybrid_status()
            gw.proc.send_signal(signal.SIGTERM)
            self.assertEqual(gw.proc.wait(timeout=12), 0)
            self.assert_released(gw)

    def test_legacy_jsonl_without_migration(self):
        with sandbox("go", native=["chat"], legacy=True) as (gw, up):
            log = Path(gw.usage_dir) / "usage.jsonl"
            old = b'{"at":1700000000,"realm":"cn","model":"mock","total_tokens":7}\n'
            log.write_bytes(old)
            with gw:
                self.assertEqual(request(gw, "/chat/completions", CHAT, AUTH)[0], 200)
                self.assertEqual(up.state.snapshot()["total_calls"], 1)
                self.assertFalse(Path(gw.status_path).exists())
            self.assertEqual(gw.proc.returncode, 0)
            self.assertIn("without silent migration", Path(gw.log_path).read_text("utf8"))
            self.assertFalse((log.parent / "ledger.sqlite3").exists())
            data = log.read_bytes()
            self.assertTrue(data.startswith(old))
            row, = data[len(old):].splitlines()
            self.assertEqual(json.loads(row)["outcome"], "completed")
            self.assert_released(gw)


if __name__ == "__main__":
    unittest.main()
