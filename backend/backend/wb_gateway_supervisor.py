# -*- coding: utf-8 -*-
"""Python supervisor for the optional Go data-plane gateway (wb-gateway).

Python remains the sole launcher, PID-1/process supervisor, management plane,
and ledger authority. The default engine is 'python', which never imports or
launches wb-gateway. Only when --gateway-engine=go, WB_GATEWAY_ENGINE=go, or
settings.gateway_engine='go' is set does
serve_hybrid() start an internal loopback Handler and supervise wb-gateway on
the public host:port.
"""
import wb_layout
from contextlib import ExitStack
import json
import math
import os
import platform
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

import wb_go_outbound
import wb_ledger
import wb_settings


PROTOCOL_MAJOR = 1
PROTOCOL_MINOR = 0
DEFAULT_READY_TIMEOUT = 15.0
DEFAULT_DRAIN_TIMEOUT = 30.0


def resolve_engine(args, accounts_dir):
    """Resolve effective engine: CLI > WB_GATEWAY_ENGINE > settings.json > 'python'."""
    cli_val = getattr(args, "gateway_engine", None)
    if cli_val:
        val = str(cli_val).strip().lower()
        if val in wb_settings.GATEWAY_ENGINE_VALUES:
            return val
    env_val = (os.environ.get("WB_GATEWAY_ENGINE") or "").strip().lower()
    if env_val in wb_settings.GATEWAY_ENGINE_VALUES:
        return env_val
    if accounts_dir:
        try:
            return wb_settings.gateway_engine(accounts_dir)
        except Exception:
            pass
    return "python"


def resolve_native_routes(args, accounts_dir):
    """An explicit Go launch defaults to all routes. Empty legacy lists stay off."""
    raw = getattr(args, "gateway_native_routes", None)
    if raw is None:
        raw = os.environ.get("WB_GATEWAY_NATIVE_ROUTES")
    if raw is not None:
        items = raw.split(",") if isinstance(raw, str) else list(raw)
        names = {str(item or "").strip().lower() for item in items}
        return [r for r in wb_settings.GATEWAY_NATIVE_ROUTE_VALUES if r in names]
    routes = wb_settings.gateway_native_routes(accounts_dir) if accounts_dir else []
    explicit = getattr(args, "gateway_engine", None) or os.environ.get("WB_GATEWAY_ENGINE")
    if not routes and str(explicit).strip().lower() == "go":
        return list(wb_settings.GATEWAY_NATIVE_ROUTE_VALUES)
    return routes


def _console_child_flags():
    """CREATE_NO_WINDOW when this process has no console to share with a child.

    pythonw（看门狗 WbProxy-Autostart / 静默启动）没有控制台：控制台子进程
    wb-gateway 会被 Windows 新建一个**可见**控制台窗口（2026-12-22 实测：看门狗
    拉起后任务栏挂着一个最小化的 ConsoleWindowClass）。管道接走 stdio 挡不住
    这个窗口（实测 piped 也弹），必须显式 CREATE_NO_WINDOW。父进程有控制台时
    返回 0，子进程照旧共享该控制台——可见启动器（start-*-visible）的日志行为
    不变。与 wb_upgrade._creation_flags 同一问题的同一修法。
    """
    if os.name != "nt":
        return 0
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        k32.GetConsoleWindow.restype = ctypes.c_void_p
        if k32.GetConsoleWindow():
            return 0
        return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    except Exception:
        return 0


def locate_gateway_binary(root_dir=None):
    """Find wb-gateway executable or return '' when absent."""
    env_bin = (os.environ.get("WB_GATEWAY_BIN") or "").strip()
    if env_bin:
        return env_bin if os.path.isfile(env_bin) else ""
    base = root_dir or os.path.dirname(os.path.abspath(__file__))
    if wb_layout.SOURCE and os.path.abspath(base) == str(wb_layout.APP):
        base = str(wb_layout.ROOT)
    exe_name = "wb-gateway.exe" if os.name == "nt" else "wb-gateway"
    system = platform.system().lower()
    machine = platform.machine().lower()
    arch = {"x86_64": "amd64", "aarch64": "arm64", "armv7l": "arm"}.get(machine, machine)
    packaged = "wb-gateway-%s-%s%s" % (system, arch, ".exe" if system == "windows" else "")
    candidates = (
        os.path.join(base, "bin", packaged),
        os.path.join(base, "bin", exe_name),
        os.path.join(base, "gateway", "bin", exe_name),
        os.path.join(base, exe_name),
    )
    for path in candidates:
        if os.path.isfile(path):
            return path
    found = shutil.which(exe_name)
    return found or ""


def _preflight_public_port(host, port):
    """Fail fast if public host:port is unavailable or rejectable before spawn."""
    family = socket.AF_INET6 if ":" in host and host != "0.0.0.0" else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as probe:
        if os.name != "nt":
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind((host, int(port)))


