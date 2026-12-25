"""Optional foreground watchdog. Management workers can exit without taking Go down.

Only the watchdog owns Go's stdin and the permanent loopback listener.
No IPC secrets are passed in the environment, arguments or configuration.
"""
import wb_layout
import argparse
import base64
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time

from wb_gateway_supervisor import _console_child_flags, locate_gateway_binary

ROOT = Path(__file__).resolve().parent


def send(proc, data):
    proc.stdin.write(json.dumps(data).encode() + b"\n")
    proc.stdin.flush()


class Peer:
    """A handle to a sibling without authority to terminate it."""
    def __init__(self):
        self.info = json.loads(sys.stdin.buffer.readline(65536))
        self.pid = self.info["pid"]
        self.managed = os.environ.get("WB_GO_PARENT") == "1"
        if self.managed:
            from wb_gateway_control import GATEWAY_VERSION, _admin_port
            _admin_port(self.info.get("admin"))
            if ("socket" in self.info or self.info.get("version") != GATEWAY_VERSION
                    or type(self.pid) is not int or self.pid <= 0
                    or any(not isinstance(v, str) or not v.isascii() or not v.isprintable()
                           or not v.strip() or v != v.strip()
                           for v in (self.info.get("ipc_token"), self.info.get("epoch")))):
                raise ValueError("invalid Go parent handshake")
        self.lost = threading.Event()
        threading.Thread(target=self.watch, daemon=True).start()

    def watch(self):
        try:
            sys.stdin.buffer.read(1)
        finally:
            self.lost.set()

    def poll(self):
        return 1 if self.lost.is_set() else None

    def server(self, proxy):
        if self.managed:
            server = proxy.GatewayServer(("127.0.0.1", 0), proxy.Handler)
            # Keep checking even on a keep-alive connection during teardown.
            server.managed_panel = True
            return server
        spec = self.info["socket"]
        sock = socket.fromshare(base64.b64decode(spec)) if os.name == "nt" else socket.socket(fileno=spec)
        addr = sock.getsockname()
        if addr[0] != "127.0.0.1":
            sock.close()
            raise ValueError("nonlocal IPC")
        srv = proxy.GatewayServer(addr, proxy.Handler, bind_and_activate=False)
        srv.socket.close()
        srv.socket = sock
        srv.server_name, srv.server_port = addr
        return srv

    def attach(self, control, ledger):
        b = self.info
        if not os.path.samefile(ledger, b["ledger_path"]):
            raise RuntimeError("ledger path mismatch")
        control.managed_panel = self.managed
        control.go_version = b["version"]
        control.go_admin_url = b["admin"]
        control.ready_event.set()
        status = control._admin("/status", 3)
        if (status.get("independent") is not True or status.get("version") != control.go_version
                or self.managed and status.get("managed_panel") is not True):
            raise RuntimeError("resident version mismatch")
        if self.managed:
            # Resident workers attach via stdin bootstrap, not the /ready RPC.
            # Warm the uTLS bridge now so Go node-mode refresh has its endpoint.
            def _warm_bridge():
                try:
                    import wb_upstream_pool
                    wb_upstream_pool.warm_tls_bridge_for_go()
                except Exception:
                    pass
            threading.Thread(target=_warm_bridge, name="go-tls-bridge-warm", daemon=True).start()


def spawn_worker(args, sock, peer):
    env = dict(os.environ, WB_GATEWAY_ENGINE="go", WB_GATEWAY_DEEP="1",
               WB_GATEWAY_NATIVE_ROUTES="chat,responses,messages", WB_RESIDENT_WORKER="1")
    opts = {} if os.name == "nt" else {"pass_fds": (sock.fileno(),)}
    proc = subprocess.Popen([sys.executable, "-X", "utf8", "-u", str(ROOT / "wb_proxy.py"),
                             "--host", args.host, "--port", str(args.port),
                             "--accounts-dir", str(args.accounts_dir), "--usage-dir", str(args.usage_dir)] + (["--lan"] if args.host=="0.0.0.0" else []),
                            cwd=ROOT, env=env, stdin=subprocess.PIPE, **opts)
    try:
        shared = (base64.b64encode(sock.share(proc.pid)).decode() if os.name == "nt" else sock.fileno())
        send(proc, dict(peer, socket=shared))
    except BaseException:
        finish(proc)
        raise
    return proc


def finish(proc):
    if proc is None:
        return
    try:
        proc.stdin.close()
    except OSError:
        pass
    try:
        proc.wait(timeout=36)
    except subprocess.TimeoutExpired:
        proc.terminate()
        proc.wait(timeout=8)


def cycle(args, binary, stopping):
    import wb_gateway_control as control
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(128)
        go = worker = None
        try:
            go = subprocess.Popen([binary], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE,
                                  creationflags=_console_child_flags())
            boot = dict(protocol_major=1, protocol_minor=0, epoch=secrets.token_hex(16),
                        ipc_token=secrets.token_urlsafe(32), version=control.GATEWAY_VERSION,
                        ledger_path=str(args.usage_dir / "ledger.sqlite3"), resident=True,
                        internal_url="http://127.0.0.1:%d" % listener.getsockname()[1],
                        listen_addr=f"{args.host}:{args.port}", drain_timeout_ms=30000,
                        native_routes=["chat", "responses", "messages"])
            send(go, boot)
            # The child binds its admin socket before the management worker starts.
            line = go.stdout.readline(4096)
            if not line:
                raise RuntimeError("resident gateway failed to bind")
            admin = json.loads(line)["admin"]
            peer = dict(boot, admin=admin, pid=go.pid)
            retry = 0
            started = 0
            while not stopping.wait(.1):
                if go.poll() is not None:
                    return go.returncode != 0
                if worker is not None and worker.poll() is None:
                    continue
                if worker is not None:
                    worker.stdin.close()
                    if worker.returncode == 0:
                        return False
                    retry = 1 if time.monotonic() - started > 60 else retry + 1
                    if retry > 5:
                        raise RuntimeError("management restart limit")
                    if stopping.wait(min(2 ** (retry - 1), 8)):
                        return False
                started = time.monotonic()
                worker = spawn_worker(args, listener, peer)
            return False
        finally:
            finish(go)
            if go:
                go.stdout.close()
            finish(worker)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", choices=["127.0.0.1", "0.0.0.0"], default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8799)
    parser.add_argument("--accounts-dir", type=Path, default=wb_layout.DATA / "accounts")
    parser.add_argument("--usage-dir", type=Path, default=wb_layout.DATA / "usage")
    args = parser.parse_args()
    args.accounts_dir, args.usage_dir = args.accounts_dir.resolve(), args.usage_dir.resolve()
    binary = locate_gateway_binary(str(ROOT))
    if not binary or not (args.usage_dir / "ledger.sqlite3").is_file() or not (args.accounts_dir / "settings.json").is_file():
        parser.error("requires a Go binary, settings and initialized SQLite ledger")
    if not 0 < args.port <= 65535:
        parser.error("invalid port")
    import wb_data_backup
    data = wb_data_backup.roots(str(args.accounts_dir), str(args.usage_dir))
    if wb_data_backup.status(data).get("phase") in ("pending", "applying"):
        parser.error("pending restore: start wb_proxy.py once with the same data directories before resident mode")
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    for attempt in range(4):
        if not cycle(args, binary, stop) or stop.wait(1 + attempt):
            return
    raise SystemExit("gateway restart limit")


if __name__ == "__main__":
    main()
