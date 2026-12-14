# -*- coding: utf-8 -*-
"""Shared isolated harness helpers for M0-M3 hybrid matrix, faults, and benchmarks."""
import ctypes
from ctypes import wintypes
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple
import urllib.error
import urllib.request


HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
BACKEND = os.path.join(ROOT, "backend")
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)


def app_dir(checkout: str) -> str:
    """Accept both current source trees and flat historical baselines."""
    backend = os.path.join(checkout, "backend")
    return backend if os.path.isfile(os.path.join(backend, "wb_proxy.py")) else checkout


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def find_go_exe() -> Optional[str]:
    for cand in (
        shutil.which("go"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Go", "bin", "go.exe"),
        r"C:\Program Files\Go\bin\go.exe",
    ):
        if cand and os.path.isfile(cand):
            return cand
    return None


def gateway_binary_path() -> str:
    name = "wb-gateway.exe" if os.name == "nt" else "wb-gateway"
    return os.path.join(ROOT, "bin", name)


def build_synthetic_env(
    base_dir: str,
    upstream_url: str,
    *,
    api_key: str = "wb-test-key-01",
    concurrency_limit: int = 0,
    daily_token_limit: int = 0,
    enable_messages: bool = True,
    gateway_engine: str = "python",
    native_routes: Optional[List[str]] = None,
    body_timeout: float = 30.0,
    extra_settings: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str, Dict[str, str]]:
    """Create isolated accounts/usage dirs with synthetic CN accounts & settings."""
    acc_dir = os.path.join(base_dir, "accounts")
    usage_dir = os.path.join(base_dir, "usage")
    os.makedirs(acc_dir, exist_ok=True)
    os.makedirs(usage_dir, exist_ok=True)

    exp = int(time.time()) + 30 * 86400
    for idx in (1, 2):
        uid = f"mock-cn-acct-{idx}"
        acct_data = {
            "uid": uid,
            "nickname": f"MockAcct{idx}",
            "realm": "cn",
            "domain": "copilot.tencent.com",
            "product": "workbuddy",
            "accessToken": f"mock-at-{idx}",
            "refreshToken": f"mock-rt-{idx}",
            "expiresAt": exp,
            "enabled": True,
            "tasksEnabled": False,
            "credits": 500.0,
        }
        with open(os.path.join(acc_dir, f"{uid}.json"), "w", encoding="utf-8") as fh:
            json.dump(acct_data, fh, ensure_ascii=False, indent=2)

    key_entry = {
        "id": "k_test_1",
        "name": "hybrid-test-key",
        "key": api_key,
        "enabled": True,
        "realm": "cn",
        "concurrency_limit": concurrency_limit,
        "daily_token_limit": daily_token_limit,
    }
    settings = {
        "api_keys": [key_entry],
        "scheduler_enabled": False,
        "daily_activity": False,
        "update_check_enabled": False,
        "credits_refresh_hours": 0,
        "pricing_enabled": False,
        "gateway_engine": gateway_engine,
        "gateway_native_routes": list(native_routes or []),
        "upstream": {
            "header_timeout_seconds": 15.0,
            "idle_timeout_seconds": body_timeout,
            "body_timeout_seconds": body_timeout,
        },
        "usage_storage": "sqlite",
    }
    if extra_settings:
        settings.update(extra_settings)
    with open(os.path.join(acc_dir, "settings.json"), "w", encoding="utf-8") as fh:
        json.dump(settings, fh, ensure_ascii=False, indent=2)

    # Pre-initialize SQLite primary ledger cleanly via wb_ledger
    import wb_ledger
    wb_ledger.convert(usage_dir, accounts=acc_dir)

    # Keep host toolchain settings, never inherit gateway credentials, real
    # upstream overrides, external proxies or production storage locations.
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("WB_", "WORKBUDDY_"))
           and k.upper() not in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "PYTHONPATH")}
    # credits_refresh_hours=0 stops periodic refresh only. The independent
    # startup sweep otherwise contacts billing at t+20s and a 401 retires both
    # synthetic accounts even while the chat mock is returning valid SSE.
    env.pop("API_KEY", None)
    env.update(NO_PROXY="127.0.0.1,localhost", WB_PROXY_CATALOG_REMOTE="off",
               WB_CREDITS_WARM_START="0", PYTHONDONTWRITEBYTECODE="1",
               HOME=base_dir, USERPROFILE=base_dir, APPDATA=base_dir, LOCALAPPDATA=base_dir,
               ACCOUNTS_DIR=acc_dir, WB_PROXY_USAGE_DIR=usage_dir,
               WB_PROXY_CATALOG_DIR=os.path.join(base_dir, "catalog"),
               WB_MEDIA_DIR=os.path.join(base_dir, "media"),
               WB_SUBBRIDGE_DATA_DIR=os.path.join(base_dir, "bridge"))
    env["WB_CN_CHAT_UPSTREAM"] = upstream_url
    env["WB_USAGE_WARMUP"] = "0"
    env["WB_MAX_CONCURRENT_CHAT"] = str(env.get("WB_MAX_CONCURRENT_CHAT", "128"))
    if enable_messages:
        env["WB_ENABLE_ANTHROPIC_MESSAGES"] = "1"
    env["WB_GATEWAY_ENGINE"] = gateway_engine
    if native_routes:
        env["WB_GATEWAY_NATIVE_ROUTES"] = ",".join(native_routes)
    return acc_dir, usage_dir, env