def _close_storage(proxy):
    try:
        if proxy.USAGE_BOARD is not None:
            proxy.USAGE_BOARD.close()
    finally:
        proxy.USAGE_BOARD = None
        with proxy._USAGE_DB_LOCK:
            proxy._USAGE_UPGRADE_BYTES = 0
            try:
                if proxy.USAGE_DB is not None:
                    proxy.USAGE_DB.close()
            finally:
                proxy.USAGE_DB = wb_ledger.CURRENT = None


class HybridSupervisor(object):
    """Lifecycle controller managing internal Python server + Go child."""

    def __init__(self, args, proxy_mod, binary_path, native_routes):
        self.args = args
        self.proxy = proxy_mod
        self.binary_path = binary_path
        self.native_routes = list(native_routes)
        self.ipc_token = secrets.token_urlsafe(32)
        self.epoch = secrets.token_hex(16)
        self.internal_server = None
        self.control = None
        self.proc = None
        self._stop_event = threading.Event()
        self._finished = threading.Event()
        self._owner = None
        self._drain_timeout = DEFAULT_DRAIN_TIMEOUT
        self._signalled = False
        self._stop_lock = threading.Lock()

    def shutdown(self, timeout_sec=DEFAULT_DRAIN_TIMEOUT):
        """The serve thread owns all resources, even during partial startup."""
        with self._stop_lock:
            if not self._stop_event.is_set():
                self._drain_timeout = max(0.0, timeout_sec)
                self._stop_event.set()
            owner = self._owner
        if owner is not None and owner is not threading.current_thread():
            self._finished.wait()

    def _signal_stop(self, signum, frame):
        # Never acquire locks in a signal handler (it can interrupt Event.set).
        self._signalled = True

    def _stopping(self):
        return self._signalled or self._stop_event.is_set()

    def _drain_resident(self, peer):
        if peer.poll() is None and self._stopping():
            try:
                self.control.drain_go(self._drain_timeout)
            except Exception:
                pass

    def _pump_go_stderr(self, stream):
        """把 Go 子进程的 stderr 逐行转给 proxy.log（静默模式下没有控制台可看）。"""
        try:
            for raw in iter(stream.readline, b""):
                line = raw.decode("utf-8", "replace").rstrip()
                if line:
                    self.proxy.log("[go] %s" % line)
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    def _stop_child(self):
        proc = self.proc
        if proc is None:
            return
        ready = self.control.ready_event.is_set()
        timeout = self._drain_timeout if ready else min(2.0, self._drain_timeout)
        deadline = time.monotonic() + timeout
        if ready and proc.poll() is None:
            try:
                self.control.drain_go(timeout)
            except Exception:
                self.proxy.log("[WARN] gateway drain failed, closing child stdin", level="WARN")
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except (OSError, subprocess.TimeoutExpired):
                proc.kill()
                proc.wait(timeout=3.0)

    def _clear_internal(self):
        self.proxy._HYBRID_SUPERVISOR = None
        self.proxy._HYBRID_CONTROL = None
        self.proxy._HYBRID_IPC_TOKEN = ""

    def _publish_test_status(self, path):
        # Only the allowlisted snapshot is persisted, never raw admin JSON.
        warned = False
        while not self._stop_event.is_set():
            sampled_ns = time.perf_counter_ns()
            status = self.control.status()
            status["sampled_ns"] = sampled_ns
            # Test observers compare process generations without exporting the
            # credential or the raw control epoch.
            status["generation"] = self.proc.pid
            if self._stop_event.is_set():
                return
            try:
                tmp = tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=os.path.dirname(path), delete=False
                )
                try:
                    with tmp:
                        json.dump(status, tmp)
                    os.replace(tmp.name, path)
                except BaseException:
                    os.unlink(tmp.name)
                    raise
            except OSError:
                # Windows readers can briefly prevent replacement.
                if not warned:
                    self.proxy.log("[WARN] cannot publish gateway test status", level="WARN")
                    warned = True
            self._stop_event.wait(0.2)

    def serve(self):
        with self._stop_lock:
            self._owner = threading.current_thread()
        try:
            with ExitStack() as cleanup:
                if self._owner is threading.main_thread():
                    for sig in (signal.SIGTERM, signal.SIGINT):
                        previous = signal.signal(sig, self._signal_stop)
                        cleanup.callback(signal.signal, sig, previous)
                if not vars(self.proxy).get("_GATEWAY_MANAGER"):
                    cleanup.callback(_close_storage, self.proxy)
                try:
                    self._run(cleanup)
                finally:
                    self._stop_event.set()
                    if self.control is not None:
                        self.control.begin_drain()
        except KeyboardInterrupt:
            self.proxy.log("bye")
        finally:
            self._finished.set()

    def _run(self, cleanup):
        if self._stopping():
            return
        ready_timeout = float(os.environ.get("WB_GATEWAY_READY_TIMEOUT") or DEFAULT_READY_TIMEOUT)
        if not math.isfinite(ready_timeout) or ready_timeout <= 0:
            raise ValueError("invalid gateway ready timeout")
        proxy = self.proxy
        args = self.args
        peer = None
        if os.environ.get("WB_RESIDENT_WORKER") == "1":
            from wb_gateway_resident import Peer
            peer = Peer()
            self.epoch = peer.info["epoch"]
            self.ipc_token = peer.info["ipc_token"]
        else:
            _preflight_public_port(args.host, args.port)

        import wb_gateway_control
        self.control = wb_gateway_control.GatewayControl(
            proxy,
            epoch=self.epoch,
            ipc_token=self.ipc_token,
            native_routes=self.native_routes,
            requested_engine="go",
        )

        policy = None
        if os.environ.get("WB_GATEWAY_DEEP") == "1":
            self.control.independent = True
            if peer is None or not peer.managed:
                from wb_gateway_policy import Publisher
                policy = Publisher(self.control)
        elif self.native_routes:
            self.control.enable_native()
            cleanup.callback(self.control.native.close)

        # Start loopback-only internal HTTP server before spawning Go.
        self.internal_server = peer.server(proxy) if peer else proxy.GatewayServer(("127.0.0.1", 0), proxy.Handler)
        cleanup.callback(self._clear_internal)
        cleanup.callback(self.internal_server.server_close)
        internal_port = int(self.internal_server.server_address[1])
        internal_url = f"http://127.0.0.1:{internal_port}"

        proxy._HYBRID_IPC_TOKEN = self.ipc_token
        proxy._HYBRID_CONTROL = self.control
        proxy._HYBRID_SUPERVISOR = self

        srv_thread = threading.Thread(
            target=self.internal_server.serve_forever,
            name="hybrid-internal-http",
            daemon=True,
        )
        srv_thread.start()
        cleanup.callback(srv_thread.join)
        cleanup.callback(self.internal_server.shutdown)

        if proxy.USAGE_BOARD is None:
            proxy.USAGE_BOARD = proxy._start_usage_board()
            proxy._start_usage_warmup()
        if self._stopping():
            return

        host = f"[{args.host}]" if ":" in args.host else args.host

        bootstrap = {
            "protocol_major": PROTOCOL_MAJOR,
            "protocol_minor": PROTOCOL_MINOR,
            "epoch": self.epoch,
            "ipc_token": self.ipc_token,
            "internal_url": internal_url,
            "listen_addr": f"{host}:{int(args.port)}",
            "native_routes": self.native_routes,
            "drain_timeout_ms": int(DEFAULT_DRAIN_TIMEOUT * 1000),
            "version": wb_gateway_control.GATEWAY_VERSION,
        }
        if policy:
            bootstrap["ledger_path"] = os.path.abspath(policy.db.file)
        if peer:
            self.proc = peer
            peer.attach(self.control, wb_ledger.store(proxy.USAGE_LOG).file)
            if peer.managed:
                from wb_gateway_policy import UsageObserver
                observer = UsageObserver(self.control)
                observer.thread.start()
                cleanup.callback(observer.close)
            else:
                cleanup.callback(self._drain_resident, peer)
        else:
            cleanup.callback(self._stop_child)
            try:
                flags = _console_child_flags()
                if flags:
                    # pythonw 下 sys.stdout/sys.stderr 是 None：传 None 等于
                    # 「继承」，Windows 会给控制台子进程新建一个可见窗口（就是
                    # 看门狗拉起后任务栏那个）。改成 CREATE_NO_WINDOW + 显式
                    # 句柄：stderr 转管进 proxy.log，Go 侧错误在面板运行日志
                    # 里仍然可见；stdout 无人消费，丢弃。
                    self.proc = subprocess.Popen(
                        [self.binary_path],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        creationflags=flags,
                    )
                    threading.Thread(
                        target=self._pump_go_stderr,
                        args=(self.proc.stderr,),
                        name="go-stderr",
                        daemon=True,
                    ).start()
                else:
                    # 控制台父进程（可见启动器）：保持原样，Go 日志与 Python
                    # 日志共享同一个控制台窗口。
                    self.proc = subprocess.Popen(
                        [self.binary_path],
                        stdin=subprocess.PIPE,
                        stdout=sys.stdout,
                        stderr=sys.stderr,
                    )
                self.proc.stdin.write((json.dumps(bootstrap) + "\n").encode("utf-8"))
                self.proc.stdin.flush()
            except Exception:
                proxy.log("[ERROR] failed to launch wb-gateway", level="ERROR")
                raise SystemExit(1) from None

            deadline = time.perf_counter() + ready_timeout
            while not self._stopping():
                if self.proc.poll() is not None or not srv_thread.is_alive():
                    proxy.log("[ERROR] gateway exited before ready", level="ERROR")
                    raise SystemExit(1)
                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    proxy.log("[ERROR] gateway ready handshake timed out", level="ERROR")
                    raise SystemExit(1)
                if self.control.ready_event.wait(min(0.02, remaining)):
                    break
            else:
                return

            if self._stopping():
                return
            if self.proc.poll() is not None or not srv_thread.is_alive():
                proxy.log("[ERROR] gateway exited during ready", level="ERROR")
                raise SystemExit(1)
        if policy:
            try:
                policy.publish()
            except Exception:
                proxy.log("[ERROR] independent policy not accepted", level="ERROR")
                raise SystemExit(1) from None
            policy.thread.start()
            cleanup.callback(policy.close)
        wb_go_outbound.bind(self.control)
        cleanup.callback(wb_go_outbound.unbind, self.control)
        manager = vars(proxy).get("_GATEWAY_MANAGER")
        if manager is not None:
            manager.attach(self.internal_server, self.native_routes)
        if peer and peer.managed:
            if peer.poll() is not None:
                return
            if os.environ.get("WB_WIZARD_JOB"):
                import wb_wizard
                wb_wizard.ready(proxy.ACCOUNTS_DIR, self.control)
            print("WB_PANEL_READY=127.0.0.1:%d" % internal_port, file=sys.__stdout__, flush=True)
        status_file = os.environ.get("WB_GATEWAY_TEST_STATUS_FILE")
        if status_file:
            publisher = threading.Thread(
                target=self._publish_test_status, args=(os.path.abspath(status_file),),
                name="hybrid-test-status", daemon=True,
            )
            publisher.start()
            cleanup.callback(publisher.join, 2.0)

        if proxy.auth_required():
            _panel_keys = [k for k in proxy.configured_keys() if k.get("enabled")]
            _key_state = ("on (%d key(s) from the panel)" % len(_panel_keys)) if _panel_keys else "on (--api-key)"
        else:
            _key_state = "off"
        mode = ",".join(self.native_routes)
        proxy.log(f"listening  : http://{args.host}:{args.port}/v1  (engine: go, mode: {mode}, api key: {_key_state})")
        proxy.log(f"dashboard  : http://{args.host}:{args.port}/")

        while not self._stopping():
            if peer and peer.managed and peer.poll() is not None:
                return
            if self.proc.poll() is not None or not srv_thread.is_alive():
                proxy.log("[ERROR] gateway exited unexpectedly", level="ERROR")
                raise SystemExit(1)
            self._stop_event.wait(0.1)


