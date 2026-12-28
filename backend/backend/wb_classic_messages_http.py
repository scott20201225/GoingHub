"""MessagesRoutes mixin for the public gateway. See wb_proxy for runtime composition."""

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


def initialize(runtime):
    global app
    app = runtime





class MessagesRoutes:
    def _handle_messages_count_tokens(self, payload):
        """Best-effort Anthropic count_tokens endpoint.

        The WorkBuddy upstream has no Anthropic tokenizer. This estimate uses
        the same CJK-aware estimator as the gateway's own accounting and keeps
        the native response shape; it is intentionally not presented as an
        official model-token count.
        """
        try:
            chat = app.messages_to_chat(payload)
        except ValueError as exc:
            return self._anthropic_error(400, str(exc), "invalid_request_error")
        return self._json(200, {"input_tokens": app._anthropic_estimate_chat_tokens(chat)})

    def _handle_messages(self, payload):
        """Serve an Anthropic Messages request through the chat pipeline."""
        explicit_realm = self._request_realm()
        req_realm = explicit_realm or app.CURRENT_REALM
        app.resolve_unified_model_in_payload(payload, req_realm, self)
        web_meta = None
        try:
            import wb_webgateway

            payload, web_meta = wb_webgateway.prepare_anthropic(
                payload, {"key_entry": getattr(self, "key_entry", None),
                          "key_id": self._key_id()})
        except Exception as exc:
            app.log("web gateway: anthropic prepare failed: %s" % exc,
                level="WARN", tag="webgateway")
        try:
            chat_req = app.messages_to_chat(payload)
        except ValueError as exc:
            return self._anthropic_error(400, str(exc), "invalid_request_error")
        redact_cfg = wb_settings.prompt_redact(app.ACCOUNTS_DIR)
        redact_session = wb_redact.RedactSession(redact_cfg) if redact_cfg.get("enabled") else None
        self._redact_session = redact_session
        if redact_session is not None:
            chat_req = redact_session.redact_payload(chat_req, route="chat")
        if req_realm not in ("codearts", "raccoon"):
            app._normalize_client_effort(self, chat_req)
        model = chat_req.get("model") or "unknown"
        want_stream = bool(chat_req.get("stream"))
        session_key = app.extract_session_key(self.headers, chat_req)
        if not session_key:
            # 单发调用（stream=false、msgs<=3）：亲和键不含易变的首条 user 文本，
            # 否则每次都是「新会话」，被 affinity_route 轮询换号，而上游 prompt
            # cache 是按账号存的 —— 换一个号就整段重付一次。
            session_key = app.msgstat_affinity_key(self._key_id(), chat_req)
            if not session_key:
                # 真会话（流式 / 已续轮）仍走前缀亲和，顺手把第 2 轮绑定过继。
                app.prebind_prefix_second_turn(chat_req)
        t_start = time.time()
        fp = app._fp_with_unified(app.prompt_fingerprint(chat_req.get("messages")), self)
        try:
            client_ip = self.client_address[0] if self.client_address else ""
        except Exception:
            client_ip = ""
        app.log("messages: model=%s stream=%s msgs=%d effort=%r tools=%d key=%s"
            % (model, want_stream, len(chat_req.get("messages") or []),
               chat_req.get("reasoning_effort"), len(chat_req.get("tools") or []),
               app.key_label(self._key_id()) or "-"))
        try:
            blocked = self._cross_realm_error(chat_req.get("model"), req_realm)
            if blocked:
                return self._anthropic_error(400, blocked, "invalid_request_error")
            banned = self._banned_model_error(chat_req.get("model"))
            if banned:
                return self._anthropic_error(400, banned, "invalid_request_error")
            key_blocked = self._key_model_error(chat_req.get("model"))
            if key_blocked:
                return self._anthropic_error(400, key_blocked, "invalid_request_error")
            if req_realm == "codearts":
                return self._handle_codearts_messages(
                    chat_req, session_key, model, want_stream, fp, t_start)
            if req_realm == "raccoon":
                return self._handle_raccoon_messages(
                    chat_req, session_key, model, want_stream, fp, t_start)
            if web_meta and web_meta.get("multi"):
                return self._messages_web_loop(
                    chat_req, session_key, req_realm, explicit_realm, model,
                    want_stream, fp, t_start, web_meta)
            upstream, account, effort, served_realm = wb_realm_fallback.open_cross_upstream(
                chat_req, session_key=session_key, target_realm=req_realm,
                allow_realm_fallback=wb_realm_fallback.allow_fallback(explicit_realm),
                **app._inference_kwargs(self, fp, unsupported=web_meta))
        except app.PinnedAccountError as exc:
            app.record_error(model, exc.status, exc.message[:200],
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         account=exc.account_uid, key=self._key_id())
            return self._anthropic_error(exc.status, exc.message)
        except app.ContentRejected as exc:
            app.record_error(model, 403, exc.detail[:200],
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         account=getattr(exc, "account_uid", None),
                         key=self._key_id())
            return self._anthropic_error(403, "upstream 403: %s" %
                                          (exc.detail or "content rejected"),
                                          "permission_error")
        except app.LocalNetworkError as exc:
            app.record_error(model, 503, exc.detail[:200],
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         account=getattr(exc, "account_uid", None),
                         key=self._key_id())
            return self._anthropic_error(503, "本机网络不可用：%s - 请检查本机网络/代理后重试"
                                              "（本次不计入账号熔断）"
                                              % (exc.detail or "DNS/路由失败"),
                                         "api_error")
        except wb_accounts.TLSVerifyError as exc:
            app.record_error(model, 502, str(exc)[:200],
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         key=self._key_id())
            return self._anthropic_error(502, str(exc), "api_error")
        except app.RateLimited as exc:
            app.record_error(model, 429, exc.detail[:200],
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         account=getattr(exc, "account_uid", None),
                         key=self._key_id())
            return self._anthropic_rate_limited(exc)
        except urllib.error.HTTPError as exc:
            try:
                detail = app.read_http_error(exc, 600).decode("utf-8", "replace")
            except Exception:
                detail = str(exc)
            app.maybe_dump_11_128(exc, detail, "messages", model, fp=fp,
                              stream=want_stream,
                              client_headers=getattr(self, "headers", None))
            app.record_error(model, exc.code, detail,
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         account=getattr(exc, "account_uid", None),
                         proxy_slot=getattr(exc, "proxy_slot", None),
                         proxy_exit=getattr(exc, "proxy_exit", None),
                         key=self._key_id())
            return self._anthropic_error(exc.code,
                                         "upstream %s: %s" % (exc.code, detail))
        except wb_codearts.CodeArtsContentBlocked as exc:
            return codearts_blocked_response(
                self, model, exc, t_start, self._key_id(), protocol="messages")
        except Exception as exc:
            message = str(exc)
            # 池空的真实文案是 "no usable account for realm ..."；只匹配
            # "no account" 永远命中不了，会把该等的 503 报成该查的 502。
            status = 503 if message.startswith("no usable account") else 502
            app.record_error(model, status, message,
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         account=getattr(exc, "account_uid", None),
                         key=self._key_id())
            if status == 503:
                message += " - add or enable one at the dashboard (/)"
            return self._anthropic_error(status, message)
        with upstream:
            if want_stream:
                return self._messages_stream_response(
                    upstream, model, fp, account, t_start,
                    base_body=chat_req, session_key=session_key,
                    realm=served_realm, effort=effort, web_meta=web_meta)
            return self._messages_nonstream_response(
                upstream, model, fp, account, t_start,
                base_body=chat_req, session_key=session_key,
                realm=served_realm, effort=effort, web_meta=web_meta)

    def _messages_nonstream_response(self, upstream, model, fp, account, t_start,
                                     base_body=None, session_key=None, realm=None,
                                     effort=None, web_meta=None):
        try:
            chat_obj = app.aggregate_stream(upstream, model, None)
            redact_session = getattr(self, "_redact_session", None)
            if redact_session is not None and redact_session.has_entries():
                redact_session.restore_chat_response(chat_obj)
            result = app.chat_to_messages(chat_obj)
            if web_meta:
                try:
                    import wb_webgateway.protocols.anthropic as web_anthropic

                    result = web_anthropic.decorate_message(result, web_meta)
                except Exception:
                    pass
            wall = int((time.time() - t_start) * 1000)
            app.record_upstream_usage(upstream, model, chat_obj.get("usage"), stream=False, elapsed_ms=wall,
                         fp=fp, account=account.uid, realm=realm,
                         key=self._key_id(), effort=effort)
            return self._json(200, result)
        except wb_codearts.CodeArtsContentBlocked as exc:
            return codearts_blocked_response(
                self, model, exc, t_start, self._key_id(), protocol="messages")
        except Exception as exc:
            wall = int((time.time() - t_start) * 1000)
            status = 400 if isinstance(exc, app.StreamRequestError) else 502
            app.record_error(model, status, "messages upstream error: %s" % exc,
                         elapsed_ms=wall, account=account.uid, realm=realm,
                         key=self._key_id())
            return self._anthropic_error(status, "upstream stream error: %s" % exc)
        finally:
            try:
                upstream.close()
            except Exception:
                pass

    def _messages_stream_response(self, upstream, model, fp, account, t_start,
                                  base_body=None, session_key=None, realm=None,
                                  session_meta=None, effort=None, web_meta=None):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        if app.cors_origin_allowed(self.path):
            self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        holder = {"usage": None}
        first_ms = None
        out_buf = []
        heartbeat = app.SSEHeartbeat(
            lambda data: (self.wfile.write(data), self.wfile.flush()))

        def flush_out():
            if out_buf:
                heartbeat.write(b"".join(out_buf))
                del out_buf[:]

        disconnect = app.Handler._ChatDisconnect(
            getattr(self, "connection", None), upstream)

        def before_read():
            flush_out()
            if disconnect.cancelled or (not isinstance(disconnect.sock, socket.socket)
                    and isinstance(disconnect.client, socket.socket) and disconnect._gone()):
                raise ConnectionAbortedError("messages client disconnected")

        try:
            redact_session = getattr(self, "_redact_session", None)
            redact_restorers = {}
            with heartbeat, disconnect:
                for frame in app.stream_messages_events(
                        upstream, model, holder, web_meta=web_meta, before_read=before_read):
                    if first_ms is None:
                        first_ms = int((time.time() - t_start) * 1000)
                    if redact_session is not None and redact_session.has_entries():
                        frame = wb_redact.restore_sse_frame(redact_session, frame, redact_restorers)
                    out_buf.append(frame)
                flush_out()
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
                self, model, exc, t_start, self._key_id(), protocol="messages",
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
            app.record_error(model, 502, "messages stream aborted: %s" % exc,
                         elapsed_ms=wall, account=account.uid,
                         usage=holder.get("usage"), stream=True,
                         ttft_ms=first_ms, fp=fp, outcome="upstream_aborted",
                         realm=realm, key=self._key_id())
            try:
                heartbeat.write(app.anthropic_sse_frame("error", {
                    "error": {"type": "api_error", "message": str(exc)}}))
            except Exception:
                pass
            return
        else:
            wall = int((time.time() - t_start) * 1000)
            if holder.get("failed"):
                app.record_error(
                    model, holder.get("error_status", 502),
                    "upstream messages stream returned an error frame",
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
                             key=self._key_id(), effort=effort)
        finally:
            try:
                upstream.close()
            except Exception:
                pass
        return
