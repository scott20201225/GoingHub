"""ProviderRoutes mixin for the public gateway. See wb_proxy for runtime composition."""

import time
import wb_codearts
import wb_raccoon
import wb_realm_fallback
from wb_usage_events import codearts_blocked_response


def initialize(runtime):
    global app
    app = runtime





class ProviderRoutes:
    def _open_codearts_chat(self, payload, session_key):
        """选号并打开 CodeArts 的 SSE 上游；返回 (stream, account, model, effort)。"""
        cfg = wb_codearts.load_config(app.ACCOUNTS_DIR)
        if not wb_codearts.configured_config(cfg):
            # 本地配置问题，按 400 回：502 会让人以为上游坏了。
            raise wb_codearts.CodeArtsBadRequest(
                "CodeArts 出口未启用：请到设置页打开「启用 CodeArts 出口」。")
        body = wb_codearts.build_chat_body(payload, session_key)
        stream, account, model = wb_codearts.open_chat(
            cfg, body, session_key, allowed_accounts=self._key_allowed_accounts())
        # 上游实际采用的思考强度（build_chat_body 已按模型校验/归一化），
        # 供 usage 记录与面板「推理强度」列展示；客户端没给就是空串。
        effort = str(body.get("reasoning_effort") or "").strip().lower()
        return stream, account, model, effort

    def _codearts_error(self, model, exc, t_start, realm):
        """把 CodeArts 异常落一条用量行，再回一个可读的 OpenAI 错误。"""
        elapsed = int((time.time() - t_start) * 1000)
        if isinstance(exc, wb_codearts.CodeArtsContentBlocked):
            return codearts_blocked_response(self, model, exc, t_start, self._key_id())
        err_type = "invalid_request_error"
        reset_at = None
        if isinstance(exc, wb_codearts.CodeArtsBadRequest):
            status = 400
        elif isinstance(exc, wb_codearts.CodeArtsAuthError):
            status = 502
        elif isinstance(exc, wb_codearts.CodeArtsNotFound):
            status = 409
        elif isinstance(exc, wb_codearts.CodeArtsConflict):
            status = 409
        elif isinstance(exc, wb_codearts.CodeArtsBusy):
            # 账号都在忙，不是「没有账号」这种配置错误：429 + reset_at 让
            # 客户端（DSH 的 retryPolicy 会据此重试）短暂退避，而不是把整轮
            # 运行判死。
            status, err_type = 429, "rate_limit_error"
            reset_at = time.time() + 2
        elif isinstance(exc, wb_codearts.CodeArtsError) and exc.status == 429:
            status, err_type = 429, "rate_limit_error"
            reset_at = getattr(exc, "reset_at", None)
        elif isinstance(exc, wb_codearts.CodeArtsError) and exc.status in (400, 422):
            status = 400
        else:
            status = 502
        app.record_error(model, status, str(exc)[:200], elapsed_ms=elapsed,
                     realm=realm, key=self._key_id())
        return self._error(status, str(exc), err_type, reset_at=reset_at)

    def _handle_codearts_chat(self, payload, session_key, realm):
        """`/v1/chat/completions` 的 CodeArts 分支。"""
        model = payload.get("model") or "glm-5.2"
        want_stream = bool(payload.get("stream"))
        t_start = time.time()
        fp = app._fp_with_unified(app.prompt_fingerprint(payload.get("messages")), self)
        try:
            upstream, account, effort, served_realm = (
                wb_realm_fallback.open_cross_upstream(
                    payload, session_key=session_key, target_realm="codearts",
                    allow_realm_fallback=wb_realm_fallback.allow_fallback_for(self),
                    allowed_accounts=self._key_allowed_accounts(),
                    primary_opener=lambda: self._open_codearts_chat(payload, session_key)))
        except wb_codearts.CodeArtsError as exc:
            return self._codearts_error(model, exc, t_start, realm)
        except app.RateLimited as exc:
            return self._rate_limited(exc)
        except Exception as exc:
            return app.upstream_failure_response(self, model, exc, t_start,
                                             self._key_id())
        app.log("codearts chat: model=%s stream=%s msgs=%d realm=%s key=%s"
            % (model, want_stream, len(payload.get("messages") or []),
               served_realm, app.key_label(self._key_id()) or "-"))
        with upstream:
            if want_stream:
                return self._chat_stream_response(
                    upstream, model, fp, account, t_start, effort=effort,
                    realm=served_realm)
            return self._chat_nonstream_response(
                upstream, model, fp, account, t_start, effort=effort,
                realm=served_realm)

    def _handle_codearts_responses(self, chat_req, session_key, model, want_stream,
                                   compaction, custom_names, request_meta, ns_map,
                                   fp, t_start):
        """`/v1/responses` 的 CodeArts 分支。"""
        try:
            upstream, account, effort, served_realm = (
                wb_realm_fallback.open_cross_upstream(
                    chat_req, session_key=session_key, target_realm="codearts",
                    allow_realm_fallback=wb_realm_fallback.allow_fallback_for(self),
                    allowed_accounts=self._key_allowed_accounts(),
                    primary_opener=lambda: self._open_codearts_chat(chat_req, session_key)))
        except wb_codearts.CodeArtsError as exc:
            return self._codearts_error(model, exc, t_start, "codearts")
        except app.RateLimited as exc:
            return self._rate_limited(exc)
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
                    upstream, model, custom_names, request_meta, fp, account,
                    t_start, ns_map, base_body=chat_req, session_key=session_key,
                    realm=served_realm, effort=effort)
            return self._responses_nonstream_response(
                upstream, model, custom_names, request_meta, fp, account,
                t_start, ns_map, base_body=chat_req, session_key=session_key,
                realm=served_realm, effort=effort, allow_web_tools=False)

    def _codearts_anthropic_error(self, model, exc, t_start, realm):
        if isinstance(exc, wb_codearts.CodeArtsContentBlocked):
            return codearts_blocked_response(
                self, model, exc, t_start, self._key_id(), protocol="messages")
        reset_at = None
        if isinstance(exc, wb_codearts.CodeArtsBadRequest):
            status, etype = 400, "invalid_request_error"
        elif isinstance(exc, (wb_codearts.CodeArtsNotFound,
                              wb_codearts.CodeArtsConflict)):
            status, etype = 409, "invalid_request_error"
        elif isinstance(exc, wb_codearts.CodeArtsBusy):
            status, etype = 429, "rate_limit_error"
            reset_at = time.time() + 2
        elif isinstance(exc, wb_codearts.CodeArtsError) and exc.status == 429:
            status, etype = 429, "rate_limit_error"
            reset_at = getattr(exc, "reset_at", None)
        elif isinstance(exc, wb_codearts.CodeArtsError) and exc.status in (400, 422):
            # 上游 422（参数/模型被拒）是「这个请求不对」，换账号也修不好，
            # 报成 502 只会让客户端盲重试。
            status, etype = 400, "invalid_request_error"
        else:
            status, etype = 502, "api_error"
        app.record_error(model, status, str(exc)[:200],
                     elapsed_ms=int((time.time() - t_start) * 1000),
                     realm=realm, key=self._key_id())
        return self._anthropic_error(status, str(exc), etype, reset_at=reset_at)

    def _handle_codearts_messages(self, chat_req, session_key, model, want_stream,
                                  fp, t_start):
        """Anthropic Messages 的 CodeArts 分支。"""
        try:
            upstream, account, effort, served_realm = (
                wb_realm_fallback.open_cross_upstream(
                    chat_req, session_key=session_key, target_realm="codearts",
                    allow_realm_fallback=wb_realm_fallback.allow_fallback_for(self),
                    allowed_accounts=self._key_allowed_accounts(),
                    primary_opener=lambda: self._open_codearts_chat(chat_req, session_key)))
        except wb_codearts.CodeArtsError as exc:
            return self._codearts_anthropic_error(model, exc, t_start, "codearts")
        except app.RateLimited as exc:
            return self._anthropic_rate_limited(exc)
        except Exception as exc:
            # 这条路径以前既不判状态码也不记用量：池空被报成 502，运营者从
            # usage.jsonl 里根本看不到这次失败。
            message = str(exc)
            upstream_code = getattr(exc, "code", None)
            if upstream_code in (400, 422):
                detail = ""
                try:
                    raw = app.read_http_error(exc, 300)
                    detail = (raw.decode("utf-8", "replace")
                              if isinstance(raw, (bytes, bytearray)) else str(raw or ""))
                except Exception:
                    detail = ""
                app.record_error(model, 400, message,
                             elapsed_ms=int((time.time() - t_start) * 1000),
                             account=getattr(exc, "account_uid", None),
                             key=self._key_id(), realm="codearts")
                return self._anthropic_error(
                    400, "upstream rejected the request: %s%s"
                    % (message, (" - " + detail.strip()) if detail.strip() else ""),
                    "invalid_request_error")
            status = 503 if message.startswith("no usable account") else 502
            app.record_error(model, status, message,
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         account=getattr(exc, "account_uid", None),
                         key=self._key_id(), realm="codearts")
            if status == 503:
                message += " - add or enable one at the dashboard (/)"
            return self._anthropic_error(status, message, "api_error")
        with upstream:
            if want_stream:
                return self._messages_stream_response(
                    upstream, model, fp, account, t_start, base_body=chat_req,
                    session_key=session_key, realm=served_realm, effort=effort)
            return self._messages_nonstream_response(
                upstream, model, fp, account, t_start, base_body=chat_req,
                session_key=session_key, realm=served_realm, effort=effort)

    def _open_raccoon_chat(self, payload, session_key):
        cfg = wb_raccoon.load_config(app.ACCOUNTS_DIR)
        if not wb_raccoon.configured_config(cfg):
            raise wb_raccoon.RaccoonBadRequest(
                "小浣熊出口未启用：请到设置页打开「启用小浣熊出口」。")
        body, turn_title = wb_raccoon.build_chat_body(payload, cfg)
        stream, account, model = wb_raccoon.open_chat(
            cfg, body, session_key, allowed_accounts=self._key_allowed_accounts(),
            turn_title=turn_title)
        return stream, account, model, ""

    def _raccoon_error(self, model, exc, t_start, realm):
        elapsed = int((time.time() - t_start) * 1000)
        err_type = "invalid_request_error"
        reset_at = None
        if isinstance(exc, wb_raccoon.RaccoonBadRequest):
            status = 400
        elif isinstance(exc, wb_raccoon.RaccoonAuthError):
            status = 502
        elif isinstance(exc, (wb_raccoon.RaccoonNotFound, wb_raccoon.RaccoonConflict)):
            status = 409
        elif isinstance(exc, wb_raccoon.RaccoonBusy):
            status, err_type = 429, "rate_limit_error"
            reset_at = time.time() + 2
        elif isinstance(exc, wb_raccoon.RaccoonError) and exc.status == 429:
            status, err_type = 429, "rate_limit_error"
        elif isinstance(exc, wb_raccoon.RaccoonError) and exc.status in (400, 422):
            status = 400
        else:
            status = 502
        app.record_error(model, status, str(exc)[:200], elapsed_ms=elapsed,
                     realm=realm, key=self._key_id())
        return self._error(status, str(exc), err_type, reset_at=reset_at)

    def _handle_raccoon_chat(self, payload, session_key, realm):
        model = payload.get("model") or wb_raccoon.DEFAULT_MODEL
        want_stream = bool(payload.get("stream"))
        t_start = time.time()
        fp = app._fp_with_unified(app.prompt_fingerprint(payload.get("messages")), self)
        try:
            upstream, account, effort, served_realm = (
                wb_realm_fallback.open_cross_upstream(
                    payload, session_key=session_key, target_realm="raccoon",
                    allow_realm_fallback=wb_realm_fallback.allow_fallback_for(self),
                    allowed_accounts=self._key_allowed_accounts(),
                    primary_opener=lambda: self._open_raccoon_chat(payload, session_key)))
        except wb_raccoon.RaccoonError as exc:
            return self._raccoon_error(model, exc, t_start, realm)
        except app.RateLimited as exc:
            return self._rate_limited(exc)
        except Exception as exc:
            return app.upstream_failure_response(self, model, exc, t_start,
                                             self._key_id())
        app.log("raccoon chat: model=%s stream=%s msgs=%d realm=%s key=%s"
            % (model, want_stream, len(payload.get("messages") or []),
               served_realm, app.key_label(self._key_id()) or "-"))
        with upstream:
            if want_stream:
                return self._chat_stream_response(
                    upstream, model, fp, account, t_start, effort=effort,
                    realm=served_realm)
            return self._chat_nonstream_response(
                upstream, model, fp, account, t_start, effort=effort,
                realm=served_realm)

    def _handle_raccoon_responses(self, chat_req, session_key, model, want_stream,
                                  compaction, custom_names, request_meta, ns_map,
                                  fp, t_start):
        try:
            upstream, account, effort, served_realm = (
                wb_realm_fallback.open_cross_upstream(
                    chat_req, session_key=session_key, target_realm="raccoon",
                    allow_realm_fallback=wb_realm_fallback.allow_fallback_for(self),
                    allowed_accounts=self._key_allowed_accounts(),
                    primary_opener=lambda: self._open_raccoon_chat(chat_req, session_key)))
        except wb_raccoon.RaccoonError as exc:
            return self._raccoon_error(model, exc, t_start, "raccoon")
        except app.RateLimited as exc:
            return self._rate_limited(exc)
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
                    upstream, model, custom_names, request_meta, fp, account,
                    t_start, ns_map, base_body=chat_req, session_key=session_key,
                    realm=served_realm, effort=effort)
            return self._responses_nonstream_response(
                upstream, model, custom_names, request_meta, fp, account,
                t_start, ns_map, base_body=chat_req, session_key=session_key,
                realm=served_realm, effort=effort, allow_web_tools=False)

    def _raccoon_anthropic_error(self, model, exc, t_start, realm):
        reset_at = None
        if isinstance(exc, wb_raccoon.RaccoonBadRequest):
            status, etype = 400, "invalid_request_error"
        elif isinstance(exc, (wb_raccoon.RaccoonNotFound, wb_raccoon.RaccoonConflict)):
            status, etype = 409, "invalid_request_error"
        elif isinstance(exc, wb_raccoon.RaccoonBusy):
            status, etype = 429, "rate_limit_error"
            reset_at = time.time() + 2
        elif isinstance(exc, wb_raccoon.RaccoonError) and exc.status == 429:
            status, etype = 429, "rate_limit_error"
        elif isinstance(exc, wb_raccoon.RaccoonError) and exc.status in (400, 422):
            status, etype = 400, "invalid_request_error"
        else:
            status, etype = 502, "api_error"
        app.record_error(model, status, str(exc)[:200],
                     elapsed_ms=int((time.time() - t_start) * 1000),
                     realm=realm, key=self._key_id())
        return self._anthropic_error(status, str(exc), etype, reset_at=reset_at)

    def _handle_raccoon_messages(self, chat_req, session_key, model, want_stream,
                                 fp, t_start):
        try:
            upstream, account, effort, served_realm = (
                wb_realm_fallback.open_cross_upstream(
                    chat_req, session_key=session_key, target_realm="raccoon",
                    allow_realm_fallback=wb_realm_fallback.allow_fallback_for(self),
                    allowed_accounts=self._key_allowed_accounts(),
                    primary_opener=lambda: self._open_raccoon_chat(chat_req, session_key)))
        except wb_raccoon.RaccoonError as exc:
            return self._raccoon_anthropic_error(model, exc, t_start, "raccoon")
        except app.RateLimited as exc:
            return self._anthropic_rate_limited(exc)
        except wb_codearts.CodeArtsContentBlocked as exc:
            return codearts_blocked_response(
                self, model, exc, t_start, self._key_id(), protocol="messages")
        except Exception as exc:
            message = str(exc)
            app.record_error(model, 502, message,
                         elapsed_ms=int((time.time() - t_start) * 1000),
                         account=getattr(exc, "account_uid", None),
                         key=self._key_id(), realm="raccoon")
            return self._anthropic_error(502, message, "api_error")
        with upstream:
            if want_stream:
                return self._messages_stream_response(
                    upstream, model, fp, account, t_start, base_body=chat_req,
                    session_key=session_key, realm=served_realm, effort=effort)
            return self._messages_nonstream_response(
                upstream, model, fp, account, t_start, base_body=chat_req,
                session_key=session_key, realm=served_realm, effort=effort)
