"""ResponsesRoutes mixin for the public gateway. See wb_proxy for runtime composition."""

import json
import socket
import time
import urllib.error
import urllib.request
import wb_accounts
import wb_codearts
import wb_realm_fallback
import wb_redact
import wb_settings
from wb_usage_events import codearts_blocked_response
import wb_webtools


def initialize(runtime):
    global app
    app = runtime





class ResponsesRoutes:
    def _handle_responses(self, payload):
        """Serve /v1/responses by translating to chat completions upstream."""
        # A legacy `/responses/compact` call carries the summarization prompt in
        # the body, not a `compaction_trigger`, so it counts as compaction too.
        is_compact_path = self.path.split("?")[0].rstrip("/").endswith("/responses/compact")
        compaction = is_compact_path or app._has_compaction_trigger(payload)
        # The gateway is stateless: it keeps no store of previous responses,
        # so it cannot replay a prior turn. Silently ignoring the field would
        # answer a follow-up as if it were a fresh conversation - the client
        # gets a normal-looking reply with the context missing. Say so instead.
        # 拒绝 namespace 工具，逼 Codex fallback 成 flat 工具清单。
        # 不这样做的话，MCP／外挂工具全部会被 app 判定为不可执行。
        if payload.get("previous_response_id") and not compaction:
            return self._error(
                400,
                "previous_response_id is not supported: this gateway does not "
                "store response state. Send the full conversation in 'input' "
                "instead, or use a stateless client.",
                "invalid_request_error")
        explicit_realm = self._request_realm()
        req_realm = explicit_realm or app.CURRENT_REALM
        app.resolve_unified_model_in_payload(payload, req_realm, self)
        session_key = app.extract_session_key(self.headers, payload)
        # 工具可能在顶层，也可能整份在 input 的 additional_tools 条目里。回程
        # 的两处取值（custom_names 判定条目类型、request_meta 回显工具清单）
        # 必须和 responses_to_chat() 出站合并后的清单一致，否则两边看到的
        # 是不同工具集合，回程类型判错 → 客户端匹配不到执行器。
        all_tools = payload.get("tools")
        all_tools = list(all_tools) if isinstance(all_tools, list) else []
        all_tools.extend(app.additional_tools_from_input(payload))
        custom_names = app.custom_tool_names(all_tools)
        chat_req = app.responses_to_chat(payload, compaction=compaction)
        redact_cfg = wb_settings.prompt_redact(app.ACCOUNTS_DIR)
        redact_session = wb_redact.RedactSession(redact_cfg) if redact_cfg.get("enabled") else None
        self._redact_session = redact_session
        if redact_session is not None:
            chat_req = redact_session.redact_payload(chat_req, route="chat")
        if req_realm not in ("codearts", "raccoon"):
            app._normalize_client_effort(self, chat_req)
        ns_map = chat_req.pop("_namespace_map", None)
        # Echo these back on the response object; see chat_to_response.
        request_meta = {
            "tools": all_tools,
            "tool_choice": payload.get("tool_choice", "auto"),
            "parallel_tool_calls": payload.get("parallel_tool_calls", True),
        }
        model = payload.get("model") or "deepseek-v4.1-flash"
        want_stream = bool(payload.get("stream"))
        t_start = time.time()
        fp = app._fp_with_unified(app.prompt_fingerprint(chat_req.get("messages")), self)
        # Log the level the request will actually run at, not just what the
        # client typed: when the client omits `reasoning_effort` the gateway
        # fills in the model's default (deepseek-* get one), so a bare
        # `effort=None` reads as "no reasoning" even though it ran at `high`.
        app.log(
            "responses: model=%s stream=%s msgs=%d effort=%r -> upstream_effort=%r tools=%d/%d custom_tools=%s compaction=%s key=%s"
            % (model, want_stream, len(chat_req.get("messages") or []),
               app.client_effort_of(chat_req),
               app.upstream_effort_of(chat_req, model),
               len(chat_req.get("tools") or []), len(all_tools),
               sorted(custom_names) or "-", compaction, app.key_label(self._key_id()) or "-")
        )
        try:
            blocked = self._cross_realm_error(chat_req.get("model"), req_realm)
            if blocked:
                return self._error(400, blocked, "invalid_request_error")
            banned = self._banned_model_error(chat_req.get("model"))
            if banned:
                return self._error(400, banned, "invalid_request_error")
            key_blocked = self._key_model_error(chat_req.get("model"))
            if key_blocked:
                return self._error(400, key_blocked, "invalid_request_error")
            if req_realm == "codearts":
                return self._handle_codearts_responses(
                    chat_req, session_key, model, want_stream, compaction,
                    custom_names, request_meta, ns_map, fp, t_start)
            if req_realm == "raccoon":
                return self._handle_raccoon_responses(
                    chat_req, session_key, model, want_stream, compaction,
                    custom_names, request_meta, ns_map, fp, t_start)
            upstream, account, effort, served_realm = wb_realm_fallback.open_cross_upstream(
                chat_req, session_key=session_key, target_realm=req_realm,
                allow_realm_fallback=wb_realm_fallback.allow_fallback(explicit_realm),
                **app._inference_kwargs(self, fp, request_meta, custom_names, ns_map or compaction))
        except app.PinnedAccountError as exc:
            app.record_error(model, exc.status, exc.message[:200],
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         account=exc.account_uid, key=self._key_id())
            return self._error(exc.status, exc.message, "invalid_request_error")
        except app.ContentRejected as exc:
            app.record_error(model, 403, exc.detail[:200],
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         account=getattr(exc, "account_uid", None),
                         key=self._key_id())
            return self._error(403, "upstream 403: %s" % (exc.detail or "content rejected"),
                               "invalid_request_error")
        except app.LocalNetworkError as exc:
            app.record_error(model, 503, exc.detail[:200],
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         account=getattr(exc, "account_uid", None),
                         key=self._key_id())
            return self._error(503, "本机网络不可用：%s - 请检查本机网络/代理后重试"
                                    "（本次不计入账号熔断）" % (exc.detail or "DNS/路由失败"),
                               "invalid_request_error")
        except wb_accounts.TLSVerifyError as exc:
            app.record_error(model, 502, str(exc)[:200],
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         key=self._key_id())
            return self._error(502, str(exc), "invalid_request_error")
        except app.RateLimited as exc:
            t = time.time() - t_start
            app.record_error(model, 429, exc.detail[:200], elapsed_ms=int(t * 1000),
                         account=getattr(exc, "account_uid", None),
                         key=self._key_id())
            return self._rate_limited(exc)
        except urllib.error.HTTPError as exc:
            detail = app.read_http_error(exc, 600).decode("utf-8", "replace")
            app.maybe_dump_11_128(exc, detail, "responses", model, fp=fp,
                              stream=want_stream,
                              client_headers=getattr(self, "headers", None))
            app.record_error(model, exc.code, detail,
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         account=getattr(exc, "account_uid", None),
                         proxy_slot=getattr(exc, "proxy_slot", None),
                         proxy_exit=getattr(exc, "proxy_exit", None),
                         key=self._key_id())
            return self._error(exc.code, f"upstream {exc.code}: {detail}")
        except Exception as exc:
            return app.upstream_failure_response(self, model, exc, t_start,
                                             self._key_id())
        with upstream:
            if compaction:
                return self._responses_compaction_response(
                    upstream, model, fp, account, t_start, want_stream,
                    session_key=session_key, realm=served_realm)
            if want_stream:
                return self._responses_stream_response(
                    upstream, model, custom_names, request_meta, fp, account, t_start, ns_map,
                    base_body=chat_req, session_key=session_key, realm=served_realm,
                    effort=effort)
            return self._responses_nonstream_response(
                upstream, model, custom_names, request_meta, fp, account, t_start, ns_map,
                base_body=chat_req, session_key=session_key, realm=served_realm,
                effort=effort)

    def _responses_compaction_response(self, upstream, model, fp, account, t_start,
                                       want_stream, session_key=None, realm=None):
        """Answer Codex remote compaction v2 with one `compaction` item.

        Codex sends the full retained history plus `{"type":"compaction_trigger"}`
        and requires exactly one compaction output item in the stream; the
        provider's own compaction summary is opaque to it. The upstream is a
        plain Chat Completions API, so the gateway asks for the handoff summary
        itself (see COMPACTION_PROMPT) and hands it back in `encrypted_content`.
        Returning ordinary text here makes Codex report `got 0 compaction output
        items` and keeps the uncompacted history, which is how a long thread
        walks past the model's window.
        """
        try:
            chat_obj = app.aggregate_stream(upstream, model, None)
        except wb_codearts.CodeArtsContentBlocked as exc:
            return codearts_blocked_response(
                self, model, exc, t_start, self._key_id(), protocol="responses")
        except Exception as exc:
            app.record_error(model, 502, "compaction failed: %s" % exc,
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         account=account.uid, key=self._key_id())
            return self._error(502, "upstream stream error: %s" % exc)
        choice = (chat_obj.get("choices") or [{}])[0]
        summary = str((choice.get("message") or {}).get("content") or "").strip()
        if not summary:
            app.record_error(model, 502, "compaction produced no summary",
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         account=account.uid, usage=chat_obj.get("usage"),
                         stream=False, fp=fp, outcome="failed", key=self._key_id())
            return self._error(
                502, "compaction produced no summary (the model returned no text); retry")
        wall = int((time.time() - t_start) * 1000)
        app.record_upstream_usage(upstream, model, chat_obj.get("usage"), stream=False,
                              elapsed_ms=wall, fp=fp, account=account.uid,
                              key=self._key_id())
        item = {
            "id": app._new_id("cmp_"),
            "type": "compaction",
            "encrypted_content": app._encode_compaction_summary(summary),
        }
        usage = app._responses_usage(chat_obj.get("usage")) or {}
        if not want_stream:
            obj = {
                "id": app._new_id("resp_"),
                "object": "response",
                "created_at": int(time.time()),
                "status": "completed",
                "model": model,
                "output": [item],
                "output_text": "",
                "metadata": {},
                "usage": usage,
            }
            return self._json(200, obj)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        if app.cors_origin_allowed(self.path):
            self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        resp_id = app._new_id("resp_")
        seq = 0

        def ev(etype, payload):
            nonlocal seq
            seq += 1
            data = {"type": etype, "sequence_number": seq}
            data.update(payload)
            body = json.dumps(data, ensure_ascii=False)
            return ("event: " + etype + chr(10) + "data: " + body
                    + chr(10) + chr(10)).encode("utf-8")

        base = {
            "id": resp_id,
            "object": "response",
            "created_at": int(time.time()),
            "model": model,
            "output": [item],
            "output_text": "",
            "metadata": {},
        }
        try:
            self.wfile.write(ev("response.created", {"response": dict(base, status="in_progress", output=[])}))
            self.wfile.write(ev("response.in_progress", {"response": dict(base, status="in_progress", output=[])}))
            # Codex's remote-compaction collector only reads output_item.done;
            # an `added` frame for this item would hand it an empty summary.
            self.wfile.write(ev("response.output_item.done", {"output_index": 0, "item": item}))
            self.wfile.write(ev("response.completed", {
                "response": dict(base, status="completed",
                                 usage=usage or {"input_tokens": 0, "output_tokens": 0}),
            }))
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def _responses_stream_response(self, upstream, model, custom_names, request_meta, fp, account, t_start, namespace_map=None, base_body=None, session_key=None, realm=None, effort=None):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        if app.cors_origin_allowed(self.path):
            self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        holder = {"usage": None, "custom_names": custom_names,
                  "request_meta": request_meta,
                  "namespace_map": namespace_map,
                  "base_body": base_body,
                  "base_messages": (base_body or {}).get("messages"),
                  "session_key": session_key,
                  "realm": realm}
        first_ms = None
        out_buf = []
        heartbeat = app.SSEHeartbeat(
            lambda data: (self.wfile.write(data), self.wfile.flush()))

        def flush_out():
            if out_buf:
                heartbeat.write(b"".join(out_buf))
                del out_buf[:]

        try:
            with heartbeat:
                # 一轮跑完如果模型要的是 web_search / web_fetch，就由反代
                # 执行、把结果喂回去再跑一轮。客户端从头到尾只看到一则连续的回应。
                rounds = 0
                total_usage = None
                while True:
                    holder.pop("internal_calls", None)
                    holder.pop("reasoning_content", None)
                    holder.pop("suppress_completion", None)
                    holder["suppress_lifecycle"] = rounds > 0
                    redact_session = getattr(self, "_redact_session", None)
                    redact_restorers = {}
                    disconnect = app.Handler._ChatDisconnect(
                        getattr(self, "connection", None), upstream)

                    def before_read(_disc=disconnect):
                        flush_out()
                        if _disc.cancelled or (not isinstance(_disc.sock, socket.socket)
                                and isinstance(_disc.client, socket.socket) and _disc._gone()):
                            raise ConnectionAbortedError("responses client disconnected")

                    with disconnect:
                        for frame in app.stream_responses_events(
                                upstream, model, holder, before_read=before_read):
                            if first_ms is None:
                                first_ms = int((time.time() - t_start) * 1000)
                            cleaned_frame = app.clean_responses_frame(frame)
                            if redact_session is not None and redact_session.has_entries():
                                cleaned_frame = wb_redact.restore_sse_frame(redact_session, cleaned_frame, redact_restorers)
                            out_buf.append(cleaned_frame)
                        flush_out()
                    # 每一轮的 token 都是真的花掉的，记帐要加总
                    total_usage = app.sum_usage(total_usage, holder.get("usage"))
                    internal = holder.get("internal_calls") or []
                    if not internal:
                        break
                    rounds += 1
                    # 用完就收回工具，让模型自己收尾；这里不合成任何事件。
                    give_up = rounds > wb_webtools.MAX_WEB_ROUNDS
                    try:
                        upstream.close()
                    except Exception:
                        pass
                    upstream, account, _ = app.follow_up_with_tool_results(
                        internal, holder, model, session_key, t_start, drop_tools=give_up,
                        reasoning_content=holder.get("reasoning_content"),
                        **app.key_open_kwargs(getattr(self, "key_entry", None)))
                if total_usage:
                    holder["usage"] = total_usage
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            wall = int((time.time() - t_start) * 1000)
            app.record_upstream_usage(upstream, model, holder.get("usage"), stream=True, elapsed_ms=wall,
                         ttft_ms=first_ms,
                         gen_ms=(wall - first_ms) if first_ms is not None else None,
                         fp=fp, account=account.uid, realm=realm,
                         outcome="client_aborted", key=self._key_id(), effort=effort)
            return
        except wb_codearts.CodeArtsContentBlocked as exc:
            try:
                if out_buf:
                    self.wfile.write(b"".join(out_buf))
                    self.wfile.flush()
                    del out_buf[:]
            except Exception:
                pass
            return codearts_blocked_response(
                self, model, exc, t_start, self._key_id(), protocol="responses",
                streaming=True, usage=holder.get("usage"), first_ms=first_ms)
        except Exception as exc:
            try:
                if out_buf:
                    self.wfile.write(b"".join(out_buf))
                    self.wfile.flush()
                    del out_buf[:]
            except Exception:
                pass
            wall = int((time.time() - t_start) * 1000)
            app.record_error(model, 502, "stream aborted: %s" % exc,
                         elapsed_ms=wall, account=account.uid,
                         usage=holder.get("usage"), stream=True,
                         ttft_ms=first_ms,
                         gen_ms=(wall - first_ms) if first_ms is not None else None,
                         fp=fp, outcome="upstream_aborted", realm=realm,
                         key=self._key_id())
            try:
                self.wfile.write(app.responses_stream_error_frame(
                    "upstream stream aborted: %s" % exc))
                self.wfile.flush()
            except Exception:
                pass
            return
        else:
            wall = int((time.time() - t_start) * 1000)
            if holder.get("failed"):
                app.record_error(
                    model, holder.get("error_status", 502),
                    "upstream responses stream returned an error frame",
                    elapsed_ms=wall, account=account.uid,
                    usage=holder.get("usage"), stream=True,
                    ttft_ms=first_ms,
                    gen_ms=(wall - first_ms) if first_ms is not None else None,
                    fp=fp, outcome="failed", realm=realm,
                    key=self._key_id())
            elif holder.get("abnormal_finish_reason"):
                abn = holder["abnormal_finish_reason"]
                app.record_upstream_usage(
                    upstream, model, holder.get("usage"), stream=True, elapsed_ms=wall,
                    ttft_ms=first_ms,
                    gen_ms=(wall - first_ms) if first_ms is not None else None,
                    fp=fp, account=account.uid, realm=realm,
                    outcome=("failed" if abn == "error" else "upstream_aborted"),
                    key=self._key_id(), effort=effort)
            else:
                app.record_upstream_usage(upstream, model, holder.get("usage"), stream=True, elapsed_ms=wall,
                             ttft_ms=first_ms,
                             gen_ms=(wall - first_ms) if first_ms is not None else None,
                             fp=fp, account=account.uid, realm=realm,
                             key=self._key_id(), effort=effort,
                             outcome=("failed" if holder.get("empty_reasoning") else "completed"))
        finally:
            # 代跑多轮时 upstream 会被换掉，外层的 with 只认得最开始那一条，
            # 最后一条要在这里收掉。
            try:
                upstream.close()
            except Exception:
                pass
        return

    def _responses_nonstream_response(self, upstream, model, custom_names, request_meta, fp, account, t_start, namespace_map=None, base_body=None, session_key=None, realm=None, effort=None, allow_web_tools=True):
        # 跟串流那条一样：客户端宣告 web_search / web_fetch 时由反代代跑。
        # 中间那几轮对客户端不可见，最后才组成一个 Responses 物件回传；不这样
        # 做的话 web_search 的 function_call 会直接漏给客户端，客户端只会回
        # 一句 unsupported call。
        sources = []
        rounds = 0
        # 开关关闭时不拦同名呼叫：那是客户端自己的工具。
        # CodeArts 出口没有 wb-hub 的 web_search/web_fetch 代跑，调用方传 False。
        web_tools = app.web_tools_active(base_body) if allow_web_tools else False
        holder = {"base_messages": (base_body or {}).get("messages"),
                  "base_body": base_body, "realm": realm,
                  "web_sources": sources}
        original = upstream
        try:
            while True:
                try:
                    chat_obj = app.aggregate_stream(upstream, model, None)
                    redact_session = getattr(self, "_redact_session", None)
                    if redact_session is not None and redact_session.has_entries():
                        redact_session.restore_chat_response(chat_obj)
                except wb_codearts.CodeArtsContentBlocked as exc:
                    return codearts_blocked_response(
                        self, model, exc, t_start, self._key_id(), protocol="responses")
                except Exception as exc:
                    status = 400 if isinstance(exc, app.StreamRequestError) else 502
                    app.record_error(model, status, str(exc),
                                 elapsed_ms=int((time.time() - t_start) * 1000),
                                 account=account.uid, realm=realm, key=self._key_id())
                    return self._error(status, f"upstream stream error: {exc}",
                                       "invalid_request_error" if status == 400 else "server_error")
                calls = app.internal_calls_from_chat(chat_obj, web_tools=web_tools)
                if not calls:
                    break
                rounds += 1
                give_up = rounds > wb_webtools.MAX_WEB_ROUNDS
                try:
                    upstream.close()
                except Exception:
                    pass
                round_message = ((chat_obj.get("choices") or [{}])[0].get("message") or {})
                try:
                    upstream, account, _ = app.follow_up_with_tool_results(
                        calls, holder, model, session_key, t_start, drop_tools=give_up,
                        reasoning_content=round_message.get("reasoning_content"),
                        **app.key_open_kwargs(getattr(self, "key_entry", None)))
                except Exception as exc:
                    app.record_error(model, 502, "web tool follow-up failed: %s" % exc,
                                 elapsed_ms=int((time.time() - t_start) * 1000),
                                 account=account.uid, realm=realm, key=self._key_id())
                    return self._error(502, "web tool follow-up failed: %s" % exc)
                sources = holder.get("web_sources") or sources
            wall = int((time.time() - t_start) * 1000)
            result = app.chat_to_response(chat_obj, model, custom_names, request_meta, namespace_map,
                                      sources=sources)
            if app.reasoning_only_response(result):
                app.record_error(model, 502, "upstream returned reasoning without output text",
                             elapsed_ms=wall, account=account.uid,
                             usage=chat_obj.get("usage"), stream=False,
                             fp=fp, outcome="empty_reasoning", realm=realm,
                             key=self._key_id())
                return self._error(
                    502, "upstream returned reasoning without output text; retry")
            app.record_upstream_usage(upstream, model, chat_obj.get("usage"), stream=False, elapsed_ms=wall, fp=fp,
                         account=account.uid, realm=realm, key=self._key_id(),
                         effort=effort)
        finally:
            # The outer context manager only closes the original response.
            if upstream is not original:
                try:
                    upstream.close()
                except Exception:
                    pass
        return self._json(200, result)