def serve_hybrid(args, proxy_mod):
    """Run hybrid Go ingress + Python supervisor, or safely fall back / fail."""
    native_routes = resolve_native_routes(args, proxy_mod.ACCOUNTS_DIR)
    fallback_py = os.environ.get("WB_GATEWAY_FALLBACK_PYTHON", "").strip().lower() in ("1", "true", "yes", "on")

    if os.environ.get("WB_GATEWAY_DEEP") == "1":
        fallback_py = False
        if not native_routes or wb_ledger.store(proxy_mod.USAGE_LOG) is None:
            proxy_mod.log("[ERROR] independent gateway requires native routes and SQLite", level="ERROR")
            raise SystemExit(1)

    # Go native data plane is strictly restricted to SQLite primary ledger mode.
    if not native_routes:
        proxy_mod.log("Empty legacy Go route list: using Python. Select Go native to opt in.", level="WARN")
        return proxy_mod._serve_forever_python(args)
    if wb_ledger.store(proxy_mod.USAGE_LOG) is None:
        proxy_mod.log(
            "hybrid notice: SQLite primary ledger is not active; continuing with Python engine without silent migration",
            level="WARN",
        )
        return proxy_mod._serve_forever_python(args)

    if os.environ.get("WB_GO_PARENT") == "1":
        return HybridSupervisor(args, proxy_mod, None, native_routes).serve()
    binary = locate_gateway_binary(os.path.dirname(os.path.abspath(proxy_mod.__file__)))
    if not binary:
        msg = "wb-gateway binary not found (build tools/wb-gateway or set WB_GATEWAY_BIN)"
        if fallback_py:
            proxy_mod.log(f"[WARN] {msg}; falling back to Python engine", level="WARN")
            return proxy_mod._serve_forever_python(args)
        if not vars(proxy_mod).get("_GATEWAY_MANAGER"):
            _close_storage(proxy_mod)
        print(f"\n  [ERROR] {msg}\n  Fix: build wb-gateway or set --gateway-engine python / WB_GATEWAY_ENGINE=python\n")
        raise SystemExit(1)

    sup = HybridSupervisor(args, proxy_mod, binary, native_routes)
    return sup.serve()
