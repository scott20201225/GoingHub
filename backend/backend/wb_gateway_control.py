# -*- coding: utf-8 -*-
"""Authenticated control RPC and direct, loopback-only Go admin client."""
import os
import hmac
import http.client
import json
import re
import threading
import time


GATEWAY_VERSION = "2.8.5"
PROTOCOL_MAJOR = 1
PROTOCOL_MINOR = 0
_BUCKETS = ("delegate", "native", "rejected")
_ROUTES = ("chat", "responses", "messages", "other")
_ADMIN = re.compile(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})")


def _admin_port(url):
    match = _ADMIN.fullmatch(url) if isinstance(url, str) else None
    if not match or int(match[1]) > 65535:
        raise ValueError("invalid gateway admin URL")
    return int(match[1])


def _header_matches(headers, name, expected):
    values = headers.get_all(name, []) if hasattr(headers, "get_all") else [headers.get(name)]
    return (bool(expected) and len(values) == 1 and isinstance(values[0], str)
            and values[0].isascii() and hmac.compare_digest(values[0], expected))


def _count(value):
    if type(value) is not int or not 0 <= value < 2**64:
        raise ValueError("invalid gateway counter")
    return value


_COUNTERS = ("deep_chat_active", "deep_chat_limit", "deep_queued", "deep_active", "deep_settled", "outbound_active", "outbound_calls", "outbound_errors", "inflight", "in_flight", "queued", "native_attempts", "settlement_failures",
             "goroutines", "connections_new", "connections_reused", "ipc_calls",
             "ipc_errors", "ipc_latency_ms", "ipc_latency_max_ms")
_LABELS = {
    "fallback_reasons": ("route_disabled", "other_route", "request_shape", "unsupported_route",
                         "content_type", "headers", "invalid_json", "request_id",
                         "frame_limit", "python_delegate"),
    "transport_errors": ("delegate_cancelled", "delegate_dial", "delegate_io", "delegate_eof",
                         "delegate_timeout", "queue_read", "queue_full", "queue_timeout",
                         "queue_drain", "queue_cancelled", "client_write", "native_cancelled",
                         "native_transport_error", "native_http_error", "native_unexpected_status",
                         "native_invalid_plan", "native_header_timeout", "native_idle_timeout",
                         "native_body_timeout", "native_stream_error", "native_lease_expired"),
}


def _metrics(data):
    # Never expose arbitrary control-plane keys or diagnostic strings.
    out = {k: _count(data[k]) for k in _COUNTERS if k in data}
    import wb_settings
    for key in wb_settings.GO_OPTIONS:
        if type(data.get(key)) is bool:
            out[key] = data[key]
    for name, allowed in _LABELS.items():
        raw = data.get(name, {})
        if not isinstance(raw, dict):
            raise ValueError("invalid gateway counters")
        out[name] = {k: _count(raw[k]) for k in allowed if k in raw}
    return out


def _hits(raw):
    if not isinstance(raw, dict):
        raise ValueError("missing gateway hits")
    result = {}
    for bucket in _BUCKETS:
        counts = raw.get(bucket)
        if not isinstance(counts, dict):
            raise ValueError("invalid gateway hits")
        result[bucket] = {route: _count(counts.get(route)) for route in _ROUTES}
    return result


