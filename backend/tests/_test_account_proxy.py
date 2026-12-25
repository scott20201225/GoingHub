"""Deterministic tests for per-account outbound proxy support.

No external network: a local stub proxy records absolute-URI requests and
answers with canned JSON, so we can prove an account's traffic is routed
through its configured proxy instead of the default direct opener.
"""

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))
from _isolated_dirs import isolated_data_dirs  # noqa: E402  (its own data root)
# Its own directories, removed when this process exits. The suite used to point
# both at tests/_acc_proxy and tests/_use_proxy, so two runs of it shared one
# directory and every run left those directories behind in the checkout.
_TMP = isolated_data_dirs("wb-account-proxy-")

import wb_accounts as A

PASS = FAIL = 0


def check(label, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  [PASS] " + label)
    else:
        FAIL += 1
        print("  [FAIL] " + label + ("  " + str(extra) if extra else ""))


SEEN = []


class StubProxy(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen = None

    def do_GET(self):
        if self.seen is not None:
            self.seen.append(self.path)
        body = json.dumps({"ok": True, "via": "proxy", "path": self.path}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def start_stub(seen=None):
    handler = type("StubProxyBound", (StubProxy,), {"seen": seen})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


print("[1] Account persists and exposes its proxy binding")
acc = A.Account(
    {
        "uid": "u-proxy-1",
        "nickname": "p1",
        "domain": "www.workbuddy.ai",
        "realm": "intl",
        "accessToken": "",
        "proxy": "http://127.0.0.1:9",
    }
)
check("proxy loaded from data", acc.proxy == "http://127.0.0.1:9", acc.proxy)
check("proxy survives to_dict", acc.to_dict().get("proxy") == "http://127.0.0.1:9")
check("proxy exposed in public()", acc.public().get("proxy") == "http://127.0.0.1:9")

acc2 = A.Account({"uid": "u-proxy-2", "domain": "www.workbuddy.ai", "realm": "intl"})
check("missing proxy defaults to empty", acc2.proxy == "", repr(acc2.proxy))

print()
print("[2] opener_for_proxy: direct when empty, opener when set")
check("no proxy -> None (direct)", A.opener_for_proxy("") is None)
check("whitespace proxy -> None (direct)", A.opener_for_proxy("   ") is None)
op = A.opener_for_proxy("http://127.0.0.1:9")
check("proxy set -> opener object", op is not None and hasattr(op, "open"))
check("opener is cached per proxy", A.opener_for_proxy("http://127.0.0.1:9") is op)

print()
print("[3] urlopen routes through the account proxy")
srv, port = start_stub(SEEN)
direct, direct_port = start_stub()
try:
    req = A.urllib.request.Request("http://upstream.invalid/v1/models", method="GET")
    with A.urlopen(req, timeout=5, proxy="http://127.0.0.1:%d" % port) as resp:
        payload = json.loads(resp.read().decode())
    check("request reached the stub proxy", len(SEEN) == 1, SEEN)
    check(
        "proxy saw absolute URI",
        SEEN and SEEN[0].startswith("http://upstream.invalid/"),
        SEEN,
    )
    check("response parsed via proxy", payload.get("via") == "proxy", payload)

    SEEN.clear()
    with A.urlopen(
        A.urllib.request.Request("http://127.0.0.1:%d/x" % direct_port, method="GET"),
        timeout=5,
        proxy="",
    ) as resp:
        direct_payload = json.loads(resp.read().decode())
    check("empty proxy goes direct (stub untouched)", len(SEEN) == 0, SEEN)
    check(
        "empty proxy reached the direct server",
        direct_payload.get("path") == "/x",
        direct_payload,
    )
except Exception as exc:
    check("urlopen through proxy raised", False, repr(exc))
finally:
    srv.shutdown()
    direct.shutdown()

print()
print("[4] http_json honours the proxy argument")
srv, port = start_stub(SEEN)
try:
    SEEN.clear()
    data = A.http_json(
        "http://billing.invalid/credits",
        method="GET",
        headers={"X-Test": "1"},
        timeout=5,
        retries=1,
        proxy="http://127.0.0.1:%d" % port,
    )
    check("http_json returned proxy payload", data.get("via") == "proxy", data)
    check("http_json used the proxy", len(SEEN) == 1, SEEN)
except Exception as exc:
    check("http_json through proxy raised", False, repr(exc))
finally:
    srv.shutdown()

print()
print("[5] AccountPool.set_proxy persists the binding")

# Inside the suite's own tree, so this one is removed with it at exit.
tmpdir = os.path.join(_TMP.name, "pool")
pool = A.AccountPool(tmpdir, log=lambda m: None)
pool.add(
    A.Account(
        {
            "uid": "u-pool-1",
            "nickname": "pool1",
            "domain": "www.workbuddy.ai",
            "realm": "intl",
            "accessToken": "",
        }
    )
)
view = pool.set_proxy("u-pool-1", "http://cli-proxy-mihomo:17901")
check(
    "set_proxy returns public view",
    view and view.get("proxy") == "http://cli-proxy-mihomo:17901",
    view,
)
reloaded = A.AccountPool(tmpdir, log=lambda m: None)
reloaded.load()
again = reloaded.get("u-pool-1")
check(
    "proxy survives reload from disk",
    again and again.proxy == "http://cli-proxy-mihomo:17901",
    again.proxy if again else None,
)
check("set_proxy on unknown uid -> None", pool.set_proxy("nope", "http://x") is None)
check(
    "set_proxy('') clears the binding",
    (pool.set_proxy("u-pool-1", "") or {}).get("proxy") == "",
)

print()
print("[6] export / import never carry proxy or proxySlot")
import base64

def _fake_jwt(uid):
    def _enc(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode("utf-8")).rstrip(b"=").decode("ascii")
    return "%s.%s.sig" % (_enc({"alg": "none"}), _enc({"sub": uid, "exp": 4000000000}))

exp_acc = A.Account(
    {
        "uid": "u-exp-1",
        "nickname": "exp1",
        "domain": "www.workbuddy.ai",
        "realm": "intl",
        "accessToken": _fake_jwt("u-exp-1"),
        "proxySlot": "slot-1",
        "proxy": "http://127.0.0.1:8080",
    }
)
local_dict = exp_acc.to_dict()
check("to_dict keeps local proxySlot", local_dict.get("proxySlot") == "slot-1", local_dict.get("proxySlot"))
check("to_dict keeps local proxy", local_dict.get("proxy") == "http://127.0.0.1:8080", local_dict.get("proxy"))

exp_one = A.account_to_export(exp_acc)
exp_doc_row = A.build_export_document([exp_acc])["accounts"][0]
check("account_to_export omits proxy", "proxy" not in exp_one, exp_one.keys())
check("account_to_export omits proxySlot", "proxySlot" not in exp_one, exp_one.keys())
check("build_export_document omits proxy", "proxy" not in exp_doc_row, exp_doc_row.keys())
check("build_export_document omits proxySlot", "proxySlot" not in exp_doc_row, exp_doc_row.keys())

norm = A.normalise_import_row(
    {
        "uid": "u-imp-1",
        "nickname": "imp1",
        "domain": "www.workbuddy.ai",
        "realm": "intl",
        "accessToken": _fake_jwt("u-imp-1"),
        "proxy": "http://127.0.0.1:8080",
        "proxySlot": "slot-1",
        "proxy_slot": "slot-2",
    }
)
check("normalise_import_row clears proxySlot", norm.get("proxySlot") == "", norm.get("proxySlot"))
check("normalise_import_row omits proxy", "proxy" not in norm, norm.keys())

imp_dir = os.path.join(_TMP.name, "imp-pool")
imp_pool = A.AccountPool(imp_dir, log=lambda m: None)
imp_pool.add(
    A.Account(
        {
            "uid": "u-local-1",
            "nickname": "local1",
            "domain": "www.workbuddy.ai",
            "realm": "intl",
            "accessToken": _fake_jwt("u-local-1"),
            "proxySlot": "slot-local",
            "proxy": "http://127.0.0.1:9999",
        }
    )
)
report = imp_pool.import_rows(
    [
        {
            "uid": "u-new-1",
            "nickname": "new1",
            "domain": "www.workbuddy.ai",
            "realm": "intl",
            "accessToken": _fake_jwt("u-new-1"),
            "proxy": "http://127.0.0.1:8080",
            "proxySlot": "slot-remote",
            "proxy_slot": "slot-remote-2",
        },
        {
            "uid": "u-local-1",
            "nickname": "local1-updated",
            "domain": "www.workbuddy.ai",
            "realm": "intl",
            "accessToken": _fake_jwt("u-local-1"),
            "proxy": "http://127.0.0.1:8080",
            "proxySlot": "slot-remote",
            "proxy_slot": "slot-remote-2",
        },
    ],
    overwrite=True,
)
check("import_rows added u-new-1", report["added"] == ["u-new-1"], report)
check("import_rows updated u-local-1", report["updated"] == ["u-local-1"], report)
new_acc = imp_pool.get("u-new-1")
check("new imported account has no proxy_slot", new_acc and new_acc.proxy_slot == "", new_acc.proxy_slot if new_acc else None)
check("new imported account has no proxy_legacy", new_acc and new_acc.proxy_legacy == "", new_acc.proxy_legacy if new_acc else None)
kept_acc = imp_pool.get("u-local-1")
check("overwrite keeps local proxy_slot", kept_acc and kept_acc.proxy_slot == "slot-local", kept_acc.proxy_slot if kept_acc else None)
check("overwrite keeps local proxy_legacy", kept_acc and kept_acc.proxy_legacy == "http://127.0.0.1:9999", kept_acc.proxy_legacy if kept_acc else None)

print()
print("PASS=%d FAIL=%d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
