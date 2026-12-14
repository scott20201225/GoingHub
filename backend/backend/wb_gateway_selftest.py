"""Panel-only functional checks. Credentials only travel on verified local gateway connections."""
from contextlib import closing
import copy
import http.client
import ipaddress
import json
import os
import secrets
import socket
import struct
import sys
import threading
import time

import wb_ledger
import wb_settings

_busy = threading.Lock()
_CHECKS = (("chat", "Chat Completions", False), ("chat", "SSE", True),
           ("responses", "Responses", False), ("messages", "Messages", False))


def _eligible_key(proxy, realm, model, uid="", key_id=""):
    keys = proxy.configured_keys()
    if not keys and proxy.API_KEY:
        keys = [dict(id="launcher", enabled=True, key=proxy.API_KEY)]
    for key in keys:
        if (not key.get("enabled") or key.get("realm") not in (None, "", realm)
                or (key_id and key["id"] != key_id)
                or not wb_settings.key_allows_model(key, model)
                or (uid and not wb_settings.key_allows_account(key, uid))):
            continue
        return key
    return None


def choose_key(proxy, realm, model, uid="", key_id=""):
    entry = _eligible_key(proxy, realm, model, uid, key_id)
    return entry["id"] if entry else None


def call(control, route, model, realm, key_id, *, uid="", stream=False):
    started = time.monotonic()
    try:
        data = control._admin("/probe", 43, dict(route=route, model=model, realm=realm,
                                                 key_id=key_id, uid=uid, stream=stream))
        ok = data.get("status") == 200 and bool(data.get("reply")) and bool(data.get("event"))
        return ok, data
    except Exception:
        return False, dict(status=503, ms=int((time.monotonic() - started) * 1000))


def account_probe(control, account, model):
    p = control.proxy
    model = model or p.TEST_MODEL_DEFAULT
    key_id = choose_key(p, account.realm, model, uid=account.uid)
    ok, data = (call(control, "chat", model, account.realm, key_id, uid=account.uid)
                if key_id else (False, dict(status=403, ms=0)))
    if ok:
        account.note_success(model=model)
    return dict(ok=ok, uid=account.uid, nickname=account.nickname or account.uid[:8],
                realm=account.realm, model=model, elapsed_ms=data["ms"], status=data["status"],
                reply=data.get("reply", "") if ok else "", network=False,
                error="" if ok else ("No eligible API key" if not key_id else "Go HTTP %s" % data["status"]))


def _target(manager, engine):
    # Never derive a destination from Host, forwarded headers or a URL supplied
    # by the panel. In M8 manager.listener is the private Python IPC server.
    with manager.lock:
        listener = manager.listener
        if (manager.state != "running" or manager.running != engine or listener is None
                or not listener.socket.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)):
            raise OSError("inactive listener")
        host, port = listener.socket.getsockname()[:2]
        sup = getattr(manager.p, "_HYBRID_SUPERVISOR", None)
        child = None
        if engine == "native":
            if (not sup or sup.internal_server is not listener or sup.control is not manager.p._HYBRID_CONTROL
                    or sup.control.independent or not sup.proc or sup.proc.poll() is not None):
                raise OSError("inactive gateway")
            child = sup.proc
            host, port = sup.args.host, sup.args.port
        elif engine != "python" or sup is not None:
            raise OSError("unknown gateway")
        host = {"0.0.0.0": "127.0.0.1", "::": "::1", "localhost": "127.0.0.1"}.get(host, host)
        address = ipaddress.ip_address(host)
        if not address.is_loopback or not 0 < port <= 65535:
            raise OSError("not loopback")
        return listener, child, str(address), port


