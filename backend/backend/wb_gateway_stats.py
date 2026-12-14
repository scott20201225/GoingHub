"""Local, numeric-only process telemetry for the Python supervisor and its Go child.

Connections count established TCP endpoints (IPv4 and IPv6), not listeners.
CPU is a percentage of one core and needs two successful samples.
"""
import os
import sys
import threading
import time


def _empty(pid):
    return dict(pid=pid, rss_bytes=None, cpu_pct=None, threads=None, connections=None)


def _linux_connections(root):
    # /proc/<pid>/net is namespace-wide. Match only this process's socket
    # inodes, including sockets shared by multiple file descriptors just once.
    sockets = set()
    with os.scandir(root + "/fd") as entries:
        for entry in entries:
            try:
                target = os.readlink(entry.path)
            except FileNotFoundError:  # fd closed while enumerating
                continue
            if target.startswith("socket:[") and target.endswith("]"):
                sockets.add(target[8:-1])
    if not sockets:
        return 0
    established = set()
    for table in ("tcp", "tcp6"):
        try:
            with open(root + "/net/" + table, "rb") as fh:
                next(fh, None)
                for line in fh:
                    fields = line.split()
                    if fields[3] == b"01":
                        inode = fields[9].decode("ascii")
                        if inode in sockets:
                            established.add(inode)
        except FileNotFoundError:
            if table != "tcp6":  # IPv6 may be disabled
                raise
    return len(established)


def _linux_sample(rows):
    cpu = {}
    for pid, row in rows.items():
        root = f"/proc/{pid}"
        try:
            with open(root + "/stat", "rb") as fh:
                # The parenthesized comm field can contain spaces and ')'.
                fields = fh.read().rsplit(b")", 1)[1].split()
            ticks = os.sysconf("SC_CLK_TCK")
            if ticks > 0:
                cpu[pid] = (int(fields[11]) + int(fields[12])) / ticks
        except (OSError, ValueError, IndexError):
            pass
        try:
            with open(root + "/status", "rb") as fh:
                for line in fh:
                    if line.startswith(b"VmRSS:"):
                        row["rss_bytes"] = int(line.split()[1]) * 1024
                    elif line.startswith(b"Threads:"):
                        row["threads"] = int(line.split()[1])
        except (OSError, ValueError, IndexError):
            pass
        try:
            row["connections"] = _linux_connections(root)
        except (OSError, ValueError, IndexError):
            pass
    return cpu


def _windows_threads(kernel, rows):
    import ctypes as c

    # THREADENTRY32 contains seven 32-bit fields, with owner PID at index 3.
    entry = (c.c_uint32 * 7)()
    entry[0] = c.sizeof(entry)
    snapshot = kernel.CreateToolhelp32Snapshot(4, 0)  # TH32CS_SNAPTHREAD
    if snapshot in (None, c.c_void_p(-1).value):
        return
    counts = dict.fromkeys(rows, 0)
    try:
        more = kernel.Thread32First(snapshot, entry)
        while more:
            if entry[3] in counts:
                counts[entry[3]] += 1
            entry[0] = c.sizeof(entry)
            more = kernel.Thread32Next(snapshot, entry)
        if c.get_last_error() == 18:  # ERROR_NO_MORE_FILES
            for pid, count in counts.items():
                rows[pid]["threads"] = count or None
    finally:
        kernel.CloseHandle(snapshot)


def _windows_connections(get_table, rows):
    import ctypes as c
    import struct

    counts = dict.fromkeys(rows, 0)
    # TCP_TABLE_OWNER_PID_CONNECTIONS. Each table starts with a DWORD count.
    # IPv4 and IPv6 have different row sizes and state offsets.
    for family, stride, state_offset in ((2, 24, 0), (23, 56, 48)):
        size = c.c_uint32()
        buf = None
        for _ in range(4):  # table size can grow between calls
            rc = get_table(buf, c.byref(size), False, family, 4, 0)
            if rc == 0:
                break
            if family == 23 and rc == 50:  # ERROR_NOT_SUPPORTED
                break
            if rc != 122 or size.value < 4:  # ERROR_INSUFFICIENT_BUFFER
                return
            buf = c.create_string_buffer(size.value)
        else:
            return
        if rc == 50:
            continue
        if buf is None or len(buf) < 4:
            return
        n = struct.unpack_from("<I", buf)[0]
        if 4 + n * stride > len(buf):
            return
        for offset in range(4, 4 + n * stride, stride):
            pid = struct.unpack_from("<I", buf, offset + stride - 4)[0]
            if pid in counts and struct.unpack_from("<I", buf, offset + state_offset)[0] == 5:
                counts[pid] += 1  # MIB_TCP_STATE_ESTAB
    for pid, count in counts.items():
        rows[pid]["connections"] = count


