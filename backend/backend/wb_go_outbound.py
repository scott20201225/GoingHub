"""Stream a prepared provider request over the supervised Go transport.

Only a running native supervisor can install an endpoint. No public route,
environment proxy, URL redirect or retry on the control connection.
"""
import base64
import http.client
import json
import math
import threading
import urllib.error
import urllib.parse

from wb_gateway_control import _admin_port

_lock = threading.Lock()
_control = None


def bind(control):
    global _control
    with _lock:
        _control = control


def unbind(control):
    global _control
    with _lock:
        if _control is control:
            _control = None


def active():
    with _lock:
        return _control is not None


def urlopen(request, *, kind, timeout=60, proxy="", fallback):
    with _lock:
        control = _control
    if control is None:
        return fallback()

    url = request.full_url
    if url.lower().startswith("https://"):
        import wb_upstream_pool
        if wb_upstream_pool.tls_bridge_required():
            return fallback()
    if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
        raise urllib.error.URLError("invalid upstream scheme")
    seconds = float(timeout or 60)
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("invalid timeout")
    if not control.ready_event.is_set() or not control._token:
        raise urllib.error.URLError("gateway unavailable")
    headers = {k: v for k, v in (getattr(request, "wb_exact_headers", None) or request.header_items())
               if not k.lower().startswith("x-wb-internal-") and k.lower() not in
               ("connection", "proxy-authorization", "transfer-encoding", "content-length", "x-wb-plan")}
    plan = dict(url=url, method=request.get_method(), headers=headers,
                proxy=proxy or "", timeout_ms=max(1, int(seconds * 1000)), kind=kind)
    encoded = base64.b64encode(json.dumps(plan, separators=(",", ":")).encode()).decode("ascii")
    conn = http.client.HTTPConnection("127.0.0.1", _admin_port(control.go_admin_url), timeout=seconds + 2)
    try:
        conn.request("POST", "/outbound", body=request.data, headers={
            "X-WB-Internal-Token": control._token, "X-WB-Internal-Epoch": control.epoch,
            "X-WB-Plan": encoded, "Connection": "close",
        })
        response = conn.getresponse()
    except (http.client.HTTPException, OSError) as exc:
        raise urllib.error.URLError("Go upstream transport unavailable") from exc
    finally:
        # HTTPResponse owns the read-side file until the caller closes it.
        conn.close()
    if response.getheader("X-WB-Transport-Error"):
        response.close()
        raise urllib.error.URLError("Go upstream transport failed")
    response.url = url
    response.msg = response.reason
    if not 200 <= response.status < 300:
        raise urllib.error.HTTPError(url, response.status, response.reason, response.headers, response)
    return response
