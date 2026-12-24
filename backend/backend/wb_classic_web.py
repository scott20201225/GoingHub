"""WebRoutes mixin for the public gateway. See wb_proxy for runtime composition."""

import json
import time
import urllib.error
import urllib.request
import uuid
import wb_realm_fallback
import wb_webtools


def initialize(runtime):
    global app
    app = runtime





class WebRoutes:
    def _messages_web_loop(self, chat_req, session_key, req_realm, explicit_realm,
                           model, want_stream, fp, t_start, web_meta):
        """Anthropic server tool 的多轮执行。

        模型自己决定搜什么：网关把声明换成同名 function，上游产出 tool call
        后本地执行、把结果喂回，再请求一轮，直到模型不再调用或达到 max_uses。
        最后把每一轮的调用与结果编回 server_tool_use / web_search_tool_result
        两个原生块，客户端看到的就是官方形状。
        """
        convo = list(chat_req.get("messages") or [])
        try:
            max_uses = int(web_meta.get("max_uses") or 5)
        except (TypeError, ValueError):
            max_uses = 5
        max_uses = max(1, min(10, max_uses))
        blocks = []
        chat_obj = None
        rounds = 0
        for round_number in range(max_uses):
            body = dict(chat_req)
            body["messages"] = convo
            body["stream"] = False
            if round_number == max_uses - 1:
                kept = [t for t in body.get("tools") or []
                        if not wb_webtools.is_internal_tool(app.tool_name_of(t))]
                if kept:
                    body["tools"] = kept
                else:
                    body.pop("tools", None)
            round_started = time.time()
            upstream, account, effort, served_realm = (
                wb_realm_fallback.open_cross_upstream(
                    body, session_key=session_key, target_realm=req_realm,
                    allow_realm_fallback=wb_realm_fallback.allow_fallback(explicit_realm),
                    **app.key_open_kwargs(getattr(self, "key_entry", None))))
            with upstream:
                chat_obj = app.aggregate_stream(upstream, model, None)
                # 每一轮都是独立的上游计费事件；按该轮真实流、账号和出口结算，
                # 不能在循环结束后只拿末轮用量记到最初的 WorkBuddy 出口。
                if not getattr(upstream, "_wb_billed_model", None) \
                        and body.get("model") != model:
                    try:
                        upstream._wb_billed_model = body.get("model")
                    except Exception:
                        pass
                try:
                    app.record_upstream_usage(
                        upstream, model, chat_obj.get("usage"), stream=False,
                        elapsed_ms=int((time.time() - round_started) * 1000), fp=fp,
                        account=account.uid if account else None,
                        realm=served_realm, key=self._key_id(), effort=effort)
                except Exception:
                    pass
            calls = app.internal_calls_from_chat(chat_obj, web_tools=True)
            if not calls:
                break
            message = (((chat_obj.get("choices") or [{}])[0]) or {}).get("message") or {}
            tool_calls = []
            tool_messages = []
            for index, call in enumerate(calls):
                call_id = "call_web_%d_%d_%d" % (int(t_start * 1000) % 1000000,
                                                 round_number, index)
                tool_calls.append({
                    "id": call_id, "type": "function",
                    "function": {"name": call.get("name"),
                                 "arguments": call.get("arguments") or "{}"},
                })
                outcome = app._execute_web_tool(
                    call.get("name"), call.get("arguments"),
                    {"key_entry": getattr(self, "key_entry", None),
                     "key_id": self._key_id(),
                     "allowed_accounts": self._key_allowed_accounts(),
                     "protocol": "anthropic",
                     "allowed_domains": web_meta.get("allowed_domains"),
                     "blocked_domains": web_meta.get("blocked_domains")})
                tool_messages.append({"role": "tool", "tool_call_id": call_id,
                                      "name": call.get("name"), "content": outcome})
                blocks.extend(app._web_blocks_from_call(call, outcome))
            convo = convo + [{"role": "assistant",
                              "content": message.get("content"),
                              "tool_calls": tool_calls}] + tool_messages
            rounds += 1

        if chat_obj is None:
            return self._anthropic_error(502, "no upstream response", "api_error")
        result = app.chat_to_messages(chat_obj)
        if blocks:
            content = result.get("content")
            result["content"] = blocks + (list(content) if isinstance(content, list) else [])
            usage = result.get("usage")
            if not isinstance(usage, dict):
                usage = {}
                result["usage"] = usage
            tool_uses = sum(1 for block in blocks
                            if block.get("type") == "server_tool_use")
            usage["server_tool_use"] = {"web_search_requests": max(1, tool_uses)}
        if not want_stream:
            return self._json(200, result)
        return self._send_anthropic_result_sse(result)

    def _send_anthropic_result_sse(self, result):
        """把已经完整的 Anthropic 消息编成 SSE，一次发完再关连接。"""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        if app.cors_origin_allowed(self.path):
            self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        usage = result.get("usage") or {}
        frames = [app.anthropic_sse_frame("message_start", {
            "message": {
                "id": result.get("id") or app._new_id("msg_"),
                "type": "message",
                "role": "assistant",
                "content": [],
                "model": result.get("model"),
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": usage.get("input_tokens") or 0,
                          "output_tokens": 0},
            }
        })]
        for index, block in enumerate(result.get("content") or []):
            kind = str(block.get("type") or "")
            if kind == "server_tool_use":
                frames.append(app.anthropic_sse_frame("content_block_start", {
                    "index": index,
                    "content_block": {"type": "server_tool_use", "id": block.get("id"),
                                      "name": block.get("name"), "input": {}},
                }))
                frames.append(app.anthropic_sse_frame("content_block_delta", {
                    "index": index,
                    "delta": {"type": "input_json_delta",
                              "partial_json": json.dumps(block.get("input") or {},
                                                         ensure_ascii=False)},
                }))
            elif kind == "text":
                frames.append(app.anthropic_sse_frame("content_block_start", {
                    "index": index, "content_block": {"type": "text", "text": ""},
                }))
                frames.append(app.anthropic_sse_frame("content_block_delta", {
                    "index": index,
                    "delta": {"type": "text_delta", "text": block.get("text") or ""},
                }))
            else:
                frames.append(app.anthropic_sse_frame("content_block_start", {
                    "index": index, "content_block": block,
                }))
            frames.append(app.anthropic_sse_frame("content_block_stop", {"index": index}))
        frames.append(app.anthropic_sse_frame("message_delta", {
            "delta": {"stop_reason": result.get("stop_reason") or "end_turn",
                      "stop_sequence": None},
            "usage": usage,
        }))
        frames.append(app.anthropic_sse_frame("message_stop", {}))
        try:
            for frame in frames:
                self.wfile.write(frame)
            self.wfile.flush()
        except Exception:
            pass
        self.close_connection = True

    def _route_gemini(self, path):
        """Gemini generateContent / streamGenerateContent。"""
        if not self._authorized():
            return
        payload = self._payload_or_error()
        if payload is None:
            return
        model, action = app._parse_gemini_path(path)
        if not model:
            return self._json(404, {"error": {"code": 404,
                                            "message": "model not found",
                                            "status": "NOT_FOUND"}})
        meta = None
        try:
            import wb_webgateway
            from wb_webgateway.protocols import gemini as gemini_proto

            registry = wb_webgateway.current()
            if registry is not None:
                cfg = wb_webgateway._config(registry)
                if cfg.get("enabled") and "gemini" in (cfg.get("inject_protocols") or []):
                    payload, meta = gemini_proto.prepare(payload, registry, cfg, {
                        "key_entry": getattr(self, "key_entry", None),
                        "key_id": self._key_id()})
            chat_body = gemini_proto.to_chat(payload, model)
        except Exception as exc:
            return self._json(500, {"error": {"code": 500, "message": str(exc),
                                            "status": "INTERNAL"}})
        chat_resp = self._call_self_chat(chat_body)
        if isinstance(chat_resp, dict) and chat_resp.get("error"):
            return self._json(502, chat_resp)
        out = gemini_proto.from_chat(chat_resp, meta, model)
        if action == "streamGenerateContent" or "alt=sse" in (self.path or ""):
            data = gemini_proto.sse_payload(out).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except Exception:
                pass
            return
        return self._json(200, out)

    def _call_self_chat(self, body):
        """把转换后的 chat 请求交给本进程的 /v1/chat/completions。"""
        port = self.server.server_address[1]
        url = "http://127.0.0.1:%d/v1/chat/completions" % port
        headers = {"Content-Type": "application/json"}
        if app._HYBRID_IPC_TOKEN:
            headers["X-WB-Internal-Token"] = app._HYBRID_IPC_TOKEN
            headers["X-WB-Client-IP"] = self.client_address[0]
        auth = self.headers.get("Authorization")
        if auth:
            headers["Authorization"] = auth
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            open_url = urllib.request.urlopen
            if app._HYBRID_IPC_TOKEN:
                open_url = urllib.request.build_opener(
                    urllib.request.ProxyHandler({}), app._NoSelfRedirect()).open
            with open_url(req, timeout=600) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            try:
                return json.loads(exc.read().decode("utf-8", "replace"))
            except Exception:
                return {"error": {"code": exc.code, "message": "chat call failed"}}
        except Exception as exc:
            return {"error": {"code": 502, "message": str(exc)}}

    def _route_web_gateway(self, path):
        """能力端点：/v1/tools/search | fetch | search_fetch。

        鉴权走既有 ``_authorized``，key 的身分随 ctx 传给 registry，
        账号白名单与按 key 限流才有依据。
        """
        if getattr(getattr(self, "server", None), "managed_panel", False) is True:
            # Only the three explicit tool endpoints can use a Go-verified API key.
            if (path not in ("/v1/tools/search", "/v1/tools/fetch", "/v1/tools/search_fetch")
                    or not getattr(self, "_hybrid_verified", False)):
                return self._error(404, "not found")
            self.key_entry = app.identify_key(self._supplied_key())
            if not self.key_entry:
                return self._error(401, "invalid API key", "invalid_request_error")
        elif not self._authorized():
            return
        started = time.monotonic()
        payload = self._payload_or_error()
        if payload is None:
            return
        try:
            import wb_webgateway
        except Exception as exc:
            return self._error(503, "web gateway unavailable (%s)" % type(exc).__name__)
        key_id = self._key_id()
        ctx = {
            "key_entry": getattr(self, "key_entry", None),
            "key_id": key_id,
        }
        status, body = wb_webgateway.handle(path, payload, ctx)
        request_id = uuid.uuid4().hex
        model = "wb-" + path.rsplit("/", 1)[-1].replace("_", "-")
        meta = {"elapsed_ms": (time.monotonic() - started) * 1000,
                "key": key_id, "kind": "web", "request_id": request_id,
                "realm": self._request_realm() or app.CURRENT_REALM}
        if 200 <= status < 300:
            app.record_usage(model, {"credit": 0}, stream=False, status=status, **meta)
        else:
            code = (body.get("error") or {}).get("code") or "web_tool_error"
            app.record_error(model, status, code, usage={"credit": 0}, **meta)
        previous_headers = self._json_extra_headers
        self._json_extra_headers = (("X-Request-Id", request_id),)
        try:
            return self._json(status, body)
        finally:
            self._json_extra_headers = previous_headers

    def _maybe_web_model(self, payload, is_messages_route):
        """伪模型：model 是 wb-search / wb-fetch / wb-search-fetch 时短路。

        返回 True 表示已经把响应写出去（成功或失败），调用方直接 return。
        这三个 id 不进别名表，也不占 chat 的并发槽：它们不发往上游模型。
        """
        if not isinstance(payload, dict):
            return False
        model = str(payload.get("model") or "").strip()
        if not model:
            return False
        try:
            import wb_webgateway

            if not wb_webgateway.is_web_model(model):
                return False
        except Exception:
            return False
        protocol = "messages" if is_messages_route else "chat"
        ctx = {"key_entry": getattr(self, "key_entry", None), "key_id": self._key_id()}
        status, body = wb_webgateway.handle_model(model, payload, protocol, ctx)
        if status != 200:
            message = (body.get("error") or {}).get("message") or "web model failed"
            if protocol == "messages":
                self._anthropic_error(status, message, "invalid_request_error")
            else:
                self._json(status, body)
            return True
        if protocol == "messages" or payload.get("stream") is not True:
            self._json(status, body)
            return True
        self._send_web_stream(model, body)
        return True

    def _send_web_stream(self, model, body):
        """伪模型的流式收尾：结果已经在手里，一次发完再关连接。"""
        try:
            import wb_webgateway.models as web_models
        except Exception:
            return self._json(200, body)
        data = web_models.sse_lines(body, model).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        if app.cors_origin_allowed(self.path):
            self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        try:
            self.wfile.write(data)
            self.wfile.flush()
        except Exception:
            pass
        self.close_connection = True