def _windows_sample(rows):
    import ctypes as c

    class MemoryCounters(c.Structure):
        # PROCESS_MEMORY_COUNTERS: two DWORDs followed by eight SIZE_Ts.
        _fields_ = [("size", c.c_uint32), ("faults", c.c_uint32),
                    ("peak", c.c_size_t), ("working_set", c.c_size_t),
                    ("other", c.c_size_t * 6)]

    kernel = c.WinDLL("kernel32", use_last_error=True)
    handle, dword, ptr = c.c_void_p, c.c_uint32, c.c_void_p
    kernel.OpenProcess.argtypes = [dword, c.c_int, dword]
    kernel.OpenProcess.restype = handle
    kernel.CloseHandle.argtypes = [handle]
    kernel.GetProcessTimes.argtypes = [handle, ptr, ptr, ptr, ptr]
    kernel.K32GetProcessMemoryInfo.argtypes = [handle, ptr, dword]
    cpu = {}
    for pid, row in rows.items():
        h = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            continue
        try:
            mem = MemoryCounters()
            mem.size = c.sizeof(mem)
            if kernel.K32GetProcessMemoryInfo(h, c.byref(mem), mem.size):
                row["rss_bytes"] = mem.working_set
            created, exited, system, user = (c.c_uint64() for _ in range(4))
            if kernel.GetProcessTimes(h, c.byref(created), c.byref(exited),
                                      c.byref(system), c.byref(user)):
                cpu[pid] = (system.value + user.value) / 10_000_000
        finally:
            kernel.CloseHandle(h)

    kernel.CreateToolhelp32Snapshot.argtypes = [dword, dword]
    kernel.CreateToolhelp32Snapshot.restype = handle
    kernel.Thread32First.argtypes = kernel.Thread32Next.argtypes = [handle, ptr]
    _windows_threads(kernel, rows)
    try:
        get_table = c.WinDLL("iphlpapi").GetExtendedTcpTable
        get_table.argtypes = [ptr, ptr, c.c_int, dword, c.c_int, dword]
        _windows_connections(get_table, rows)
    except (OSError, AttributeError):
        pass
    return cpu


class ProcessStats:
    """Thread-safe sampler. Pass the supervisor's Popen, never an arbitrary PID."""

    def __init__(self):
        self._lock = threading.Lock()
        self._previous = {}
        self._cache = None

    def sample(self, child=None):
        with self._lock:
            pid = os.getpid()
            go = child.pid if child is not None and child.poll() is None else None
            identity = (pid, go, id(child) if go is not None else None)
            now = time.monotonic()
            if self._cache is not None:
                key, sampled, cached = self._cache
                if key == identity and 0 <= now - sampled < 1:
                    return self._result(cached, pid, go)

            rows = {pid: _empty(pid)}
            if go is not None:
                rows[go] = _empty(go)
            cpu = {}
            try:
                if sys.platform == "linux":
                    cpu = _linux_sample(rows)
                elif sys.platform == "win32":
                    cpu = _windows_sample(rows)
            except (OSError, AttributeError, ImportError):
                pass  # Restricted OS APIs must not take down the dashboard.

            if go is not None and child.poll() is not None:
                rows.pop(go)
                go = None
                identity = (pid, None, None)
            current = {}
            for target, row in rows.items():
                if target not in cpu:
                    continue
                key = (target, None if target == pid else identity[2])
                previous = self._previous.get(key)
                if previous is not None:
                    elapsed, used = now - previous[0], cpu[target] - previous[1]
                    if elapsed > 0 and used >= 0:
                        row["cpu_pct"] = round(100.0 * used / elapsed, 2)
                current[key] = (now, cpu[target])
            self._previous = current
            self._cache = (identity, now, rows)
            return self._result(rows, pid, go)

    @staticmethod
    def _result(rows, pid, go):
        return {"python": rows[pid].copy(), "go": rows[go].copy() if go is not None else None}