def _owns_peer(pid, sock):
    # Check the reverse tuple of THIS connection before writing any HTTP
    # bytes. A listener check alone races a process re-binding the same port.
    server, client = sock.getpeername()[:2], sock.getsockname()[:2]
    if server == client:
        return False
    if sys.platform not in ("win32", "linux"):
        try:
            import psutil
        except ImportError:
            return False
        return any(c.status == psutil.CONN_ESTABLISHED and c.laddr == server and c.raddr == client
                   for c in psutil.Process(pid).net_connections(kind="tcp"))
    for family in (socket.AF_INET, socket.AF_INET6):
        if family == socket.AF_INET and sock.family == socket.AF_INET6:
            continue
        def packed(endpoint):
            host, port = endpoint
            if family == socket.AF_INET6 and sock.family == socket.AF_INET:
                host = "::ffff:" + host  # Go's dual-stack wildcard listener
            return socket.inet_pton(family, host), port
        local, remote = packed(server), packed(client)
        if sys.platform == "win32":
            if _windows_peer(pid, family, local, remote):
                return True
        else:
            def proc_addr(pair):
                addr, port = pair
                words = struct.unpack("=" + "I" * (len(addr) // 4), addr)
                return "".join("%08X" % w for w in words) + ":%04X" % port
            root = "/proc/%d/" % pid
            table = "tcp" if family == socket.AF_INET else "tcp6"
            with open(root + "net/" + table, encoding="ascii") as rows:
                expected = [proc_addr(local), proc_addr(remote), "01"]
                for line in rows:
                    fields = line.split()
                    if fields[1:4] != expected or not int(fields[9]):
                        continue
                    # The TCP table is namespace-wide. Check the accepted fd.
                    inode = "socket:[%s]" % fields[9]
                    with os.scandir(root + "fd") as fds:
                        for fd in fds:
                            try:
                                if os.readlink(fd.path) == inode:
                                    return True
                            except FileNotFoundError:
                                pass
    return False


def _windows_peer(pid, family, local, remote):
    import ctypes as c
    # TCP_TABLE_OWNER_PID_CONNECTIONS, MIB_TCPROW_OWNER_PID / TCP6ROW_OWNER_PID.
    table = c.WinDLL("iphlpapi").GetExtendedTcpTable
    size = c.c_uint32()
    buf = None
    for _ in range(4):
        rc = table(buf, c.byref(size), False, family, 4, 0)
        if rc == 0 and buf is not None:
            break
        if rc != 122 or size.value < 4:
            return False
        buf = c.create_string_buffer(size.value)
    else:
        return False
    v4 = family == socket.AF_INET
    stride, state, src, dst = (24, 0, 4, 12) if v4 else (56, 48, 0, 24)
    count = struct.unpack_from("<I", buf)[0]
    if 4 + stride * count > len(buf):
        return False

    def matches(offset, endpoint):
        addr, port = endpoint
        return (buf[offset:offset + len(addr)] == addr and
                struct.unpack_from("!H", buf, offset + (4 if v4 else 20))[0] == port)

    for i in range(4, 4 + stride * count, stride):
        if (struct.unpack_from("<I", buf, i + state)[0] == 5 and
                struct.unpack_from("<I", buf, i + stride - 4)[0] == pid and
                matches(i + src, local) and matches(i + dst, remote)):
            return True
    return False


def _local_post(manager, engine, target, path, payload, realm, secret):
    if _target(manager, engine) != target:
        raise OSError("gateway changed")
    _, child, host, port = target
    # HTTPConnection has neither proxy discovery nor automatic redirects.
    # Pin its socket and disable reconnects so a replacement must never see a key.
    with closing(http.client.HTTPConnection(host, port, timeout=43)) as conn:
        conn.set_debuglevel(0)
        conn.connect()
        conn.auto_open = False
        if conn.sock.getpeername()[:2] != (host, port):
            raise OSError("unexpected peer")
        for _ in range(10):
            if _owns_peer(child.pid if child else os.getpid(), conn.sock):
                break
            time.sleep(.02)  # accept() may not have run yet
        else:
            raise OSError("unverified peer")
        if _target(manager, engine) != target:
            raise OSError("gateway changed")
        conn.request("POST", path, json.dumps(payload).encode(), {
            "Authorization": "Bearer " + secret, "Content-Type": "application/json",
            "X-Realm": realm, "Connection": "close"})
        with conn.getresponse() as res:
            return res.status, res.read(1024 * 1024 + 1) if res.status == 200 else b""


def _valid_reply(route, stream, raw):
    if not raw or len(raw) > 1024 * 1024:
        return False

    def text(value):
        return isinstance(value, str) and bool(value.strip())

    if stream:
        found = False
        for line in raw.splitlines():
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                return found
            chunk = json.loads(data)
            if chunk.get("error"):
                return False
            for choice in chunk.get("choices", []):
                found |= text(choice.get("delta", {}).get("content"))
        return False
    obj = json.loads(raw)
    if obj.get("error"):
        return False
    if route == "responses":
        return obj.get("status", "completed") == "completed" and text(obj.get("output_text"))
    if route == "messages":
        return any(text(block.get("text")) for block in obj.get("content", []))
    return any(text(choice.get("message", {}).get("content")) for choice in obj.get("choices", []))


def _classic(manager, engine, model, realm, key_id, add):
    p = manager.p
    entry = _eligible_key(p, realm, model, key_id=key_id)
    secret = entry.get("key") if entry else None
    if not isinstance(secret, str) or not secret.strip() or not secret.isascii() or not secret.isprintable():
        add("API Key", False, "403")
        return
    try:
        target = _target(manager, engine)
    except Exception:
        add("Listener", False, "unavailable")
        return
    selected = entry["id"]
    ledger = wb_ledger.store(p.USAGE_LOG)
    if ledger:
        with closing(ledger.connection()) as db:
            start = db.execute("SELECT coalesce(max(id),0) FROM events").fetchone()[0]
    expected = set()
    paths = {"chat": "/v1/chat/completions", "responses": "/v1/responses", "messages": "/v1/messages"}
    for route, name, stream in _CHECKS:
        # M8 delegates routes outside native_routes to classic Python.
        if route == "messages" and not p._anthropic_messages_enabled():
            add(name, False, "disabled", skipped=True)
            continue
        started = time.monotonic()
        status, ok = 503, False
        try:
            # Use the same fingerprint as record_usage; unrelated concurrent
            # requests for the same key and model must not satisfy this check.
            prompt = "Self-test %s. Reply with only OK." % secrets.token_hex(12)
            payload = dict(model=model, stream=stream)
            if route == "responses":
                payload.update(input=prompt, max_output_tokens=64)
            else:
                payload.update(messages=[dict(role="user", content=prompt)], max_tokens=64)
            if ledger:
                convert = {"responses": p.responses_to_chat, "messages": p.messages_to_chat,
                           "chat": p.build_upstream_body}[route]
                fp = p.prompt_fingerprint(convert(copy.deepcopy(payload))["messages"])["msgs_sha"]
            status, raw = _local_post(manager, engine, target, paths[route], payload, realm, secret)
            ok = status == 200 and _valid_reply(route, stream, raw)
        except Exception:
            # No response text, headers, request values or exceptions in panel output.
            pass
        detail = "invalid reply" if status == 200 and not ok else "HTTP %s" % status
        add(name, ok, detail, int((time.monotonic() - started) * 1000))
        if not ok:
            break
        if ledger:
            expected.add(fp)
    if not ledger:
        add("SQLite", False, "disabled", skipped=True)
        return
    found = set()
    if expected:
        with closing(ledger.connection()) as db:
            # Classic streaming may finish writing before record_usage runs.
            for _ in range(10):
                rows = db.execute("SELECT raw FROM events WHERE id>? AND key=? AND realm=? "
                                  "AND outcome='completed'", (start, selected, realm))
                found = expected.intersection(json.loads(raw).get("msgs_sha") for raw, in rows)
                if found == expected:
                    break
                time.sleep(.05)
    add("SQLite", bool(expected) and found == expected, "%d/%d" % (len(found), len(expected)))


def run(manager, model, realm, key_id):
    p = manager.p
    control = getattr(p, "_HYBRID_CONTROL", None)
    checks = []
    def add(name, ok, detail, ms=0, skipped=False):
        checks.append(dict(name=name, ok=bool(ok), detail=detail, ms=ms, skipped=skipped))
    independent = bool(control and control.independent)
    engine = "go" if independent else manager.running
    if not independent:
        _classic(manager, engine, model, realm, key_id, add)
        return dict(ok=all(c["ok"] or c["skipped"] for c in checks), engine=engine, checks=checks)
    selected = choose_key(p, realm, model, key_id=key_id)
    if not selected:
        add("API Key", False, "403")
        return dict(ok=False, engine=engine, checks=checks)
    events = []
    for route, name, stream in _CHECKS:
        if route not in control.native_routes or (route == "messages" and not p._anthropic_messages_enabled()):
            add(name, False, "disabled", skipped=True)
            continue
        ok, result = call(control, route, model, realm, selected, stream=stream)
        add(name, ok, "HTTP %s" % result["status"], result["ms"])
        if not ok:
            break
        events.append(result["event"])
    verified = 0
    if events:
        with closing(wb_ledger.store(p.USAGE_LOG).connection()) as db:
            for event in set(events):
                if wb_ledger._hybrid_entry(db, event)[1] == "hybrid_settled":
                    verified += 1
    add("SQLite", bool(events) and verified == len(events), "%d/%d" % (verified, len(events)))
    return dict(ok=all(c["ok"] or c["skipped"] for c in checks), engine=engine, checks=checks)


def handle(handler, manager):
    if not handler._panel_ok():
        return handler._error(401, "panel password required", "invalid_request_error")
    body = handler._payload_or_error()
    if body is None:
        return
    if (not isinstance(body, dict) or set(body) != {"model", "realm", "key_id"}
            or any(not isinstance(v, str) or len(v)>256 for v in body.values())
            or body["realm"] not in ("cn", "intl") or not body["model"].strip()):
        return handler._error(400, "invalid self-test", "invalid_request_error")
    if not manager or not _busy.acquire(blocking=False):
        return handler._error(409, "self-test unavailable")
    try:
        result = run(manager, **body)
    except Exception:
        return handler._error(503, "self-test unavailable")
    finally:
        _busy.release()
    return handler._json(200, result)