class GatewayProcess:
    """Spawn and cleanly terminate an isolated wb_proxy.py instance."""

    def __init__(
        self,
        acc_dir: str,
        usage_dir: str,
        env: Dict[str, str],
        *,
        host: str = "127.0.0.1",
        port: Optional[int] = None,
        api_key: Optional[str] = "wb-test-key-01",
        extra_args: Optional[List[str]] = None,
        log_path: Optional[str] = None,
        repo_dir: str = ROOT,
    ):
        self.acc_dir = acc_dir
        self.usage_dir = usage_dir
        self.env = dict(env)
        self.host = host
        self.port = port or free_port()
        self.api_key = api_key
        self.extra_args = list(extra_args or [])
        self.log_path = log_path
        directory = app_dir(repo_dir) if repo_dir else None
        if not directory or not os.path.isfile(os.path.join(directory, "wb_proxy.py")):
            raise ValueError("a valid gateway checkout is required (use --baseline-dir for baseline)")
        self.repo_dir = os.path.abspath(directory)
        self.status_path = os.path.join(usage_dir, "hybrid-test-status.json")
        if env.get("WB_GATEWAY_ENGINE") == "go":
            self.env["WB_GATEWAY_TEST_STATUS_FILE"] = self.status_path
        self.proc: Optional[subprocess.Popen] = None
        self._log_fh = None
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def hybrid_status(self, timeout=3.0):
        """Require a fresh supervisor snapshot, not just the requested mode."""
        if self.env.get("WB_GATEWAY_ENGINE") != "go":
            return {"active_engine": "python", "hits": {}}
        start = time.perf_counter_ns()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                with open(self.status_path, encoding="utf8") as f:
                    status = json.load(f)
                if (status.get("active_engine") == "go" and status.get("sampled_ns", 0) >= start
                        and status.get("generation")):
                    return status
            except (OSError, ValueError):
                pass
            time.sleep(0.05)
        raise RuntimeError("no fresh Go runtime status, cannot prove the selected path")

    def start(self, timeout: float = 20.0):
        cmd = [
            sys.executable, "-X", "utf8",
            os.path.join(self.repo_dir, "wb_proxy.py"),
            "--host", self.host,
            "--port", str(self.port),
            "--accounts-dir", self.acc_dir,
            "--usage-dir", self.usage_dir,
        ]
        if self.api_key:
            cmd.extend(["--api-key", self.api_key])
        cmd.extend(self.extra_args)

        if self.log_path:
            os.makedirs(os.path.dirname(self.log_path), exist_ok=True)
            self._log_fh = open(self.log_path, "wb")
            out_target = self._log_fh
        else:
            out_target = subprocess.DEVNULL

        self.proc = subprocess.Popen(
            cmd,
            cwd=self.repo_dir,
            env=self.env,
            stdout=out_target,
            stderr=subprocess.STDOUT,
        )
        deadline = time.monotonic() + timeout
        last_err = None
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"gateway exited early with code {self.proc.returncode}")
            try:
                req = urllib.request.Request(self.base_url + "/health", method="GET")
                with self._opener.open(req, timeout=1.5) as resp:
                    if resp.status == 200:
                        return json.loads(resp.read().decode("utf-8"))
            except Exception as exc:
                last_err = exc
            time.sleep(0.1)
        raise TimeoutError(f"gateway did not become ready within {timeout}s ({last_err})")

    def stop(self, timeout: float = 10.0):
        if self.proc is None:
            return
        try:
            if self.proc.poll() is None:
                # Prefer graceful /shutdown if panel password is default admin
                try:
                    token = self._panel_login()
                    if token:
                        req = urllib.request.Request(
                            self.base_url + "/shutdown",
                            data=b"{}",
                            headers={"Content-Type": "application/json", "X-Panel-Token": token},
                            method="POST",
                        )
                        self._opener.open(req, timeout=3.0).read()
                except Exception:
                    pass
                deadline = time.monotonic() + min(timeout, 5.0)
                while self.proc.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                if self.proc.poll() is None:
                    self.proc.terminate()
                    try:
                        self.proc.wait(timeout=timeout)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
                        self.proc.wait(timeout=5.0)
        finally:
            if self._log_fh is not None:
                try:
                    self._log_fh.close()
                except Exception:
                    pass
                self._log_fh = None

    def _panel_login(self) -> str:
        req = urllib.request.Request(
            self.base_url + "/panel/login",
            data=json.dumps({"password": "admin"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self._opener.open(req, timeout=2.0) as resp:
            return json.loads(resp.read().decode("utf-8")).get("token", "")

    def __enter__(self):
        try:
            self.start()
        except BaseException:
            self.stop()
            raise
        return self

    def __exit__(self, *_exc):
        self.stop()


# ---------------------------------------------------------------------------
# Process-tree RSS & CPU sampler (pure stdlib)
# ---------------------------------------------------------------------------

if os.name == "nt":
    class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    class _PROCESSENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _psapi = ctypes.WinDLL("psapi", use_last_error=True)
    _k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _k32.OpenProcess.restype = wintypes.HANDLE
    for _fn in (_k32.Process32FirstW, _k32.Process32NextW, _k32.CloseHandle,
                _psapi.GetProcessMemoryInfo, _k32.GetProcessTimes, _k32.GetProcessHandleCount):
        _fn.argtypes = [wintypes.HANDLE] + {
            "Process32FirstW": [ctypes.c_void_p], "Process32NextW": [ctypes.c_void_p],
            "CloseHandle": [], "GetProcessMemoryInfo": [ctypes.c_void_p, wintypes.DWORD],
            "GetProcessTimes": [ctypes.c_void_p] * 4, "GetProcessHandleCount": [ctypes.c_void_p]
        }[_fn.__name__]
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _PROCESS_VM_READ = 0x0010
    _TH32CS_SNAPPROCESS = 0x00000002

    def _descendant_pids_win(root_pid: int) -> List[int]:
        snap = _k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
        if snap == wintypes.HANDLE(-1).value:
            return [root_pid]
        children: Dict[int, List[int]] = {}
        try:
            pe = _PROCESSENTRY32()
            pe.dwSize = ctypes.sizeof(_PROCESSENTRY32)
            if _k32.Process32FirstW(snap, ctypes.byref(pe)):
                while True:
                    children.setdefault(pe.th32ParentProcessID, []).append(pe.th32ProcessID)
                    if not _k32.Process32NextW(snap, ctypes.byref(pe)):
                        break
        finally:
            _k32.CloseHandle(snap)
        out = [root_pid]
        queue = [root_pid]
        seen = {root_pid}
        while queue:
            cur = queue.pop(0)
            for nxt in children.get(cur, ()):
                if nxt not in seen:
                    seen.add(nxt)
                    out.append(nxt)
                    queue.append(nxt)
        return out

    def sample_process_tree(root_pid: int) -> Dict[str, Any]:
        pids = _descendant_pids_win(root_pid)
        rss_bytes = 0
        cpu_seconds = 0.0
        handles = 0
        for pid in pids:
            h = _k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION | _PROCESS_VM_READ, False, pid)
            if not h:
                h = _k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not h:
                continue
            try:
                pmc = _PROCESS_MEMORY_COUNTERS()
                pmc.cb = ctypes.sizeof(pmc)
                if _psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
                    rss_bytes += int(pmc.WorkingSetSize)
                ft_c, ft_e, ft_k, ft_u = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
                if _k32.GetProcessTimes(h, ctypes.byref(ft_c), ctypes.byref(ft_e), ctypes.byref(ft_k), ctypes.byref(ft_u)):
                    k_100ns = (ft_k.dwHighDateTime << 32) | ft_k.dwLowDateTime
                    u_100ns = (ft_u.dwHighDateTime << 32) | ft_u.dwLowDateTime
                    cpu_seconds += (k_100ns + u_100ns) / 10_000_000.0
                hc = wintypes.DWORD()
                if _k32.GetProcessHandleCount(h, ctypes.byref(hc)):
                    handles += int(hc.value)
            finally:
                _k32.CloseHandle(h)
        return {
            "pids": pids,
            "proc_count": len(pids),
            "rss_bytes": rss_bytes,
            "cpu_seconds": cpu_seconds,
            "handles": handles,
        }
else:
    def sample_process_tree(root_pid: int) -> Dict[str, Any]:
        # POSIX /proc fallback
        if not os.path.isdir("/proc/self/task"):
            raise RuntimeError("Install psutil for full process-tree telemetry on this platform")
        pids = [root_pid]
        for parent in pids:
            try:
                for tid in os.listdir(f"/proc/{parent}/task"):
                    with open(f"/proc/{parent}/task/{tid}/children") as fh:
                        pids.extend(int(c) for c in fh.read().split() if int(c) not in pids)
            except OSError:
                continue
        rss_bytes = 0
        cpu_seconds = 0.0
        for pid in pids:
            try:
                with open(f"/proc/{pid}/status", "r", encoding="utf-8") as fh:
                    for line in fh:
                        if line.startswith("VmRSS:"):
                            rss_bytes += int(line.split()[1]) * 1024
                with open(f"/proc/{pid}/stat", "r", encoding="utf-8") as fh:
                    parts = fh.read().split()
                    ticks = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
                    cpu_seconds += (int(parts[13]) + int(parts[14])) / float(ticks)
            except Exception:
                pass
        return {"pids": pids, "proc_count": len(pids), "rss_bytes": rss_bytes, "cpu_seconds": cpu_seconds, "handles": 0}

# Optional in development only. Include all child processes on macOS too.
try:
    import psutil
except ImportError:
    pass
else:
    def sample_process_tree(root_pid: int) -> Dict[str, Any]:
        root = psutil.Process(root_pid)
        data = dict(pids=[], rss_bytes=0, cpu_seconds=0.0, handles=0, threads=0)
        for proc in [root] + root.children(recursive=True):
            try:
                with proc.oneshot():
                    rss = proc.memory_info().rss
                    cpu = proc.cpu_times()
                    handles = proc.num_handles() if os.name == "nt" else proc.num_fds()
                    threads = proc.num_threads()
            except psutil.NoSuchProcess:
                continue
            data["pids"].append(proc.pid)
            data["rss_bytes"] += rss
            data["cpu_seconds"] += cpu.user + cpu.system
            data["handles"] += handles
            data["threads"] += threads
        data["proc_count"] = len(data["pids"])
        return data
