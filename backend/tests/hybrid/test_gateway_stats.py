"""Synthetic process snapshots only. No processes, sockets or real OS counters."""
import ctypes
import io
from pathlib import Path
import struct
import sys
import unittest
from unittest.mock import MagicMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
import wb_gateway_stats as stats  # noqa: E402


def child(pid=22):
    return Mock(pid=pid, poll=Mock(return_value=None), args=["private-command"])


def empty(pid):
    return {"pid": pid, "rss_bytes": None, "threads": None, "connections": None, "cpu_pct": None}


class ProcessStatsTests(unittest.TestCase):
    def setUp(self):
        self.sampler = stats.ProcessStats()
        self.replace(stats.os, "getpid", return_value=11)
        self.replace(stats.sys, "platform", "linux")
        self.clock = self.replace(stats.time, "monotonic", return_value=10.0)
        self.replace(stats.time, "sleep", side_effect=AssertionError("unexpected sleep"))

    def replace(self, obj, name, *args, **kwargs):
        p = patch.object(obj, name, *args, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def test_cpu_deltas_cache_and_child_exit(self):
        proc = child()
        collect = self.replace(stats, "_linux_sample", side_effect=[
            {11: 3, 22: 1}, {11: 6, 22: 2}, {11: 6.25}])
        first = self.sampler.sample(proc)
        self.assertEqual(first, {"python": empty(11), "go": empty(22)})
        first["python"]["pid"] = 100
        first["go"]["threads"] = 100
        self.clock.return_value = 10.5
        self.assertEqual(self.sampler.sample(proc), {"python": empty(11), "go": empty(22)})
        collect.assert_called_once()
        self.clock.return_value = 12
        result = self.sampler.sample(proc)
        self.assertEqual(result["python"]["cpu_pct"], 150.0)
        self.assertEqual(result["go"]["cpu_pct"], 50.0)
        proc.poll.return_value = 0
        self.clock.return_value = 12.25
        result = self.sampler.sample(proc)
        self.assertIsNone(result["go"])
        self.assertEqual(result["python"]["cpu_pct"], 100.0)
        self.assertEqual(collect.call_count, 3)

    def test_restart_same_pid_and_exit_during_sample(self):
        one, two = child(), child()
        self.replace(stats, "_linux_sample", side_effect=[
            {11: 4, 22: 7}, {11: 5, 22: 12}, {11: 1, 22: 17}])
        self.sampler.sample(one)
        self.clock.return_value = 10.5
        result = self.sampler.sample(two)
        self.assertIsNone(result["go"]["cpu_pct"])
        self.assertEqual(result["python"]["cpu_pct"], 200.0)
        self.clock.return_value = 12
        two.poll.side_effect = [None, 1]
        self.assertEqual(self.sampler.sample(two), {"python": empty(11), "go": None})

    def test_unsupported_platform(self):
        self.replace(stats.sys, "platform", "darwin")
        self.replace(stats, "_linux_sample", side_effect=AssertionError)
        self.replace(stats, "_windows_sample", side_effect=AssertionError)
        self.assertEqual(self.sampler.sample(child()), {"python": empty(11), "go": empty(22)})
        self.assertEqual(self.sampler.sample(), {"python": empty(11), "go": None})

    def test_linux_proc_and_socket_ownership(self):
        # Stat fields 14/15 are CPU ticks. comm may contain whitespace and ')'.
        def files(path, mode):
            self.assertEqual(mode, "rb")
            if path.startswith("/proc/22/"):
                raise PermissionError("private-path")
            return io.BytesIO({
                "/proc/11/stat": b"11 (private ) name) S " + b"0 " * 10 + b"120 30 900 800",
                "/proc/11/status": b"Name:\tprivate\nVmRSS:\t321 kB\nThreads:\t7\n",
                "/proc/11/net/tcp": (b"header\n0: a b 01 x x x x x 9\n1: a b 0A x x x x x 10\n"
                                     b"2: a b 01 x x x x x 12\n"),
                "/proc/11/net/tcp6": b"header\n0: a b 01 x x x x x 11\n",
            }[path])

        def fds(path):
            if path != "/proc/11/fd":
                raise PermissionError("private-fd")
            entries = MagicMock()
            entries.__enter__.return_value = [Mock(path=i) for i in range(6)]
            return entries

        self.replace(stats, "open", create=True, side_effect=files)
        self.replace(stats.os, "scandir", side_effect=fds)
        self.replace(stats.os, "readlink", side_effect=[
            "socket:[9]", "socket:[9]", "socket:[10]", "socket:[11]", "private-path", FileNotFoundError()])
        self.replace(stats.os, "sysconf", create=True, return_value=100)
        rows = {pid: empty(pid) for pid in (11, 22)}
        self.assertEqual(stats._linux_sample(rows), {11: 1.5})
        self.assertEqual(rows[11], dict(empty(11), rss_bytes=321 * 1024, threads=7, connections=2))
        self.assertEqual(rows[22], empty(22))

    def test_linux_partial_access(self):
        self.replace(stats, "open", create=True, side_effect=[
            io.BytesIO(b"truncated"), io.BytesIO(b"Threads: 4\n")])
        self.replace(stats.os, "scandir", side_effect=PermissionError("private"))
        self.assertEqual(self.sampler.sample(), {"python": dict(empty(11), threads=4), "go": None})

    def test_windows_process_handles_cpu_threads_and_tcp(self):
        self.replace(stats.sys, "platform", "win32")
        kernel, ip = Mock(), Mock()
        self.replace(ctypes, "WinDLL", create=True, side_effect=[kernel, ip])
        self.replace(ctypes, "get_last_error", create=True, return_value=18)
        kernel.OpenProcess.side_effect = lambda access, inherit, pid: pid + 100
        kernel.CreateToolhelp32Snapshot.return_value = 1234
        owners = iter([11, 99, 22, 11])

        def thread(snapshot, entry):
            self.assertEqual(snapshot, 1234)
            self.assertEqual(entry[0], 28)
            entry[3] = next(owners, 0)
            return bool(entry[3])

        def memory(handle, mem, size):
            mem._obj.working_set = handle * 1024
            return True

        def times(handle, created, exited, system, user):
            system._obj.value = 5_000_000
            user._obj.value = (handle - 100) * 10_000_000
            return True

        def table(buf, size, ordered, family, kind, reserved):
            self.assertEqual(kind, 4)
            if family == 2:
                data = b"".join(struct.pack("<6I", state, 0, 0, 0, 0, pid)
                                for state, pid in [(5, 11), (2, 11), (5, 22), (5, 33)])
                data = struct.pack("<I", 4) + data
            else:
                self.assertEqual(family, 23)
                data = struct.pack("<I48xII", 1, 5, 22)
            if buf is None or len(buf) < len(data):
                size._obj.value = len(data)
                return 122
            buf.raw = data
            return 0

        kernel.Thread32First.side_effect = kernel.Thread32Next.side_effect = thread
        kernel.K32GetProcessMemoryInfo.side_effect = memory
        kernel.GetProcessTimes.side_effect = times
        ip.GetExtendedTcpTable.side_effect = table
        rows = {pid: empty(pid) for pid in (11, 22)}
        self.assertEqual(stats._windows_sample(rows), {11: 11.5, 22: 22.5})
        self.assertEqual(rows[11], dict(empty(11), rss_bytes=111 * 1024, threads=2, connections=1))
        self.assertEqual(rows[22], dict(empty(22), rss_bytes=122 * 1024, threads=1, connections=2))
        self.assertEqual([call.args[0] for call in kernel.CloseHandle.call_args_list], [111, 122, 1234])

    def test_windows_tcp_table_growth_and_partial_failure(self):
        rows = {11: empty(11)}
        calls = []

        def table(buf, size, ordered, family, kind, reserved):
            calls.append(family)
            if family == 23:
                return 50  # IPv6 disabled
            if len(calls) <= 2:
                size._obj.value = 4 if buf is None else 28
                return 122
            buf.raw = struct.pack("<7I", 1, 5, 0, 0, 0, 0, 11)
            return 0

        stats._windows_connections(table, rows)
        self.assertEqual(calls, [2, 2, 2, 23])
        self.assertEqual(rows[11]["connections"], 1)

        def growing(buf, size, ordered, family, kind, reserved):
            size._obj.value += 24
            return 122

        rows = {11: empty(11)}
        unstable = Mock(side_effect=growing)
        stats._windows_connections(unstable, rows)
        self.assertEqual(unstable.call_count, 4)
        self.assertIsNone(rows[11]["connections"])

    def test_windows_unavailable_counters(self):
        self.replace(stats.sys, "platform", "win32")
        kernel, ip = Mock(), Mock()
        self.replace(ctypes, "WinDLL", create=True, side_effect=[kernel, ip])
        kernel.OpenProcess.return_value = None
        kernel.CreateToolhelp32Snapshot.return_value = ctypes.c_void_p(-1).value
        ip.GetExtendedTcpTable.return_value = 5
        self.assertEqual(self.sampler.sample(), {"python": empty(11), "go": None})
        kernel.CloseHandle.assert_not_called()


if __name__ == "__main__":
    unittest.main()
