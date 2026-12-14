"""Synthetic portable updater checks. No child processes, listeners or real data."""
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
import wb_update_portable as u


class OnlineHandoff(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.port = 18347
        self.pid = 13245 if os.getpid() != 13245 else 13246
        self.enterContext(mock.patch.dict(os.environ, {}, clear=True))
        self.launch = self.enterContext(mock.patch.object(u, "_launch_candidate"))
        self.enterContext(mock.patch.object(u, "stop_gateway", side_effect=AssertionError))
        self.enterContext(mock.patch.object(u, "is_visible_process", return_value=False))
        self.enterContext(mock.patch.object(u, "_write_status"))
        self.free = self.enterContext(mock.patch.object(u, "wait_port_free", return_value=True))
        self.signal = self.enterContext(mock.patch.object(u, "_signal_and_wait"))

    def test_launcher_paths_lan_and_engine(self):
        entry = self.root / "wb_upgrade.py"
        entry.touch()
        os.environ.update(ACCOUNTS_DIR="C:/custom/a", WB_PROXY_USAGE_DIR="D:/custom/u",
                          WB_GATEWAY_ENGINE="go", WB_GO_PARENT="1", WB_RESIDENT_WORKER="1",
                          WB_WIZARD_PENDING="1", WB_HANDOFF_TOKEN="local")
        for forced in ("", "python", "go"):
            os.environ["WB_UPGRADE_FORCED"] = forced
            with mock.patch.object(os, "name", "nt"):
                u.start_service(str(self.root), self.port, True)
            cmd = self.launch.call_args.args[0]
            self.assertEqual(cmd[-4:], [str(entry), "--port", str(self.port), "--lan"])
            env = self.launch.call_args.kwargs["env"]
            self.assertEqual(env.get("WB_GATEWAY_ENGINE"), forced or None)
            self.assertEqual(env["ACCOUNTS_DIR"], "C:/custom/a")
            self.assertEqual(env["WB_PROXY_USAGE_DIR"], "D:/custom/u")
            self.assertFalse(set(env) & {"WB_WIZARD_PENDING", "WB_GO_PARENT",
                                         "WB_RESIDENT_WORKER", "WB_HANDOFF_TOKEN"})

    def test_legacy_visible_lan(self):
        with mock.patch.object(os, "name", "nt"):
            u.start_service(str(self.root), self.port, True, True)
        self.assertEqual(self.launch.call_args.args[0][-2:],
                         ["start-wb-proxy-lan-visible.bat", str(self.port)])

    def test_pid_and_port_bounds(self):
        for pid in (True, 0, -1, 1, 2**32, os.getpid(), "123"):
            with self.assertRaises(u.UpdateError):
                u._stop_running(pid, self.port)
        for port in (-1, 0, True, 65536):
            with self.assertRaises(u.UpdateError):
                u.start_service(str(self.root), port, False)
        self.signal.assert_not_called()
        self.launch.assert_not_called()

    def test_parent_identity_and_go_exit(self):
        os.environ.update(WB_HANDOFF_TOKEN="token", WB_GO_PARENT="1",
                          WB_HANDOFF_PID=str(self.pid), WB_HANDOFF_PORT=str(self.port),
                          WB_HANDOFF_GO=str(self.pid + 100))
        with mock.patch.object(os, "name", "nt"), mock.patch.object(
                os, "getppid", return_value=self.pid):
            with self.assertRaises(u.UpdateError):
                u._stop_running(self.pid + 1, self.port)
            with self.assertRaises(u.UpdateError):
                u._stop_running(self.pid, self.port + 1)
            self.signal.assert_not_called()
            u._stop_running(self.pid, self.port)
        self.signal.assert_called_once_with([self.pid, self.pid + 100], "token")

    def test_busy_port_does_not_kill_an_unknown_owner(self):
        self.free.return_value = False
        with mock.patch.object(os, "name", "nt"), self.assertRaises(u.UpdateError):
            u._stop_running(self.pid, self.port)
        self.signal.assert_not_called()
        u.stop_gateway.assert_not_called()

    def test_spawn_hands_off_lan_and_verified_go_identity(self):
        os.environ.update(WB_GO_PARENT="1", WB_RESIDENT_WORKER="1")
        proxy = mock.Mock()
        sup = proxy._GATEWAY_MANAGER.p._HYBRID_SUPERVISOR
        sup.proc.pid = os.getppid()
        sup.control.managed_panel = True
        cmd = ["python", "helper", "--port", str(self.port), "--lan", "1"]
        with mock.patch.dict(sys.modules, wb_proxy=proxy), mock.patch.object(
                u, "app_root", return_value=str(self.root)), mock.patch.object(
                u.subprocess, "Popen") as popen, mock.patch("threading.Thread") as thread, \
                mock.patch.object(os, "name", "nt"):
            u._spawn_helper(cmd, "1.0.0", "failed")
            env = popen.call_args.kwargs["env"]
            self.assertEqual(env["WB_HANDOFF_LAN"], "1")
            self.assertEqual(env["WB_HANDOFF_GO"], str(os.getppid()))
            self.assertEqual(env["WB_HANDOFF_PORT"], str(self.port))
            self.assertEqual(thread.call_args.kwargs["args"][1], env["WB_HANDOFF_TOKEN"])
            sup.proc.pid += 1
            with self.assertRaises(u.UpdateError):
                u._spawn_helper(cmd, "1.0.0", "failed")
            popen.assert_called_once()

    def test_authenticated_stop(self):
        manager = mock.Mock()
        sup = manager.p._HYBRID_SUPERVISOR
        sup.control.managed_panel = True
        u._listen_for_stop(io.BytesIO(b"other\n"), "token", manager)
        sup.control.drain_go.assert_not_called()
        u._listen_for_stop(io.BytesIO(b"token\r\n"), "token", manager)
        sup.control.drain_go.assert_called_once_with(30)
        sup.shutdown.assert_not_called()
        manager.p._HYBRID_SUPERVISOR = None
        u._listen_for_stop(io.BytesIO(b"token\n"), "token", manager)
        manager.listener.shutdown.assert_called_once()

    def test_binary_lock_retry(self):
        fn = mock.Mock(side_effect=[PermissionError(), "ok"])
        with mock.patch.object(os, "name", "nt"), mock.patch.object(u.time, "sleep"):
            self.assertEqual(u._retry_locked(fn), "ok")
            with self.assertRaises(FileNotFoundError):
                u._retry_locked(mock.Mock(side_effect=FileNotFoundError()))

    def test_failed_candidate_is_closed_before_restore(self):
        os.environ["WB_HANDOFF_LAN"] = "1"
        manifest = self.root / u.MANIFEST_NAME
        manifest.write_bytes(b"live")
        events = []
        def launch(root, port, lan, visible):
            events.append((port, lan))
            return lambda abort: events.append(("abort", abort))

        def apply(*args):
            manifest.write_bytes(b"old")

        with mock.patch.object(u, "_stop_running"), mock.patch.object(
                u, "find_backup", return_value="synthetic"), mock.patch.object(
                u, "read_backup_meta", return_value=("1.0.0", [], [])), mock.patch.object(
                u, "restore_backup", side_effect=apply), mock.patch.object(
                u, "wait_health", side_effect=[False, True]), mock.patch.object(
                u, "backup_upgrade_data") as data:
            result = u.run_rollback(self.root, self.root, "1.0.0", self.port,
                                    self.pid, start_service_fn=launch)
        self.assertEqual(result, 1)
        self.assertEqual(events, [(self.port, True), ("abort", True),
                                  (self.port, True), ("abort", False)])
        self.assertEqual(manifest.read_bytes(), b"live")
        data.assert_not_called()

    def test_offline_backup_failure_restarts_without_copy(self):
        events = []
        def download(url, path):
            Path(path).write_bytes(b"fixture")

        for key, value in dict(asset_urls=("zip", "sha", "file.zip"),
                               parse_checksums={"file.zip": "sum"}, sha256_file="sum",
                               read_zip_manifest={"root": "app"}, safe_extract=None,
                               validate_stage={"files": []}, profile_files=[],
                               backup_current=("saved", [], []), wait_health=True).items():
            self.enterContext(mock.patch.object(u, key, return_value=value))
        self.enterContext(mock.patch.object(u, "download", side_effect=download))
        self.enterContext(mock.patch.object(u, "_stop_running", side_effect=lambda *a: events.append("stop")))
        def backup(root):
            events.append("data")
            raise u.UpdateError("offline backup failed")

        with mock.patch.object(u, "backup_upgrade_data", side_effect=backup), \
                mock.patch.object(u, "apply_stage") as apply, \
                mock.patch.object(u, "restore_backup") as restore:
            result = u.run_update(self.root, self.root, "v2.0.0", "2.0.0", self.port,
                                  True, self.pid, "local", start_service_fn=lambda *a: events.append("restart"))
        self.assertEqual(result, 1)
        self.assertEqual(events, ["stop", "data", "restart"])
        apply.assert_not_called()
        restore.assert_not_called()


if __name__ == "__main__":
    unittest.main()
