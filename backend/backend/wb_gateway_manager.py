"""Panel-owned engine selection. Switch listeners, keep the Python runtime."""
import os
import threading
import time

import wb_chat_scheduling
import wb_gateway_supervisor as supervisor
import wb_gateway_stats
import wb_ledger
import wb_settings

MODES = ("python", "native")
ROUTES = list(wb_settings.GATEWAY_NATIVE_ROUTE_VALUES)
DRAIN_SECONDS = 30


def mode(engine, routes):
    if engine != "go":
        return "python"
    return "native" if routes else "python"


def configured(directory):
    data = wb_settings.load(directory)
    routes = data.get("gateway_native_routes")
    routes = [r for r in ROUTES if r in routes] if isinstance(routes, list) else []
    return dict(mode=mode(data.get("gateway_engine"), routes), routes=routes,
                fallback=data.get("gateway_fallback_python") is True)


class Manager:
    def __init__(self, proxy, args):
        self.p, self.args = proxy, args
        self.directory = proxy.ACCOUNTS_DIR
        self.lock = threading.Condition()
        self.stats = wb_gateway_stats.ProcessStats()
        self.generation = self.active = 0
        self.state = "starting"
        self.reason = ""
        self.switch = False
        self.wizard_ready = False
        self.listener = None
        self.running = "python"
        self.routes = []
        self.override = ("cli" if any(getattr(args, k, None) is not None
                                      for k in ("gateway_engine", "gateway_native_routes"))
                         else "env" if any(k in os.environ for k in
                                           ("WB_GATEWAY_ENGINE", "WB_GATEWAY_NATIVE_ROUTES"))
                         else "")
        self.started = time.monotonic()

    def binary(self):
        if os.environ.get("WB_GO_PARENT") == "1":
            return True
        binary = supervisor.locate_gateway_binary(os.path.dirname(os.path.abspath(self.p.__file__)))
        return bool(binary and os.access(binary, os.X_OK))

    def fallback(self):
        if os.environ.get("WB_GATEWAY_DEEP") == "1":
            return False
        value = os.environ.get("WB_GATEWAY_FALLBACK_PYTHON")
        if value is None:
            return configured(self.directory)["fallback"]
        return value.strip().lower() in ("1", "yes", "true", "on")

    def attach(self, listener, routes=None):
        with self.lock:
            self.listener = listener
            self.routes = list(routes or [])
            self.running = mode("python" if routes is None else "go", self.routes)
            self.started = time.monotonic()
            self.state = "running"

    def active_engine(self):
        """Report the attached listener, independent of saved and next-start settings."""
        with self.lock:
            if self.state != "running" or self.listener is None:
                return "unknown"
            if self.p._HYBRID_SUPERVISOR is not None:
                return "go"
            if self.running == "python":
                return "python"
            return "unknown"

    def enter(self, server):
        with self.lock:
            if self.state != "running" or server is not self.listener:
                return False
            self.active += 1
            return True

    def leave(self):
        with self.lock:
            self.active -= 1
            self.lock.notify_all()

    def status(self):
        with self.lock:
            sup = self.p._HYBRID_SUPERVISOR
            child = sup.proc if sup else None
            status = dict(generation=self.generation, state=self.state, reason=self.reason,
                          running=self.running, routes=list(self.routes), override=self.override,
                          uptime_s=int(time.monotonic() - self.started),
                          python_version=self.p.Handler.server_version, requests=max(0, self.active - 1))
        db = wb_ledger.store(self.p.USAGE_LOG)
        saved = configured(self.directory)
        runtime = sup.control.status() if sup else dict(ok=True, active_engine="python")
        counts = db.hybrid_counts() if db else {}
        status["go_options"] = wb_settings.go_options(self.directory)
        status["go_env"] = {k: os.getenv("WB_" + k.upper()) == "1"
                            for k in wb_settings.GO_OPTIONS if "WB_" + k.upper() in os.environ}
        status["panel_loopback_open"] = os.getenv("WB_PANEL_LOOPBACK_OPEN", "").strip().lower() in (
            "1", "on", "true", "yes")
        status["go_usage_review"] = db.go_usage_review_count() if db else None
        status.update(ok=True, saved=saved, go_available=self.binary(), sqlite=db is not None,
                      pending=(saved["mode"] != status["running"] or
                               (saved["mode"] == "native" and set(saved["routes"]) != set(status["routes"]))),
                      fallback=self.fallback(), fallback_override="WB_GATEWAY_FALLBACK_PYTHON" in os.environ,
                      runtime=runtime, ledger=counts, live=wb_chat_scheduling.live(self.p, runtime),
                      processes=self.stats.sample(child))
        if os.environ.get("WB_UPGRADE_LAUNCH") == "1":
            import wb_upgrade
            upgrade = wb_upgrade.status(self.directory, self.p.USAGE_DIR)
            if upgrade is not None:
                status["upgrade"] = upgrade
        return status

    def configure(self, payload):
        # The unified launcher owns the next engine and the ledger handoff.
        if os.environ.get("WB_UPGRADE_LAUNCH") == "1":
            return 409, "use_next_engine"
        if not isinstance(payload, dict) or set(payload) != {"mode", "apply", "fallback", "generation"}:
            return 400, "invalid_options"
        choice = payload["mode"]
        if (choice not in MODES or type(payload["apply"]) is not bool or
                type(payload["fallback"]) is not bool or type(payload["generation"]) is not int):
            return 400, "invalid_options"
        with self.lock:
            if self.override:
                return 409, "overridden"
            if self.state != "running" or payload["generation"] != self.generation:
                return 409, "stale"
            if (os.environ.get("WB_GATEWAY_DEEP") == "1" and choice == "python"
                    and self.running == "native"):
                db = wb_ledger.store(self.p.USAGE_LOG)
                if not db or db.hybrid_counts()["unresolved"]:
                    return 409, "unresolved"
            if choice != "python" and not self.binary():
                return 409, "missing_go"
            if choice == "native":
                db = wb_ledger.store(self.p.USAGE_LOG)
                if not db:
                    return 409, "requires_sqlite"
                if db.hybrid_counts()["unresolved"]:
                    return 409, "unresolved"
            routes = []
            if choice == "native":
                saved = configured(self.directory)
                # Preserve explicit per-route rollouts when editing fallback.
                routes = saved["routes"] if saved["mode"] == "native" else ROUTES
            wb_settings.save_gateway_mode(self.directory, "python" if choice == "python" else "go",
                                          routes, payload["fallback"])
            self.generation += 1
            if payload["apply"]:
                self.state = "draining"
                self.reason = ""
                threading.Thread(target=self.drain, name="gateway-switch", daemon=True).start()
            return 202 if payload["apply"] else 200, None

    def start_wizard(self):
        """Stop admission now; the POST itself must flush before we shut down."""
        with self.lock:
            if (os.environ.get("WB_UPGRADE_LAUNCH") != "1"
                    or os.environ.get("WB_UPGRADE_MODE", "python") != "python"
                    or os.environ.get("WB_UPGRADE_LOCKED") == "1"
                    or os.environ.get("WB_GO_PARENT") == "1"
                    or os.environ.get("WB_RESIDENT_WORKER") == "1"
                    or self.running != "python" or self.state != "running"
                    or self.listener is None or getattr(self.p, "_HYBRID_SUPERVISOR", None) is not None):
                return False
            self.state = "draining"
            self.reason = ""
            deadline = time.monotonic() + DRAIN_SECONDS
            try:
                threading.Thread(target=self._drain_wizard, args=(self.listener, deadline),
                                 name="wizard-drain", daemon=True).start()
            except RuntimeError:
                self.state = "running"
                return False
            return True

    def _drain_wizard(self, listener, deadline):
        with self.lock:
            self.lock.wait_for(lambda: self.active == 0 or self.state != "draining",
                               timeout=max(0, deadline - time.monotonic()))
            if self.state != "draining" or self.listener is not listener:
                return
            drained = self.active == 0
            if drained:
                self.state = "relaunching"
                self.wizard_ready = True
        if drained:
            # BaseServer.shutdown waits for serve_forever on the main thread.
            # Never hold self.lock here, or wait on the server in the POST.
            listener.shutdown()
            return
        try:
            import wb_wizard
            wb_wizard.fail(self.directory, "busy")
        finally:
            with self.lock:
                if self.state == "draining" and self.listener is listener:
                    self.state, self.reason = "running", "drain_timeout"
                    self.lock.notify_all()

    def await_exit(self):
        with self.lock:
            self.state = "stopping"
            self.wizard_ready = False
            self.switch = False
            self.lock.notify_all()
            return self.lock.wait_for(lambda: self.active == 0, timeout=DRAIN_SECONDS)

    def drain(self):
        # Stop admitting public work first. Authenticated finish/renew calls
        # still have to reach Python until the final Go response is released.
        deadline = time.monotonic() + DRAIN_SECONDS
        sup = self.p._HYBRID_SUPERVISOR
        while time.monotonic() < deadline:
            with self.lock:
                if self.state != "draining":
                    return
                if self.active:
                    self.lock.wait(.1)
                    continue
            if sup:
                try:
                    snapshot = sup.control.status()
                except Exception:
                    # A missing sample cannot establish that the child is idle.
                    snapshot = {}
                if (not snapshot.get("ok") or any(snapshot.get(k) for k in
                        ("inflight", "queued", "pending_settlements", "outbound_active"))):
                    time.sleep(.1)
                    continue
            with self.lock:
                if self.state != "draining":
                    return
                self.switch = True
                self.state = "switching"
            if sup:
                sup.shutdown()
            else:
                self.listener.shutdown()
            return
        with self.lock:
            self.state, self.reason = "running", "drain_timeout"

    def serve(self):
        # The outermost owner closes storage once, after the last listener.
        fallback = False
        try:
            while True:
                self.switch = False
                self.listener = None
                self.state = "starting"
                engine = supervisor.resolve_engine(self.args, self.directory)
                if fallback or engine == "python":
                    self.p._serve_forever_python(self.args)
                else:
                    routes = supervisor.resolve_native_routes(self.args, self.directory)
                    if not routes:
                        self.reason = "legacy_mode"
                    elif not wb_ledger.store(self.p.USAGE_LOG):
                        self.reason = "requires_sqlite"
                    elif not self.binary():
                        self.reason = "missing_go"
                    try:
                        supervisor.serve_hybrid(self.args, self.p)
                    except (SystemExit, OSError) as exc:
                        if os.environ.get("WB_GATEWAY_DEEP") == "1":
                            raise
                        # Never replay requests. A failed panel switch must not
                        # leave the operator without a management endpoint.
                        if (self.running == "python" and self.listener is not None or
                                not (self.fallback() or (self.generation and self.listener is None))):
                            raise
                        self.reason = self.reason or "go_failed"
                        self.p.log("Go unavailable (%s), returning to Python" % type(exc).__name__,
                                   level="WARN")
                        fallback = True
                        continue
                if not self.switch:
                    break
                fallback = False
        finally:
            with self.lock:
                if not self.wizard_ready:
                    self.state = "stopping"
                    self.lock.notify_all()
            supervisor._close_storage(self.p)

        # Keep exec out of the shutdown thread and out of finally: an ordinary
        # exit or a failed close must never hand off a partially closed store.
        if self.wizard_ready:
            import wb_wizard
            return wb_wizard.relaunch(self.args, self.directory, self.p.USAGE_DIR)
