"""HttpTransport mixin for the public gateway. See wb_proxy for runtime composition."""

import ipaddress
import json
import os
import socket
import time
import wb_image_format
import wb_settings
import zlib


def initialize(runtime):
    global app
    app = runtime



# 单请求体上限。默认值从 50MB 收紧到 16MB，是「内存护栏」：body 先整体读成 bytes、
# 再 decode 成 str、再 json.loads 成对象，实测 50MB body 的 decode+parse 峰值约
# 109MB、单请求峰值约 160MB；而读 body 发生在 chat 信号量 acquire 之前、线程数又
# 没有上限，路由器（可用内存约 480MB）上几个并发大 body 就能把机器打穿。
# 权衡：另一条路是把 body 读取也纳入 chat 信号量，但那会改动 401/404/413 早退与
# 503 的先后语义、并让慢客户端占着 slot 拖住信号量；只收紧默认值保守得多——16MB
# 对正常客户端绰绰有余（Codex 1M token 上下文的 JSON 也只有几 MB），确需更大可
# 显式设 WB_MAX_PAYLOAD_BYTES，内存代价由运维者自己拍板。
MAX_PAYLOAD_BYTES = int(os.environ.get("WB_MAX_PAYLOAD_BYTES", 16 * 1024 * 1024))  # 16MB limit