class GatewayControl:
    """Single-authority control plane for the hybrid Go/Python gateway."""

    def __init__(self, proxy_mod, epoch, native_routes=None, requested_engine="go", ipc_token=None):
        if not isinstance(epoch, str) or not epoch or not epoch.isascii():
            raise ValueError("missing gateway epoch")
        self.proxy = proxy_mod
        self.epoch = epoch
        self._token = ipc_token or getattr(proxy_mod, "_HYBRID_IPC_TOKEN", "")
        self.native_routes = list(native_routes or [])
        self.requested_engine = requested_engine
        self.go_version = ""
        self.go_admin_url = ""
        self.capabilities = []
        self.draining = False
        self.ready_event = threading.Event()
        self._lock = threading.Lock()
        self._timings = {"prepare": [0, 0], "finish": [0, 0]}
        self.native = None
        self.independent = False
        self.managed_panel = False

    def probe_account(self, account, model):
        from wb_gateway_selftest import account_probe
        return account_probe(self, account, model)

    def enable_native(self):
        from wb_gateway_native import Native
        self.native = Native(self.proxy, self.epoch, self.native_routes)


    def begin_drain(self):
        with self._lock:
            self.draining = True

    def _admin(self, path, timeout, payload=None):
        if not self._token or not self.ready_event.is_set():
            raise ValueError("gateway unavailable")
        # HTTPConnection never uses environment proxies or follows redirects.
        conn = http.client.HTTPConnection("127.0.0.1", _admin_port(self.go_admin_url), timeout=timeout)
        headers = {"X-WB-Internal-Token": self._token, "X-WB-Internal-Epoch": self.epoch}
        try:
            if payload is None:
                conn.request("GET", path, headers=headers)
            else:
                headers["Content-Type"] = "application/json"
                conn.request("POST", path, json.dumps(payload).encode(), headers)
            with conn.getresponse() as response:
                if response.status != 200:
                    detail = response.read(256).decode("utf-8", "replace").strip()
                    msg = f"gateway admin request failed: HTTP {response.status}"
                    if detail:
                        msg += f" {detail}"
                    raise ValueError(msg)
                body = response.read(65537)
                if len(body) > 65536:
                    raise ValueError("gateway admin response too large")
                data = json.loads(body)
                if (not isinstance(data, dict) or data.get("ok") is not True
                        or (payload is None and data.get("epoch") != self.epoch)):
                    raise ValueError("invalid gateway admin response")
                return data
        finally:
            conn.close()

    def panel_action(self, action):
        if not self.managed_panel or action not in ("reload", "restart-panel", "switch-python"):
            raise ValueError("unsupported gateway action")
        result = self._admin("/" + action, 5, {"epoch": self.epoch})
        if result.get("epoch") != self.epoch:
            raise ValueError("gateway epoch mismatch")

    def clear_unresolved(self):
        if self.independent:
            result = self._admin("/clear-unresolved", 5, {"epoch": self.epoch})
            if result.get("epoch") != self.epoch:
                raise ValueError("gateway epoch mismatch")
            return int(result.get("cleared", 0))
        if self.native:
            cleared = self.native.db.clear_hybrid_unresolved()
            self.native.blocked = False
            return cleared
        import wb_ledger
        store = wb_ledger.store(self.proxy.USAGE_LOG)
        return store.clear_hybrid_unresolved() if store is not None else 0

    def publish_tls_bridge(self, address, secret):
        """Register loopback uTLS bridge endpoint into Go memory (never on disk)."""
        result = self._admin("/tls-bridge", 4, {
            "epoch": self.epoch, "address": str(address), "secret": str(secret),
        })
        return bool(result.get("ok"))

    def refresh_account(self, uid):
        if not self.managed_panel:
            raise ValueError("managed panel required")
        result = self._admin("/refresh-account", 40, {"epoch": self.epoch, "uid": str(uid or "")})
        if result.get("epoch") != self.epoch:
            raise ValueError("gateway epoch mismatch")
        return bool(result.get("refreshed")), str(result.get("error") or "")

    def reload_settings(self):
        try:
            self.panel_action("reload")
            return True
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            self.proxy.log("Go settings reload pending", level="WARN")
            return False

    def drain_go(self, timeout):
        self._admin("/drain", timeout + 1, {
            "epoch": self.epoch, "timeout_ms": max(1, int(timeout * 1000)),
        })

    def status(self):
        # Never hold the state lock over an admin round trip or a client write.
        with self._lock:
            ready = self.ready_event.is_set()
            result = {
                "ok": False, "active_engine": "unavailable" if ready else "starting",
                "requested_engine": self.requested_engine, "go_version": self.go_version,
                "native_routes": [], "requested_native_routes": list(self.native_routes), "draining": self.draining,
                "pending_settlements": None, "hits": None,
            }
        if ready:
            try:
                data = self._admin("/status", 1.0)
                hits = _hits(data.get("hits"))
                pending = _count(data.get("pending_settlements"))
                if data.get("version", self.go_version) != self.go_version:
                    raise ValueError("gateway version mismatch")
                metrics = _metrics(data)
                if data.get("managed_panel") is True:
                    if type(data.get("panel_healthy")) is not bool:
                        raise ValueError("invalid panel health")
                    metrics.update(managed_panel=True, panel_healthy=data["panel_healthy"],
                                   panel_pid=_count(data.get("panel_pid")),
                                   panel_restarts=_count(data.get("panel_restarts")))
                if type(data.get("draining", False)) is not bool or data.get("active_engine") != "go":
                    raise ValueError("invalid gateway status")
            except (OSError, http.client.HTTPException, ValueError, RecursionError):
                return result
            with self._lock:
                for op, (calls, elapsed) in self._timings.items():
                    result[op + "_ms"] = round(elapsed / calls / 1e6, 2) if calls else None
                result.update(ok=True, active_engine="go", hits=hits, pending_settlements=pending,
                              draining=self.draining or data.get("draining", False), **metrics)
        if self.independent and result["ok"]:
            import wb_ledger
            counts = wb_ledger.store(self.proxy.USAGE_LOG).hybrid_counts()
            result.update(independent=True, management_pid=os.getpid(), native_routes=self.native_routes, mode="native",
                          pending_settlements=counts["pending"], unresolved=counts["unresolved"],
                          blocked=data.get("deep_blocked", True) or bool(counts["unresolved"]))
        if self.native and result["ok"]:
            counts = self.native.db.hybrid_counts()
            result.update(native_routes=self.native_routes, mode="native",
                          pending_settlements=max(counts["pending"], pending),
                          unresolved=counts["unresolved"], blocked=self.native.blocked)
        return result

    def token_keepalive_status(self):
        if not self.managed_panel:
            raise ValueError("managed panel required")
        result = self._admin("/keepalive-status", 2)
        if result.get("epoch") != self.epoch:
            raise ValueError("gateway epoch mismatch")
        return result

    def token_keepalive_run(self):
        if not self.managed_panel:
            raise ValueError("managed panel required")
        result = self._admin("/keepalive-run", 5, {"epoch": self.epoch})
        if result.get("epoch") != self.epoch:
            raise ValueError("gateway epoch mismatch")
        return result

    def _ready(self, payload, handler):
        major = payload.get("protocol_major")
        minor = payload.get("protocol_minor", 0)
        version = payload.get("version")
        capabilities = payload.get("capabilities", [])
        if (type(major) is not int or major != PROTOCOL_MAJOR or type(minor) is not int
                or minor < 0 or version != GATEWAY_VERSION):
            return handler._error(409, "incompatible gateway version", "conflict")
        if (not isinstance(capabilities, list) or len(capabilities) > 64
                or any(not isinstance(item, str) or len(item) > 128 for item in capabilities)):
            return handler._error(400, "invalid capabilities", "invalid_request_error")
        try:
            _admin_port(payload.get("admin_url"))
        except ValueError:
            return handler._error(400, "invalid admin URL", "invalid_request_error")
        if self.independent and "deep_v1" not in capabilities:
            return handler._error(400, "independent gateway required", "invalid_request_error")
        if (self.native or self.independent) and ("outbound_v1" not in capabilities or
                            any("native_" + r not in capabilities for r in self.native_routes)):
            return handler._error(409, "missing native capability", "conflict")
        with self._lock:
            accepted = not self.draining and not self.ready_event.is_set()
            if accepted:
                self.go_version = version
                self.go_admin_url = payload["admin_url"]
                self.capabilities = list(capabilities)
                self.ready_event.set()
        if not accepted:
            return handler._error(409, "ready refused", "conflict")
        if self.managed_panel:
            def _warm_bridge():
                try:
                    import wb_upstream_pool
                    wb_upstream_pool.warm_tls_bridge_for_go()
                except Exception:
                    pass
            threading.Thread(target=_warm_bridge, name="go-tls-bridge-warm", daemon=True).start()
        return handler._json(200, {"ok": True, "epoch": self.epoch})

    def handle(self, method, path, handler):
        headers = getattr(handler, "headers", {})
        if (not _header_matches(headers, "X-WB-Internal-Token", self._token)
                or headers.get("X-WB-Client-IP") is not None):
            return handler._error(403, "forbidden", "invalid_request_error")
        if not _header_matches(headers, "X-WB-Internal-Epoch", self.epoch):
            return handler._error(409, "epoch mismatch", "conflict")

        if path == "/_internal/gateway/hello" and method == "GET":
            return handler._json(200, {
                "ok": True, "protocol_major": PROTOCOL_MAJOR, "protocol_minor": PROTOCOL_MINOR,
                "epoch": self.epoch, "native_routes": self.native_routes, "version": GATEWAY_VERSION,
            })
        if path == "/_internal/gateway/status" and method == "GET":
            status = self.status()
            return handler._json(200 if status["ok"] else 503, dict(status, epoch=self.epoch))
        if method != "POST":
            return handler._error(404, "not found", "invalid_request_error")

        payload = handler._payload_or_error()
        if payload is None:
            return
        if not isinstance(payload, dict) or payload.get("epoch") != self.epoch:
            return handler._error(409, "epoch mismatch", "conflict")
        if path == "/_internal/gateway/ready":
            return self._ready(payload, handler)
        if path == "/_internal/gateway/restrict-account" and self.managed_panel:
            uid, realm = payload.get("uid"), payload.get("realm")
            if (not isinstance(uid, str) or not uid or realm not in ("cn", "intl")
                    or payload.get("status") != 403 or payload.get("code") != 11140):
                return handler._error(400, "invalid restriction", "invalid_request_error")
            pool = self.proxy.POOL
            account = pool.get(uid) if pool is not None else None
            if account is None or account.uid != uid or account.realm != realm:
                return handler._error(404, "account unavailable", "invalid_request_error")
            try:
                account.note_restricted(detail="WorkBuddy HTTP 403 / 11140")
                account.save(pool.dir)
            except Exception as exc:
                self.proxy.log("account restriction save failed (%s)" % type(exc).__name__, level="ERROR")
                return handler._error(503, "restriction save failed", "server_error")
            if hasattr(self.proxy, "note_account_restriction"):
                try:
                    self.proxy.note_account_restriction(realm, uid)
                except Exception:
                    pass
            self.proxy.log("WorkBuddy 403 / 11140: account %s disabled" % uid[:8], tag="accounts")
            return handler._json(200, {"ok": True})
        if path == "/_internal/gateway/activate-trial" and self.managed_panel:
            uid, realm = payload.get("uid"), payload.get("realm")
            if (not isinstance(uid, str) or not uid or realm != "intl"
                    or payload.get("status") != 429 or payload.get("code") != 14017):
                return handler._error(400, "invalid trial activation", "invalid_request_error")
            pool = self.proxy.POOL
            account = pool.get(uid) if pool is not None else None
            if account is None or account.uid != uid or account.realm != "intl":
                return handler._error(404, "account unavailable", "invalid_request_error")
            import wb_accounts
            res = wb_accounts.activate_intl_trial(account)
            if res.get("activated"):
                self.proxy.log(
                    "WorkBuddy 429 / 14017: account %s trial activated (country=%s trial_claimed=%s)"
                    % (uid[:8], res.get("country") or "-", bool(res.get("trial_claimed"))),
                    tag="accounts")
            else:
                self.proxy.log(
                    "WorkBuddy 429 / 14017: account %s trial activation skipped/failed (%s)"
                    % (uid[:8], res.get("reason") or "unknown"),
                    level="WARN", tag="accounts")
            return handler._json(200, {
                "ok": True,
                "activated": bool(res.get("activated")),
                "trial_claimed": bool(res.get("trial_claimed")),
                "reason": str(res.get("reason") or ""),
            })
        if path == "/_internal/gateway/prepare":
            with self._lock:
                available = self.ready_event.is_set() and not self.draining
            if not available:
                return handler._error(503, "gateway unavailable", "server_error")
            if not self.native:
                return handler._error(503, "native gateway unavailable", "server_error")
        op = path.removeprefix("/_internal/gateway/")
        if self.native and op in ("prepare", "renew", "finish", "retry_decision", "cancel"):
            start = time.monotonic_ns()
            try:
                code, result = self.native.rpc(op, payload)
            except Exception as exc:
                self.proxy.log("hybrid %s failed (%s)" % (op, type(exc).__name__), level="ERROR")
                return handler._error(503, "control unavailable", "server_error")
            finally:
                if op in self._timings:
                    elapsed = time.monotonic_ns() - start
                    with self._lock:
                        self._timings[op][0] += 1
                        self._timings[op][1] += elapsed
            return handler._json(code, result)
        if path == "/_internal/gateway/drain":
            self.begin_drain()
            return handler._json(200, {"ok": True, "draining": True, "pending": 0})
        return handler._error(404, "unknown internal control endpoint", "invalid_request_error")