class HttpTransport:
    protocol_version = "HTTP/1.1"

    # 关掉 Nagle（对连接设 TCP_NODELAY）：响应头和响应体是两次独立 write，Nagle
    # 会把第二次小写攒在手里等第一次的 ACK，碰上客户端 delayed ACK 就是每个小响应
    # 白付 ~40ms（路由器实测同一 keep-alive 连接的连续小响应：中位数 50.0ms ->
    # 1.41ms；面板几乎所有 <64KB 的 JSON 都中招，Tailscale 常驻连接上每笔都付
    # 一次）。StreamRequestHandler.setup() 原生支持这个开关，werkzeug/uvicorn
    # 同做法，一行生效。
    disable_nagle_algorithm = True

    # Which configured API key the caller used, set by _key_ok(). Its bound
    # realm decides the upstream exit for this request alone.
    key_entry = None

    # 本次 _json() 响应要附带的校验符（由 _json_cached() 设置）。放成实例属性
    # 而不是参数，是因为测试里大量 Handler 桩只覆写了 _json(code, obj) 这两个
    # 位置参数——加参数会让它们全部报错，而属性默认 None 对它们完全无感。
    _json_etag = None

    # 本次 _json() 响应要额外带的头（429 的恢复时刻，见 rate_limit_headers）。
    # 与 _json_etag 同一个理由放成实例属性：测试里三十来个 Handler 桩只覆写
    # 了 _json(code, obj)，加参数会让它们全部报错，而属性对它们完全无感。
    _json_extra_headers = None

    # 响应捕获槽。非 None 时 _json()/_error()/_rate_limited() 不再写 socket，
    # 而是把 (status, body) 存进这个元组。MCP 的 tools/call 靠它把工具参数当
    # 请求体喂给既有的 REST 处理路径（见 _capture_call），从而与 REST 共用同一条
    # 选号 / 换号 / 计费 / 台账逻辑——两套实现迟早会出现两套账。
    #
    # 放成类属性而不是在 __init__ 里设：Handler 没有 __init__（BaseHTTPRequestHandler
    # 的构造签名只接受连接参数），而测试里的 Handler 桩大量直接调 _json()。
    _capture = None

    # The stdlib default caps the request line at 64KB and answers an opaque
    # bare "414 Request-URI Too Long" for anything longer. Raise it and reply in
    # the normal JSON error shape so an over-long URL is diagnosable.
    max_request_line = 1024 * 1024

    def _public_address(self):
        """External listener for callbacks and hints, never the private IPC port."""
        sup = app._HYBRID_SUPERVISOR
        if sup is not None and self.server is sup.internal_server:
            return sup.args.host, sup.args.port
        return self.server.server_address[:2]

    def _accept_hybrid_request(self):
        # The same loopback connection may serve different public clients.
        # Authenticate each message, then remove transport-only headers before
        # any application handler can log, store or forward them.
        if not app._is_verified_internal_request(self.headers):
            return False
        if self.path.split("?", 1)[0].startswith("/_internal/"):
            return not self.headers.get_all("X-WB-Client-IP")
        ips = self.headers.get_all("X-WB-Client-IP", [])
        if len(ips) != 1:
            return False
        try:
            peer = str(ipaddress.ip_address(ips[0]))
        except ValueError:
            return False
        self.client_address = (peer, 0)
        self._hybrid_verified = True
        for name in list(self.headers):
            if name.lower().startswith("x-wb-internal-") or name.lower() in (
                    "x-wb-client-ip", "x-real-ip", "x-forwarded-for", "forwarded"):
                del self.headers[name]
        return True

    def handle_one_request(self):
        # Reset per-request auth state. HTTP/1.1 keeps the connection alive, so
        # one Handler instance serves many requests; a request that authenticates
        # via the panel token never reassigns key_entry, and without this reset
        # it inherited the realm binding of whatever API key used the connection
        # before it - sending that request to the wrong upstream exit.
        self.key_entry = None
        self._hybrid_verified = False
        # 校验符同理：留着上一轮的 tag，下一次 _json() 就会把别的请求的 ETag
        # 发出去（keep-alive 上同一个 Handler 实例服务一整条连接）。
        self._json_etag = None
        # 同一理由：上一轮 429 的恢复时刻不能跟着 keep-alive 漏到下一个响应上。
        self._json_extra_headers = None
        # Body-tracking state must also start clean for every request, otherwise
        # a later drain would skip a body that has not been read yet.
        self._body_consumed = False
        try:
            self.raw_requestline = self.rfile.readline(self.max_request_line + 1)
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            self.close_connection = True
            return
        except Exception:
            self.close_connection = True
            return
        if len(self.raw_requestline) > self.max_request_line:
            self.requestline = ''
            self.request_version = ''
            self.command = ''
            # The cap is enforced by reading at most max_request_line + 1
            # bytes, so the rest of the oversized line is still in the socket.
            # Replying and then closing with unread data pending makes the OS
            # send an RST, which discards the buffered reply - the client sees
            # a reset and no error at all. Drain a bounded amount first so the
            # 414 actually arrives.
            self._drain_oversized_request_line()
            try:
                self._error(414, "request line too long (limit %d bytes); "
                                 "put long content in the POST body, not the URL"
                            % self.max_request_line, "invalid_request_error")
            except Exception:
                pass
            self.close_connection = True
            return
        if not self.raw_requestline:
            self.close_connection = True
            return
        if not self.parse_request():
            return
        if (getattr(self.server, "managed_panel", False) is True or
                app._HYBRID_SUPERVISOR is not None and self.server is app._HYBRID_SUPERVISOR.internal_server):
            if not self._accept_hybrid_request():
                self.close_connection = True
                self.send_error(404)
                return
        mname = 'do_' + self.command
        if not hasattr(self, mname):
            self.send_error(501, "Unsupported method (%r)" % self.command)
            return
        manager = app._GATEWAY_MANAGER
        # During a switch reject new leases, but keep renew/finish available.
        public = manager is not None and (not self.path.startswith("/_internal/") or
                                          self.path.partition("?")[0] == "/_internal/gateway/prepare")
        if public and not manager.enter(self.server):
            self.close_connection = True
            return self.send_error(503, "Gateway switching")
        try:
            getattr(self, mname)()
            self.wfile.flush()
        finally:
            if public:
                manager.leave()

    def handle(self):
        try:
            super().handle()
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            pass

    def finish(self):
        try:
            super().finish()
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            pass

    def log_message(self, fmt, *args):
        # 静默过滤前端看板高频定时心跳的正常 200 GET 请求（/logs、/usage、/accounts 轮询等）
        # 避免自增死循环刷屏与日志污染。遇 4xx/5xx 异常或所有非 GET 业务操作依然如实记录。
        try:
            status_code = int(args[1]) if len(args) > 1 and str(args[1]).isdigit() else 200
            req_path = (getattr(self, "path", None) or (args[0] if args else "")).split("?")[0]
            if status_code < 400 and req_path.startswith("/_internal/gateway/"):
                return
            if status_code < 400 and getattr(self, "command", "GET") == "GET":
                quiet_prefixes = (
                    "/logs", "/usage", "/accounts", "/scheduler",
                    "/health", "/panel/status", "/realm", "/favicon.ico"
                )
                if any(req_path == p or req_path.startswith(p + "/") for p in quiet_prefixes):
                    return
        except Exception:
            pass
        app.log(fmt % args)

    def _client_accepts_gzip(self):
        headers = getattr(self, "headers", None)
        if headers is None:
            return False
        try:
            return app._accepts_gzip(headers.get("Accept-Encoding"))
        except Exception:
            return False

    def _send_json_bytes(self, code, raw_bytes, gz_bytes=None, cache_entry=None,
                         gz_field="gz"):
        body = raw_bytes
        compressed = False
        if len(raw_bytes) >= app._JSON_GZIP_MIN_BYTES and self._client_accepts_gzip():
            packed = gz_bytes
            if packed is None:
                packed = app._gzip_bytes(raw_bytes)
                if packed is not None and cache_entry is not None:
                    cache_entry[gz_field] = packed
            if packed is not None and len(packed) < len(raw_bytes):
                body = packed
                compressed = True
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if compressed:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        # 429 需要把恢复时刻带出去（见 rate_limit_headers）；其余响应一个
        # 头都不多发，保持与从前逐字节一致。
        for name, value in (self._json_extra_headers or ()):
            self.send_header(name, value)
        # 只有 _json_cached() 覆盖的只读接口才有校验符；其余调用点保持原样，
        # 一个头都不多发。
        etag = self._json_etag
        if etag is not None:
            response_etag = (etag[:-1] + '-gzip"') if compressed else etag
            # no-cache 而不是 no-store：允许浏览器存一份，但每次使用前必须回源
            # 校验。配合 ETag，校验命中就是一次 304（无 body），而不是重传
            # 10~100KB 的 JSON；no-store 会让浏览器连存都不存，条件请求无从谈起。
            self.send_header("Cache-Control", "no-cache")
            self.send_header("ETag", response_etag)
        # self.path is unset when parse_request() never ran (an over-long
        # request line is rejected before it), so fall back to "".
        if app.cors_origin_allowed(getattr(self, "path", "") or ""):
            self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)
        # Flush here rather than relying on the caller: with HTTP/1.1
        # keep-alive the client blocks until the response is actually on the
        # wire, and an error reply only flushed at the end of the handler looks
        # like a hung request.
        try:
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def _json(self, code, obj):
        if getattr(self, "_capture", None) is not None:
            # 内部复用（MCP tools/call）：把响应收进槽里，一个字节都不发。
            self._capture = (code, obj)
            return
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        return self._send_json_bytes(code, body)

    def _json_cached(self, code, data_fn, etag_fn, _redacted=False):
        """带 TTL 缓存的只读接口：_json() + 条件请求（命中 If-None-Match 回 304）。

        data_fn() 取数、etag_fn() 取"当前缓存条目的校验符"，两者在这里配对调用，
        而且是**取数前后各取一次戳**：只有两次相同，才敢把这个 tag 发出去。这个
        相等就是"这份响应体确实出自该 tag 所描述的那条缓存条目"的证明——

          - 两次读取之间若发生了一次重建，戳就会变，于是这一次不发校验符，走普通
            200；客户端下一轮就重新同步（下一轮取数前取到的就是新条目的戳，前后
            一致，tag 生效）。代价是每次重建后多一次全量响应，换来的是绝不会发出
            一个不描述本次响应体的 tag。
          - 反过来（先取数、后取戳）才有真问题：拿到的是新条目的戳配旧条目的数据，
            客户端会带着这个 tag 回来，命中 304，于是把过期数字一直显示到下一次
            重建为止。

        两个可调用对象都无参，参数由调用方用闭包带上；顺序由这里保证，调用方不
        必（也不该）自己拼这个顺序。任何解析/取值异常都退化成"没有校验符"的普通
        200，绝不让响应路径崩掉。
        """
        try:
            before = etag_fn()
        except Exception:
            before = None
        data = data_fn()
        try:
            after = etag_fn()
        except Exception:
            after = None
        etag = after if (after is not None and after == before) else None
        if etag is not None:
            try:
                inm = self.headers.get("If-None-Match")
            except Exception:
                # 没有 headers 对象（测试桩 / 未走 parse_request）时按不匹配处理。
                inm = None
            gz_etag = etag[:-1] + '-gzip"'
            accepts_gz = self._client_accepts_gzip()
            if inm is not None and accepts_gz and app._if_none_match_hit(inm, gz_etag):
                self.send_response(304)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Vary", "Accept-Encoding")
                self.send_header("ETag", gz_etag)
                self.end_headers()
                return
            if inm is not None and app._if_none_match_hit(inm, etag):
                # 304 不带 body，也不带 Content-Length：RFC 7230 §3.3.3 规定 304
                # 在空行处结束，再报一个全量长度反而会诱使客户端 / 代理去等一个
                # 永远不会来的 body。校验符和 Cache-Control 必须原样重发
                # （RFC 7232 §4.1），否则缓存会丢掉状态、下次又整份重取。
                self.send_response(304)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("ETag", etag)
                self.end_headers()
                return
            self._json_etag = etag
        try:
            if etag is not None and getattr(self, "_capture", None) is None:
                cache_key = (etag, bool(_redacted))
                with app._JSON_ETAG_BYTES_LOCK:
                    entry = app._JSON_ETAG_BYTES_CACHE.get(cache_key)
                    if entry is not None:
                        app._JSON_ETAG_BYTES_CACHE.move_to_end(cache_key)
                if entry is None:
                    out_data = app._redact_account_names(data) if _redacted else data
                    raw = json.dumps(out_data, ensure_ascii=False).encode("utf-8")
                    entry = {"raw": raw, "gz": None}
                    with app._JSON_ETAG_BYTES_LOCK:
                        app._JSON_ETAG_BYTES_CACHE[cache_key] = entry
                        app._JSON_ETAG_BYTES_CACHE.move_to_end(cache_key)
                        while len(app._JSON_ETAG_BYTES_CACHE) > app._JSON_ETAG_BYTES_MAX:
                            app._JSON_ETAG_BYTES_CACHE.popitem(last=False)
                return self._send_json_bytes(
                    code, entry["raw"], gz_bytes=entry.get("gz"), cache_entry=entry)
            out_data = app._redact_account_names(data) if _redacted else data
            return self._json(code, out_data)
        finally:
            # 无论 _json() 是否抛异常，都不能把这次请求的 tag 留给下一次。
            self._json_etag = None

    # ---- 面板出口的脱敏封装 ----------------------------------------------
    # 刻意**不**在 _json() 里挂钩子：/v1/chat/completions、/v1/responses、
    # /v1/messages 的非流式返回体也走 _json()，那是一份模型输出，一个字节都不
    # 许动（若其中出现 "nickname": "13800138000"，脱敏就是篡改）。
    # 所以改成语义化命名：面板展示端点显式调用 _json_panel*，LLM 路由保持 _json。
    def _json_panel(self, code, obj):
        return self._json(code, app._redact_account_names(obj))

    def _json_cached_panel(self, code, data_fn, etag_fn):
        # 脱敏推迟到 304 与 _JSON_ETAG_BYTES_CACHE 未命中后再执行；ETag 由
        # (kind, key, built_at) 决定、与响应体无关，且 cache_key 含 _redacted。
        return self._json_cached(code, data_fn, etag_fn, _redacted=True)

    def _discard_body(self):
        """Drain the request body so the connection stays in sync.

        A POST rejected before its body is read (401, 404, a panel route) leaves
        the payload sitting in the socket. On a keep-alive connection the next
        request then starts by parsing that leftover JSON as the request line,
        which surfaces as a bogus "414 Request-URI Too Long" - with an empty
        request line in the log - on an otherwise healthy connection.

        Handles both Content-Length and Transfer-Encoding: chunked, since
        clients switch to the latter for large bodies.
        """
        if getattr(self, "_body_consumed", False):
            # The handler already read the body (e.g. an error raised after
            # _read_payload). Reading Content-Length bytes again would block
            # until the client gives up, turning an instant reply into a hang.
            return
        # No parsed request means no headers object and nothing buffered to
        # drain: the over-long request line is rejected before parse_request()
        # ever runs. Reading self.headers here would raise out of _error() and
        # leave the client with no reply at all.
        headers = getattr(self, "headers", None)
        if headers is None:
            return
        # 排空即视为「body 已取走」：分发处排空过一次之后，路由里的 _error() 还会
        # 再调一次，重复读同一段 Content-Length 字节会一直等到客户端放弃。
        self._body_consumed = True
        transfer_encoding = (headers.get("Transfer-Encoding") or "").lower()
        try:
            if "chunked" in transfer_encoding:
                if getattr(self, "_reject_body_after_reply", False):
                    return
                self._drain_chunked_body()
                return
            length = int(headers.get("Content-Length") or 0)
        except Exception:
            length = 0
        if length <= 0:
            return
        if (length > app.MAX_PAYLOAD_BYTES
                or getattr(self, "_reject_body_after_reply", False)):
            # The client announced a body we refuse (413). The caller writes the
            # response first, then uses _drain_rejected_body() to make that
            # response survive the peer's remaining upload (issue #799).
            return
        remaining = length
        try:
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)
        except Exception:
            # A short read means the peer went away; nothing left to align.
            pass

    def _drain_chunked_body(self):
        """Consume a chunked body (terminated by a zero-length chunk)."""
        try:
            while True:
                line = self.rfile.readline(65536)
                if not line:
                    return
                size_field = line.split(b";", 1)[0].strip()
                if not size_field:
                    continue
                size = int(size_field, 16)
                if size == 0:
                    # Optional trailers, then the final blank line.
                    while True:
                        trailer = self.rfile.readline(65536)
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            return
                remaining = size
                while remaining > 0:
                    data = self.rfile.read(min(remaining, 65536))
                    if not data:
                        return
                    remaining -= len(data)
                self.rfile.read(2)  # trailing CRLF after each chunk
        except Exception:
            self.close_connection = True

    def _drain_rejected_body(self, length=0, budget_seconds=2.0):
        """Drain an oversized body after its 413 has been written.

        Closing a socket while the peer is still sending makes the OS send an
        RST; that discards the already-buffered 413, so the client sees only a
        connection reset. Half-close the write side first, then consume what the
        peer has already put on the wire within a small time budget. This is a
        bounded drain, not an invitation to wait for gigabytes.
        """
        sock = getattr(self, "connection", None)
        if sock is None:
            return
        try:
            self.wfile.flush()
        except Exception:
            pass
        try:
            sock.shutdown(socket.SHUT_WR)
        except Exception:
            pass
        try:
            old_timeout = sock.gettimeout()
        except Exception:
            old_timeout = None
        deadline = time.monotonic() + max(0.0, float(budget_seconds))
        remaining = max(0, int(length or 0))
        chunked = False
        headers = getattr(self, "headers", None)
        if headers is not None:
            try:
                chunked = "chunked" in (headers.get("Transfer-Encoding") or "").lower()
            except Exception:
                chunked = False
        try:
            while time.monotonic() < deadline and not chunked:
                if remaining > 0:
                    want = min(remaining, 65536)
                else:
                    want = 65536
                sock.settimeout(max(0.01, deadline - time.monotonic()))
                chunk = self.rfile.read(want)
                if not chunk:
                    break
                if remaining > 0:
                    remaining -= len(chunk)
                    if remaining <= 0:
                        break
            if chunked:
                # The exact byte count is unknown for chunked uploads. Read
                # framing only until the zero chunk or the same time budget;
                # never buffer the payload itself.
                while time.monotonic() < deadline:
                    sock.settimeout(max(0.01, deadline - time.monotonic()))
                    line = self.rfile.readline(65536)
                    if not line:
                        break
                    size_field = line.split(b";", 1)[0].strip()
                    if not size_field:
                        continue
                    size = int(size_field, 16)
                    if size == 0:
                        while time.monotonic() < deadline:
                            sock.settimeout(max(0.01, deadline - time.monotonic()))
                            trailer = self.rfile.readline(65536)
                            if not trailer or trailer in (b"\r\n", b"\n"):
                                break
                        break
                    left = size
                    while left > 0 and time.monotonic() < deadline:
                        sock.settimeout(max(0.01, deadline - time.monotonic()))
                        data = self.rfile.read(min(left, 65536))
                        if not data:
                            break
                        left -= len(data)
                    if left > 0:
                        break
                    sock.settimeout(max(0.01, deadline - time.monotonic()))
                    self.rfile.read(2)
        except Exception:
            pass
        finally:
            try:
                sock.settimeout(old_timeout)
            except Exception:
                pass
        self._body_consumed = True

    # How much of an over-long request line to read before giving up. The peer
    # is already misbehaving; this only needs to be enough that a normal client
    # (which sent one line and is waiting for an answer) sees the reply.
    OVERSIZED_DRAIN_LIMIT = 8 * 1024 * 1024

    def _drain_oversized_request_line(self):
        """Consume the rest of a too-long request line, within a budget.

        Without this the reply is lost to an RST (see the caller). The newline
        ends the line; past the budget the peer is clearly not going to stop,
        so give up and let the connection close.
        """
        budget = self.OVERSIZED_DRAIN_LIMIT
        try:
            while budget > 0:
                chunk = self.rfile.readline(min(budget, 65536))
                if not chunk:
                    return
                budget -= len(chunk)
                if chunk.endswith(b"\n"):
                    return
        except Exception:
            pass

    def _handle_expect_continue(self):
        """Answer 'Expect: 100-continue' before deciding to reject a body.

        Clients that send this header wait for the interim response before
        transmitting a large payload. Rejecting outright (or draining first)
        made both sides wait on each other until the socket timed out.
        """
        # No parsed request means no headers object; there is no interim
        # response to send, and touching self.headers here would raise out of
        # the error reply the caller is trying to produce.
        headers = getattr(self, "headers", None)
        if headers is None:
            return
        expect = (headers.get("Expect") or "").lower()
        if "100-continue" not in expect:
            return
        try:
            self.send_response_only(100)
            self.end_headers()
            self.wfile.flush()
        except Exception:
            pass

    def _error(self, code, message, err_type="server_error", reset_at=None):
        if getattr(self, "_capture", None) is not None:
            # 内部复用（MCP tools/call）：body 早被外层读走了，这里绝不能走到下面
            # 的 _discard_body()（它会等一份永远不来的数据），只把错误形状收进槽里。
            self._capture = (code, {"error": {
                "message": message, "type": err_type, "code": code}})
            return
        # Every early rejection funnels through here, so draining the body in
        # one place covers all of them. Unblock any client still waiting on
        # "Expect: 100-continue" first, otherwise it never sends the body and
        # the drain below waits for data that will never arrive.
        self._handle_expect_continue()
        self._discard_body()
        error = {"message": message, "type": err_type, "code": code}
        hint = app.gateway_hint(code, message)
        if hint:
            error["gateway_hint"] = hint
        epoch = app._usable_reset_epoch(reset_at) if code == 429 else None
        if epoch is None and code == 429:
            # 透传路径（CodeArts、上游裸 429）手头只有正文：正文里若写了墙钟
            # （6004 措辞、UTC±N 搭配），照样能给客户端一个恢复时刻。
            epoch = app._usable_reset_epoch(app.parse_rate_limit_reset(message or ""))
        if epoch is not None:
            error["reset_at"] = epoch
            error["message"] = message + app.rate_limit_reset_note(epoch)
            extra = list(app.rate_limit_headers(epoch))
            if not any(k.lower() == "retry-after" for k, _ in extra):
                extra.append(("Retry-After", str(max(1, int(epoch - time.time())))))
            self._json_extra_headers = extra
        try:
            self._json(code, {"error": error})
        finally:
            # 与 _json_etag 同一口径：绝不能把这一轮的头发给下一个响应。
            self._json_extra_headers = None

    def _anthropic_error(self, code, message, err_type=None, reset_at=None):
        """Reply with the Anthropic JSON error envelope, not OpenAI's."""
        self._handle_expect_continue()
        self._discard_body()
        epoch = app._usable_reset_epoch(reset_at) if code == 429 else None
        if epoch is None and code == 429:
            epoch = app._usable_reset_epoch(app.parse_rate_limit_reset(message or ""))
        if epoch is not None:
            message = message + app.rate_limit_reset_note(epoch)
            extra = list(app.rate_limit_headers(epoch))
            if not any(k.lower() == "retry-after" for k, _ in extra):
                extra.append(("Retry-After", str(max(1, int(epoch - time.time())))))
            self._json_extra_headers = extra
        try:
            return self._json(code, app.anthropic_error_obj(code, message, err_type))
        finally:
            self._json_extra_headers = None

    def _rate_limited(self, exc):
        """429 (or explicit status_code such as 503) with Retry-After.

        The upstream body names the reset time; when it does not, fall back to
        the shortest model cooldown we know about.
        """
        status = int(getattr(exc, "status_code", 429) or 429)
        err_type = getattr(exc, "error_type", None) or (
            "server_error" if status >= 500 else "rate_limit_error"
        )
        wait = max(1, int(getattr(exc, "wait", 60) or 60))
        # A 429 raised without an upstream call (the pool is parked by the
        # daily token guard) carries its own text; everything else keeps the
        # upstream wording.
        custom = getattr(exc, "message", "")
        text = custom or (
            "upstream rate limit reached for this model; retry in %ds" % wait)
        # The upstream detail only decorates the upstream wording; a local
        # message would only repeat itself.
        detail = ""
        if exc.detail and not custom:
            detail = " - " + exc.detail[:200]
        reset_at = app.rate_limit_reset_at(exc) if status == 429 else None
        reset_note = app.rate_limit_reset_note(reset_at) if status == 429 else ""
        err_code = getattr(exc, "error_code", None) or status
        if getattr(self, "_capture", None) is not None:
            # 内部复用（MCP tools/call）：同 _error，跳过 body 排空，只收形状。
            error = {
                "message": text + detail + reset_note,
                "type": err_type,
                "code": err_code,
                "retry_after": wait,
            }
            if reset_at:
                error["reset_at"] = int(reset_at)
            self._capture = (status, {"error": error})
            return
        # 429/503 can be answered before the body is read (the model cooldown or
        # breaker is checked on the way in), so drain it exactly like _error does.
        self._handle_expect_continue()
        self._discard_body()
        error = {
            "message": text + detail + reset_note,
            "type": err_type,
            "code": err_code,
            "retry_after": wait,
        }
        if reset_at:
            error["reset_at"] = int(reset_at)
        body = json.dumps({"error": error},
                          ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Retry-After", str(wait))
        if status == 429:
            for name, value in app.rate_limit_headers(reset_at):
                self.send_header(name, value)
        if app.cors_origin_allowed(self.path):
            self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _anthropic_rate_limited(self, exc):
        """429 (or explicit status_code such as 503) with Retry-After in Anthropic envelope."""
        status = int(getattr(exc, "status_code", 429) or 429)
        if status >= 500:
            err_type = "api_error"
        else:
            raw_type = getattr(exc, "error_type", None) or "rate_limit_error"
            err_type = "api_error" if raw_type == "server_error" else raw_type
        wait = max(1, int(getattr(exc, "wait", 60) or 60))
        text = (getattr(exc, "message", "") or
                "upstream rate limit reached for this model; retry in %ds" % wait)
        if getattr(exc, "detail", "") and not getattr(exc, "message", ""):
            text += " - " + str(exc.detail)[:200]
        reset_at = app.rate_limit_reset_at(exc) if status == 429 else None
        if status == 429:
            text += app.rate_limit_reset_note(reset_at)
        self._handle_expect_continue()
        self._discard_body()
        body = json.dumps(app.anthropic_error_obj(status, text, err_type),
                          ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Retry-After", str(wait))
        if status == 429:
            for name, value in app.rate_limit_headers(reset_at):
                self.send_header(name, value)
        if app.cors_origin_allowed(self.path):
            self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _read_chunked_body(self, max_bytes=MAX_PAYLOAD_BYTES):
        """Decode a Transfer-Encoding: chunked body into bytes.

        Some OpenAI-compatible clients stream large requests with chunked
        encoding instead of a Content-Length. Reading only Content-Length saw an
        empty body and answered 400 invalid JSON.
        """
        chunks = []
        total = 0
        while True:
            line = self.rfile.readline(65536)
            if not line:
                break
            size_field = line.split(b";", 1)[0].strip()
            if not size_field:
                continue
            try:
                size = int(size_field, 16)
            except ValueError:
                raise app.BadJSON()
            if size == 0:
                # Consume optional trailers up to the terminating blank line.
                while True:
                    trailer = self.rfile.readline(65536)
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                break
            total += size
            if total > max_bytes:
                # The current chunk has not been read. Close rather than trying
                # to parse its data as another chunk header or draining forever.
                self.close_connection = True
                self._body_consumed = True
                raise app.BodyTooLarge(total)
            remaining = size
            while remaining > 0:
                data = self.rfile.read(min(remaining, 65536))
                if not data:
                    raise app.BadJSON()
                chunks.append(data)
                remaining -= len(data)
            self.rfile.read(2)  # CRLF after the chunk data
        self._body_consumed = True
        return b"".join(chunks)

    def _decode_gzip_bounded(raw_bytes, max_bytes):
        if not raw_bytes:
            return b""
        dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
        chunks = []
        total = 0
        view = memoryview(raw_bytes)
        for pos in range(0, len(raw_bytes), 65536):
            pending = view[pos:pos + 65536]
            while pending:
                limit = max_bytes - total + 1
                block = dec.decompress(pending, limit)
                if block:
                    total += len(block)
                    if total > max_bytes:
                        raise app.BodyTooLarge(total)
                    chunks.append(block)
                pending = dec.unconsumed_tail
        while True:
            limit = max_bytes - total + 1
            tail = dec.flush(limit)
            if not tail:
                break
            total += len(tail)
            if total > max_bytes:
                raise app.BodyTooLarge(total)
            chunks.append(tail)
        if not dec.eof:
            raise app.BadJSON()
        return b"".join(chunks)

    def _read_payload(self, max_bytes=MAX_PAYLOAD_BYTES, allow_list=False):
        """Parse the request body into a dict (or a list when allow_list).
        Raises BodyTooLarge / BadJSON so every caller handles both cases the
        same way instead of each remembering to check for None.
        """
        headers = getattr(self, "headers", None)
        transfer_encoding = ((headers.get("Transfer-Encoding") if headers else "") or "").lower()
        content_encoding = ((headers.get("Content-Encoding") if headers else "") or "").lower()
        is_gzip = "gzip" in content_encoding
        try:
            if "chunked" in transfer_encoding:
                raw_bytes = self._read_chunked_body(max_bytes=max_bytes)
                if is_gzip:
                    raw_bytes = HttpTransport._decode_gzip_bounded(raw_bytes, max_bytes)
                data = json.loads(raw_bytes or b"{}") if is_gzip else json.loads(
                    raw_bytes.decode("utf-8", "replace") or "{}")
                del raw_bytes
                if isinstance(data, dict):
                    return data
                if allow_list and isinstance(data, list):
                    return data
                return {}
            length = int((headers.get("Content-Length") if headers else None) or 0)
        except (app.BodyTooLarge, app.BadJSON):
            raise
        except Exception:
            raise app.BadJSON()
        if length > max_bytes:
            raise app.BodyTooLarge(length)
        if length < 0:
            raise app.BadJSON()
        try:
            raw_bytes = self.rfile.read(length) if length else b"{}"
            # Mark the body as taken so a later error reply does not try to
            # drain the same bytes again (that read would block forever).
            # Set this BEFORE decoding UTF-8 / JSON so binary bodies (e.g.
            # multipart sent to a JSON-only route) fail immediately with 400.
            self._body_consumed = True
            if length and len(raw_bytes) != length:
                raise app.BadJSON()
            if is_gzip and length:
                raw_bytes = HttpTransport._decode_gzip_bounded(raw_bytes, max_bytes)
            data = json.loads(raw_bytes or b"{}")
            del raw_bytes
        except (app.BodyTooLarge, app.BadJSON):
            raise
        except Exception:
            raise app.BadJSON()
        if isinstance(data, dict):
            return data
        if allow_list and isinstance(data, list):
            # The account-import endpoint accepts a bare array of accounts,
            # which is the most natural shape for a hand-written file.
            return data
        return {}

    def _read_raw_body(self, max_bytes):
        """Read a request body as bytes, without JSON decoding.

        Audio uploads are multipart and are not JSON. This keeps the existing
        JSON reader untouched while applying the same Content-Length/chunked
        limits and ``_body_consumed`` marker.
        """
        if getattr(self, "_body_consumed", False):
            return b""
        transfer_encoding = (self.headers.get("Transfer-Encoding") or "").lower()
        try:
            if "chunked" in transfer_encoding:
                return self._read_chunked_body(max_bytes=max_bytes)
            length = int(self.headers.get("Content-Length") or 0)
        except (app.BodyTooLarge, app.BadJSON):
            raise
        except Exception:
            raise app.BadJSON()
        if length > max_bytes:
            raise app.BodyTooLarge(length)
        if length < 0:
            raise app.BadJSON()
        raw = b""
        try:
            if length:
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise app.BadJSON()
            self._body_consumed = True
            return raw
        except (app.BodyTooLarge, app.BadJSON):
            raise
        except Exception:
            raise app.BadJSON()

    def _normalize_image_payload(self, payload):
        """Convert unsupported vision image formats per image_format_policy.

        Runs after the body is parsed and before any route sees it, so both
        JSON data URLs and `/v1/images/edits` multipart (already turned into
        data URLs by wb_media) follow one code path. Conversion failure is a
        clear 415 instead of forwarding bytes the upstream rejects.
        """
        if not isinstance(payload, dict):
            return payload
        try:
            wb_image_format.normalize_payload(payload, app.ACCOUNTS_DIR)
        except wb_image_format.ImageConversionError as exc:
            self._error(415, str(exc), "invalid_request_error")
            return None
        return payload

    def _payload_or_error(self, allow_list=False):
        """Read the body, replying with the right error and returning None."""
        configured_mb = wb_settings.max_payload_mb(app.ACCOUNTS_DIR)
        limit = configured_mb * 1024 * 1024 if configured_mb is not None else app.MAX_PAYLOAD_BYTES
        try:
            return self._normalize_image_payload(
                self._read_payload(max_bytes=limit, allow_list=allow_list))
        except app.BodyTooLarge as exc:
            self._reject_body_after_reply = True
            message = ("payload too large (%d bytes > %d limit)"
                       % (exc.length, limit))
            if self._anthropic_route():
                self._anthropic_error(413, message, "invalid_request_error")
            else:
                self._error(413, message, "invalid_request_error")
            self._drain_rejected_body(exc.length)
            self.close_connection = True
            return None
        except app.BadJSON:
            if self._anthropic_route():
                self._anthropic_error(400, "invalid JSON body", "invalid_request_error")
            else:
                self._error(400, "invalid JSON body", "invalid_request_error")
            return None

    # ------------------------------------------------------------ MCP（JSON-RPC 工具面）

    def _empty_response(self, code):
        """回一个没有 body 的响应。MCP 的 202（通知已收到）走这里。"""
        self.send_response(code)
        self.send_header("Content-Length", "0")
        if app.cors_origin_allowed(getattr(self, "path", "") or ""):
            self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        try:
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def _capture_call(self, fn, *args):
        """跑一段既有的 REST 处理路径，把它写出的响应截获成 `(status, body)`。

        MCP 的工具参数在这里被当成 REST 请求体喂进去，于是选号、换号、计费、
        台账全部复用同一份代码——两套实现迟早会算出两套账。代价是绕过 HTTP 层，
        所以 MCP 发起的调用不会在**请求台账**里单独占一行（媒体自己的记账照旧）。
        """
        saved = self._capture
        self._capture = (None, None)
        try:
            fn(*args)
        finally:
            captured = self._capture
            self._capture = saved
        status, body = captured if isinstance(captured, tuple) else (None, None)
        if status is None:
            # 处理路径既没写响应也没报错：这属于代码缺陷，但不能让整个 MCP 端点
            # 跟着崩，回一个可诊断的 502 让调用方看到是哪一步没说话。
            return 502, {"error": {"message": "内部调用没有产生响应",
                                   "type": "server_error", "code": 502}}
        return status, body
