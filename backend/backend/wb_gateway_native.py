"""Opt-in native routes. Python owns policy, leases and all SQLite writes."""
import base64
import hashlib
import io
import json
import os
import secrets
import threading
import time
from http.client import HTTPMessage

import wb_ledger
import wb_settings

ROUTES = {"/v1/chat/completions": "chat", "/v1/responses": "responses",
          "/v1/messages": "messages"}
TTL = 45


def _authorization(entry):
    # Legacy settings without created_at synthesize the current minute on
    # every read. Never let that display field invalidate a queued request.
    # Keep every policy field (including future fields) in the comparison.
    if entry is None:
        return None
    return {k: v for k, v in entry.items() if k not in ("created_at", "name")}


def _extract_supplied_key(lower_headers):
    header = (lower_headers.get("authorization") or "").strip()
    if header:
        scheme, _, value = header.partition(" ")
        supplied = value.strip() if scheme.lower() == "bearer" else header
        if len(supplied) >= 2 and supplied[0] == supplied[-1] and supplied[0] in "\"'":
            supplied = supplied[1:-1].strip()
        if supplied:
            return supplied
    for name in ("x-api-key", "api-key", "x-auth-token"):
        value = (lower_headers.get(name) or "").strip()
        if value:
            return value
    return ""


class _Decision(BaseException):
    """Leave the Python retry loop without being treated as a failed upstream."""

    def __init__(self, result):
        self.result = result


class Lease:
    def __init__(self, owner, msg, route, free_model=False):
        self.owner = owner
        self.p = owner.p
        self.rid = msg["request_id"]
        self.route = route
        self.free_model = bool(free_model)
        self.requested_model = (msg.get("body") or {}).get("model")
        self.lock = threading.Lock()
        self.token = secrets.token_hex(16)
        self.attempt = ""
        self.account = None
        self.seen = set()
        self.seq = 0
        self.closed = False
        self.cancelled = threading.Event()
        self.fingerprint = hashlib.sha256(json.dumps(msg, sort_keys=True).encode()).digest()
        self.plan = None
        self.retry_fingerprint = None
        self.finish_digest = None
        self._penalized_attempts = set()
        self._trial_activated = set()
        self.stream = bool(msg["body"].get("stream"))
        self.requested = msg["body"].get("model")
        options = msg["body"].get("stream_options") or {}
        self.include_usage = isinstance(options, dict) and bool(options.get("include_usage", True))

    def start(self, msg):
        p = self.p
        lease = self

        class Admission(p.Handler):
            # No socket and no public URL dispatch beyond the fixed allowlist.
            def __init__(self):
                self.command = "POST"
                self.path = msg["route"]
                self.client_address = (msg["client_ip"], 0)
                self.headers = HTTPMessage()
                self.key_entry = None
                self._native_cancelled = lease.cancelled
                self.request_version = "HTTP/1.1"
                for key, value in msg["headers"].items():
                    if key.lower() not in ("content-length", "transfer-encoding", "expect"):
                        self.headers[key] = value
                data = json.dumps(msg["body"], ensure_ascii=False).encode()
                self.headers["Content-Length"] = str(len(data))
                self.rfile = io.BytesIO(data)
                self.wfile = io.BytesIO()

            # Both rate-limit responders write directly to wfile, bypassing
            # _json. Keep their exact error envelope and Retry-After headers.
            def send_response(self, code, message=None):
                self.status = code
                self._json_extra_headers = {}

            def send_header(self, name, value):
                if name.lower() not in ("content-type", "content-length"):
                    self._json_extra_headers[name] = value

            def end_headers(self):
                pass

            def _json(self, code, obj):
                extra = dict(getattr(self, "_json_extra_headers", None) or {})
                raise _Decision(dict(decision="reject", status=code, body=obj,
                                     headers={k: str(v) for k, v in extra.items()}))

            def _request_realm(self, explicit=None):
                realm = super()._request_realm(explicit)
                if (realm or p.CURRENT_REALM) not in ("cn", "intl"):
                    raise _Decision(dict(decision="delegate"))
                return realm

            def _native_prepare(self, fp, meta, custom, unsupported):
                if unsupported:
                    raise _Decision(dict(decision="delegate", reason="protocol_extension"))
                # Responses merges top-level and additional_tools definitions.
                # Local execution needs the Python multi-round tool loop.
                if lease.route == "responses" and meta and p.local_web_tools_enabled():
                    import wb_webtools
                    if any(wb_webtools.client_wants_web(meta.get("tools")).values()):
                        raise _Decision(dict(decision="delegate", reason="local_web_tools"))
                lease.fp = dict(fp, request_id=lease.rid)
                lease.meta = meta or {}
                lease.custom = {name: True for name in (custom or ())}
                return lease.capture

        self.handler = Admission()
        try:
            self.handler.do_POST()
            if self.handler.wfile.tell():
                self.handler._json(self.handler.status, json.loads(self.handler.wfile.getvalue()))
        except _Decision as result:
            return result.result
        raise RuntimeError("missing admission decision")

    def authorized(self, account, model=None):
        p, h = self.p, self.handler
        blocked = self.owner.blocked
        if blocked:
            if not self.owner.is_strict_settlement():
                blocked = False
            else:
                target_model = model if model is not None else self.requested_model
                target_realm = str(getattr(account, "realm", "") or "").strip().lower()
                is_free = self.owner._is_free_model_for_realm(target_model, target_realm)
                if not is_free:
                    return False
        if (not self.owner.active() or self.cancelled.is_set()
                or not account.enabled or
                _authorization(p.identify_key(h._supplied_key())) != _authorization(h.key_entry) or
                (not h.key_entry and p.auth_required()) or
                p.key_credit_exhausted(h.key_entry, h._key_id())[0]):
            return False
        daily = int((h.key_entry or {}).get("daily_token_limit") or 0)
        if daily:
            stats = p.daily_usage_stats()
            if stats is None or stats.get("keytokens", {}).get(h._key_id(), 0) >= daily * 1000000:
                return False
        return True

    def capture(self, payload, session_key, account, model, effort, url, headers, data, head, idle):
        p, h = self.p, self.handler
        self.payload, self.session_key = payload, session_key
        acquired = False
        try:
            if self.route == "responses" and payload.get("_web_tools") is True:
                raise _Decision(dict(decision="delegate", reason="local_web_tools"))
            if account.uid in self.seen or not self.authorized(account, model=model):
                raise _Decision(dict(decision="reject", status=403,
                                     body={"error": {"message": "authorization changed"}}))
            upstream = dict(url=url, headers=headers, body_b64=base64.b64encode(data).decode(),
                            body_encoding=headers.get("Content-Encoding", "identity"),
                            account_uid=account.uid, proxy=account.proxy or "",
                            header_timeout_ms=int(head * 1000),
                            idle_timeout_ms=int(p.wb_settings.stream_idle_timeout(
                                p.ACCOUNTS_DIR, model, effort or "") * 1000),
                            body_timeout_ms=int(p.wb_settings.body_timeout_seconds(
                                p.ACCOUNTS_DIR, model, effort or "") * 1000))
            attempt = secrets.token_hex(12)
            result = dict(decision="native", route_kind=self.route, request_id=self.rid,
                          lease_id=self.token, attempt_id=attempt, lease_ttl_ms=TTL*1000,
                          key_id=h._key_id(), realm=account.realm, model=model,
                          billed_model=model, echo_model=p.client_facing_model(h, model),
                          effort=effort, stream=self.stream, upstream=upstream,
                          plan=dict(include_usage=self.include_usage,
                                    response_meta=self.meta, custom_names=self.custom))
            if len(json.dumps(result).encode()) > 2*1024*1024:
                raise _Decision(dict(decision="delegate"))
            # Finish all fallible plan construction before taking ownership.
            proxy_slot = getattr(account, "proxy_slot", None)
            proxy_exit = p.egress_exit(account.proxy)
            if not self.account:
                if not self.owner.db.hybrid_begin(self.rid, self.owner.epoch):
                    raise _Decision(dict(decision="reject", status=409,
                                         body={"error": {"message": "duplicate request"}}))
            else:
                p.account_slot_release(self.account)
            self.account, self.model, self.effort = account, model, effort
            self.proxy_slot, self.proxy_exit = proxy_slot, proxy_exit
            self.seen.add(account.uid)
            self.attempt = attempt
            self.seq = 0
            self.deadline = time.monotonic() + TTL
            self.plan = result
            acquired = h._native_held = True
            if not self.owner.active() or self.cancelled.is_set():
                raise _Decision(dict(decision="reject", status=503,
                                     body={"error": {"message": "admission cancelled"}}))
            raise _Decision(result)
        except _Decision:
            raise
        except Exception:
            raise _Decision(dict(decision="reject", status=503,
                                 body={"error": {"message": "admission unavailable"}}))
        finally:
            if not acquired:
                p.account_slot_release(account)

    def _note_attempt_failure(self, msg):
        """Apply account/model penalties once per failed native attempt."""
        account = self.account
        if account is None:
            return None
        attempt_id = str(msg.get("attempt_id") or self.attempt or "")
        if attempt_id and attempt_id in self._penalized_attempts:
            return None
        status = int(msg.get("http_status") or msg.get("status") or 0)
        err_kind = str(msg.get("error_kind") or msg.get("error_message") or "")
        if err_kind == "invalid_plan":
            return None
        try:
            err_code = int(msg.get("error_code") or 0)
        except (TypeError, ValueError):
            err_code = 0
        detail = str(msg.get("error_detail") or "")[:2000]
        raw_reset = msg.get("reset_at") or 0
        raw_retry_after = msg.get("retry_after") or 0
        if attempt_id:
            self._penalized_attempts.add(attempt_id)
        p = self.p
        session_key = getattr(self, "session_key", None)

        def _demote():
            if session_key and getattr(p, "POOL", None):
                try:
                    p.POOL.affinity.demote(session_key, account.uid)
                except Exception:
                    pass

        if status == 403 and (err_code == 11140 or (
                hasattr(p, "restriction_is_account_level")
                and p.restriction_is_account_level(detail))):
            account.note_restricted(detail=detail)
            try:
                if hasattr(p, "_persist_restriction"):
                    p._persist_restriction(account)
                elif getattr(p, "POOL", None):
                    account.save(p.POOL.dir)
            except Exception:
                pass
            if hasattr(p, "note_account_restriction"):
                try:
                    p.note_account_restriction(account.realm, account.uid)
                except Exception:
                    pass
            _demote()
            return "restricted"

        if status == 429:
            is_trial = (
                account.realm == "intl"
                and (err_code == 14017 or (
                    hasattr(p, "rate_limit_is_trial_not_activated")
                    and p.rate_limit_is_trial_not_activated(detail)))
            )
            if is_trial:
                if account.uid not in self._trial_activated:
                    self._trial_activated.add(account.uid)
                    try:
                        import wb_accounts
                        act = wb_accounts.activate_intl_trial(account)
                        if act.get("activated"):
                            p.log("native 429/14017: account %s trial activated"
                                  % account.uid[:8], tag="accounts")
                            return "trial_activated"
                    except Exception as exc:
                        p.log("native 429/14017: trial activation error (%s)" % exc,
                              level="WARN", tag="accounts")
                account.note_soft_rate("HTTP 429 (trial not activated, 14017)")
                _demote()
                return "trial_failed"

            is_credit = (
                err_code == 14018
                or (hasattr(p, "rate_limit_is_credit_exhausted")
                    and p.rate_limit_is_credit_exhausted(detail))
            )
            if is_credit:
                until = account.note_balance_cooled(
                    "HTTP 429 (credits exhausted)", detail=detail)
                if self.model and account.model_is_free(self.model):
                    account.note_error(
                        "HTTP 429 (credits exhausted)",
                        model=self.model, until=until, detail=detail)
                _demote()
                return "balance"

            parsed_reset = None
            try:
                rv = float(raw_reset)
                if rv > time.time():
                    parsed_reset = rv
            except (TypeError, ValueError):
                pass
            if parsed_reset is None and hasattr(p, "parse_rate_limit_reset"):
                parsed_reset = p.parse_rate_limit_reset(detail)
            if parsed_reset is None:
                try:
                    ra = float(raw_retry_after)
                    if ra > 0:
                        parsed_reset = time.time() + min(ra, 86400.0)
                except (TypeError, ValueError):
                    pass

            if (hasattr(p, "rate_limit_is_account_level")
                    and p.rate_limit_is_account_level(detail, parsed_reset)):
                if hasattr(p, "note_rate_limited"):
                    p.note_rate_limited(account.uid)
                account.note_soft_rate("HTTP 429 (account soft rate)")
                _demote()
                return "account_rate"

            if hasattr(p, "note_rate_limited"):
                p.note_rate_limited(account.uid)
            if parsed_reset is not None:
                wait = max(1.0, parsed_reset - time.time())
            elif hasattr(p, "rate_limit_is_soft_shape") and p.rate_limit_is_soft_shape(detail):
                wait = account.note_unscoped_rate(self.model)
            else:
                wait = 60.0
            account.note_error("HTTP 429 (model throttled)", model=self.model,
                               until=parsed_reset, cooldown=wait, detail=detail)
            is_cap = (err_code == 6004) or (
                hasattr(p, "rate_limit_is_cap") and p.rate_limit_is_cap(detail))
            cap_at = time.time() if is_cap else 0.0
            if is_cap and self.model:
                account.model_cap_marks[self.model] = cap_at
            if hasattr(p, "schedule_window_probe"):
                try:
                    p.schedule_window_probe(account, self.model, parsed_reset,
                                            cap=is_cap, cap_at=cap_at)
                except Exception:
                    pass
            if parsed_reset:
                if hasattr(p, "note_limit_event"):
                    try:
                        p.note_limit_event(account, self.model, parsed_reset)
                    except Exception:
                        pass
                if is_cap:
                    try:
                        if account.note_model_cap(self.model, parsed_reset):
                            p._save_account_caps(account, self.model, parsed_reset)
                    except Exception:
                        pass
            _demote()
            return "model_rate"

        if status == 401:
            account.note_error("HTTP 401", cooldown=60, detail=detail)
            _demote()
            return "auth"

        if (500 <= status <= 599) or err_kind in (
                "dial_error", "header_timeout", "transport_error"):
            label = ("HTTP %d" % status) if status else err_kind
            if hasattr(account, "note_failure"):
                account.note_failure(label)
            elif hasattr(account, "note_unknown_failure"):
                account.note_unknown_failure(label)
            else:
                account.note_error(label, cooldown=30, detail=detail)
            _demote()
            return "transient"
        return None

    def retry(self, msg):
        if (msg.get("first_content_emitted") is not False or
                msg.get("first_chunk_emitted") is not False or
                msg.get("http_status") not in (429, 500, 502, 503, 504)):
            return dict(decision="stop")
        penalty = self._note_attempt_failure(msg)
        if msg.get("http_status", 0) >= 500 and msg.get("safe_retry") is False:
            return dict(decision="stop")
        if penalty == "trial_activated":
            self.seen.discard(self.account.uid)
            exclude = set(self.seen)
        elif len(self.seen) >= 2:
            return dict(decision="stop")
        else:
            exclude = self.seen
        try:
            self.p.open_upstream(self.payload, target_realm=self.account.realm,
                                 session_key=self.session_key, extra_exclude=exclude,
                                 native_prepare=self.capture,
                                 **self.p.key_open_kwargs(self.handler.key_entry))
        except _Decision as result:
            if result.result["decision"] == "native":
                return result.result
        except Exception:
            pass
        if penalty == "trial_activated":
            self.seen.add(self.account.uid)
        return dict(decision="stop")

    def release(self):
        if self.closed:
            return
        self.closed = True
        p = self.p
        for release, args in ((p.account_slot_release, (self.account,)),
                              (p._live_usage.chat_delta, (-1,)),
                              (p._chat_slots.release, ()),
                              (p._release_key_slot, (self.handler.key_entry,))):
            try:
                release(*args)
            except Exception:
                if self.owner.is_strict_settlement():
                    self.owner.blocked = True
                p.log("hybrid slot release failed", level="ERROR")
        with self.owner.lock:
            self.owner.live.pop(self.rid, None)

    def abandon(self):
        if self.owner.is_strict_settlement():
            self.owner.blocked = True
            try:
                self.owner.db.hybrid_unresolved(self.rid, self.owner.epoch)
            finally:
                self.release()
        else:
            try:
                self.owner.db.hybrid_review(self.rid, self.owner.epoch)
            finally:
                self.release()

    def finish(self, msg, digest):
        # After a write fault the only safe retry is the identical terminal
        # message. A renewal cannot extend this short reconciliation window.
        if self.finish_digest is not None and digest != self.finish_digest:
            return "conflict"
        try:
            return self._settle(msg, digest)
        except Exception:
            if not self.closed:
                self.finish_digest = digest
                if self.owner.is_strict_settlement():
                    self.owner.blocked = True
                self.deadline = min(self.deadline, time.monotonic() + 4)
            raise

    def _settle(self, msg, digest):
        outcome = msg["outcome"]
        if outcome == "unresolved":
            self.abandon()
            return "unresolved"
        if outcome not in ("completed", "failed", "upstream_aborted", "client_aborted"):
            return "conflict"
        p = self.p
        row = p.record_usage(self.model, msg.get("usage"), stream=self.stream,
                             elapsed_ms=msg.get("elapsed_ms"), ttft_ms=msg.get("ttft_ms"),
                             gen_ms=msg.get("gen_ms"), fp=self.fp, account=self.account.uid,
                             outcome=outcome, key=self.handler._key_id(), effort=self.effort,
                             requested_model=self.requested, realm=self.account.realm,
                             proxy_slot=self.proxy_slot, proxy_exit=self.proxy_exit,
                             request_id=self.rid, status=msg.get("status"),
                             auto_retry=len(self.seen) > 1, build_only=True)
        if outcome != "completed":
            row["error"] = True
        status = self.owner.db.hybrid_commit(self.rid, self.owner.epoch, digest, row)
        if status in ("committed", "already_committed"):
            try:
                if status == "committed":
                    # A failed balance hook must not skip invalidating daily
                    # quotas. Neither hook may be retried after durable commit.
                    try:
                        if row.get("credit"):
                            p.apply_credit_to_account(self.account, row)
                    finally:
                        p._after_usage_commit(row)
                    if outcome == "completed":
                        self.account.note_success(model=self.model)
                        p.reset_switch_counter(self.account, self.model)
                    elif outcome in ("failed", "upstream_aborted"):
                        self._note_attempt_failure(msg)
            except Exception:
                if self.owner.is_strict_settlement():
                    self.owner.blocked = True
                p.log("hybrid post-commit accounting failed", level="ERROR")
                raise
            finally:
                self.release()
        return status


class Native:
    def __init__(self, proxy, epoch, routes):
        self.p, self.epoch, self.routes = proxy, epoch, routes
        self.db = wb_ledger.store(proxy.USAGE_LOG)
        self._ledger_owner = self.db.hybrid_recover(epoch, restart=True)
        self._close_lock = threading.Lock()
        self.strict_settlement = self._is_strict_settlement(proxy)
        if self.strict_settlement:
            self.blocked = bool(self.db.hybrid_counts()["unresolved"])
        else:
            self.blocked = False
            try:
                if self.db.hybrid_counts()["unresolved"] > 0:
                    self.db.reclassify_unresolved_to_review()
            except Exception:
                pass
        self.lock = threading.Lock()
        self.live = {}
        self.stop = threading.Event()
        self.worker = threading.Thread(target=self.reap, daemon=True)
        self.worker.start()

    @staticmethod
    def _is_strict_settlement(proxy):
        env = os.environ.get("WB_GATEWAY_STRICT_SETTLEMENT", "").strip().lower()
        if env in ("1", "true", "yes", "on"):
            return True
        if env in ("0", "false", "no", "off"):
            return False
        accounts_dir = getattr(proxy, "ACCOUNTS_DIR", "")
        if accounts_dir:
            try:
                return wb_settings.load(accounts_dir).get("strict_settlement") is True
            except Exception:
                pass
        return False

    def is_strict_settlement(self):
        return self._is_strict_settlement(self.p)

    def active(self):
        return not self.stop.is_set() and self.db.hybrid_current(self._ledger_owner)

    def reap(self):
        while not self.stop.wait(1):
            with self.lock:
                leases = list(self.live.values())
            for lease in leases:
                # A prepare can wait on the very slot another expired lease
                # needs to release. Never queue the reaper behind admission.
                if not lease.lock.acquire(blocking=False):
                    continue
                try:
                    if lease.account and not lease.closed and time.monotonic() >= lease.deadline:
                        lease.abandon()
                except Exception:
                    self.p.log("hybrid lease recovery pending", level="ERROR")
                finally:
                    lease.lock.release()

    def close(self):
        """Supervisor exit hook, safe on repeated calls and after Go dies."""
        with self._close_lock:
            if self.stop.is_set():
                return
            with self.lock:
                self.stop.set()
                leases = list(self.live.values())
                for lease in leases:
                    lease.cancelled.set()
            self.worker.join()
            # Wait for an in-progress finish to commit or roll back. Do not
            # hold self.lock here: release() also removes the live entry.
            for lease in leases:
                with lease.lock:
                    if lease.account and not lease.closed:
                        self.blocked = True
                        lease.release()
            try:
                if self.db.hybrid_close(self._ledger_owner):
                    self.blocked = True
            except Exception:
                self.blocked = True
                self.p.log("hybrid shutdown recovery pending", level="ERROR")
                raise

    def _pre_block_auth_reject(self, lower_headers, route):
        auth_required = getattr(self.p, "auth_required", None)
        if not (callable(auth_required) and auth_required()):
            return None
        panel = getattr(self.p, "PANEL", None)
        panel_valid = getattr(panel, "valid", None)
        panel_token = (lower_headers.get("x-panel-token") or "").strip()
        if panel_token and callable(panel_valid):
            try:
                if panel_valid(panel_token):
                    return None
            except Exception:
                pass
        token = _extract_supplied_key(lower_headers)
        if not token:
            msg = "missing API key"
        else:
            identify = getattr(self.p, "identify_key", None)
            if callable(identify) and identify(token) is None:
                msg = "invalid API key"
            else:
                return None
        if route == "messages":
            body = {"type": "error",
                    "error": {"type": "authentication_error", "message": msg}}
        else:
            body = {"error": {"message": msg}}
        return dict(decision="reject", status=401, body=body)

    def _resolve_model_alias(self, raw_model):
        model = str(raw_model or "").strip().lower()
        if not model:
            return ""
        accounts_dir = getattr(self.p, "ACCOUNTS_DIR", "")
        if accounts_dir:
            try:
                aliases = wb_settings.effective_model_aliases(accounts_dir)
                if isinstance(aliases, dict):
                    lower_aliases = {str(k).strip().lower(): str(v).strip().lower()
                                     for k, v in aliases.items() if str(k).strip() and str(v).strip()}
                    model = lower_aliases.get(model, model)
            except Exception:
                pass
        return model

    def _is_free_model_for_realm(self, raw_model, realm):
        model = self._resolve_model_alias(raw_model)
        if not model:
            return False
        r = str(realm or "").strip().lower()
        # Prefer live catalog free sets whenever the realm is covered so
        # non-zero catalog price overrides take precedence over fallbacks.
        free_fn = getattr(self.p, "free_models_by_realm", None)
        if callable(free_fn):
            try:
                by_realm = free_fn()
                if isinstance(by_realm, dict) and by_realm:
                    if r and r in by_realm:
                        items = by_realm.get(r) or ()
                        return any(model == str(m).strip().lower() for m in items)
                    if not r:
                        items = [m for vals in by_realm.values() for m in (vals or ())]
                        return any(model == str(m).strip().lower() for m in items)
            except Exception:
                pass
        if model in ("hy4flash-free", "hy4free"):
            return True
        if model == "hy4-preview-f" and r in ("", "cn"):
            return True
        return False

    def _is_free_model(self, raw_model, lower_headers):
        request_realm = ""
        token = _extract_supplied_key(lower_headers)
        if token:
            identify = getattr(self.p, "identify_key", None)
            if callable(identify):
                entry = identify(token)
                if isinstance(entry, dict):
                    request_realm = str(entry.get("realm") or "").strip().lower()
        if not request_realm:
            request_realm = (lower_headers.get("x-realm") or "").strip().lower()
        if not request_realm:
            request_realm = str(getattr(self.p, "CURRENT_REALM", "") or "").strip().lower()
        return self._is_free_model_for_realm(raw_model, request_realm)

    def prepare(self, msg):
        import wb_webgateway
        route = ROUTES.get(msg.get("route"))
        body = msg["body"]
        headers = msg.get("headers") or {}
        lower_headers = {str(k).lower(): str(v) for k, v in headers.items()}
        if route not in self.routes or msg.get("method") != "POST":
            return dict(decision="delegate", reason="unsupported_route")
        if wb_webgateway.is_web_model(str(body.get("model") or "").strip()):
            return dict(decision="delegate", reason="web_model")
        if body.get("previous_response_id"):
            return dict(decision="delegate", reason="previous_response")
        # Responses can forward client-owned declarations unchanged. Messages
        # may perform a server-side search before _native_prepare is reached.
        if route != "responses" and any(
                isinstance(t, dict) and str(t.get("type")).strip().startswith("web_")
                for t in body.get("tools") or []):
            return dict(decision="delegate", reason="web_tools")
        if self.blocked and not self.is_strict_settlement():
            try:
                if self.db.hybrid_counts()["unresolved"] > 0:
                    self.db.reclassify_unresolved_to_review()
                self.blocked = False
            except Exception:
                pass
        free_model = self._is_free_model(body.get("model"), lower_headers)
        lease = Lease(self, msg, route, free_model=free_model)
        # Publish only while holding the new lease lock. A concurrent replay
        # must see the finished admission decision, not an empty plan.
        inactive_reject = False
        blocked_reject = False
        with lease.lock:
            with self.lock:
                if not self.active():
                    inactive_reject = True
                elif self.blocked and not free_model:
                    blocked_reject = True
                else:
                    original = self.live.setdefault(lease.rid, lease)
            if not inactive_reject and not blocked_reject and original is lease:
                try:
                    return lease.start(msg)
                finally:
                    if not lease.account:
                        with self.lock:
                            self.live.pop(lease.rid, None)
        if inactive_reject:
            return dict(decision="reject", status=503,
                        headers={"Retry-After": "5"},
                        body={"error": {"message": "gateway inactive",
                                        "code": "gateway_inactive"}})
        if blocked_reject:
            auth_reject = self._pre_block_auth_reject(lower_headers, route)
            if auth_reject is not None:
                return auth_reject
            return dict(decision="reject", status=503,
                        headers={"Retry-After": "5"},
                        body={"error": {"message": "settlement unavailable",
                                        "code": "ledger_unresolved"}})
        with original.lock:
            if (original.fingerprint == lease.fingerprint and original.plan and
                    not original.closed and len(original.seen) == 1 and
                    time.monotonic() < original.deadline and original.authorized(original.account)):
                return original.plan
            return dict(decision="reject", status=409,
                        body={"error": {"message": "duplicate request"}})

    def rpc(self, op, msg):
        rid = msg["request_id"]
        if op == "prepare":
            return 200, self.prepare(msg)
        if op == "finish":
            if msg.get("sub_seq") != 0 or msg.get("gateway_event_id") != rid + ":0":
                return 409, dict(status="conflict")
            digest = hashlib.sha256(json.dumps(msg, sort_keys=True, allow_nan=False).encode()).hexdigest()
        with self.lock:
            lease = self.live.get(rid)
        if lease:
            before_send = op == "cancel" and not msg.get("lease_id") and not msg.get("attempt_id")
            if before_send:
                lease.cancelled.set()
            with lease.lock:
                if not lease.closed and lease.account:
                    if not self.active():
                        return 409, dict(status="conflict")
                    if before_send:
                        # The Go caller never received an executable plan.
                        cancelled = dict(outcome="client_aborted", status=499, usage={})
                        status = lease.finish(cancelled, hashlib.sha256((rid + ":cancel").encode()).hexdigest())
                        if status not in ("committed", "already_committed"):
                            return 409, dict(ok=False)
                        return 200, dict(ok=True)
                    if (msg.get("lease_id") != lease.token or time.monotonic() >= lease.deadline
                            or (lease.finish_digest is not None and op != "finish")):
                        return 409, dict(status="conflict")
                    if op == "retry_decision":
                        fingerprint = hashlib.sha256(json.dumps(msg, sort_keys=True).encode()).digest()
                        if fingerprint == lease.retry_fingerprint and lease.authorized(lease.account):
                            return 200, lease.plan
                    if msg.get("attempt_id") != lease.attempt:
                        return 409, dict(status="conflict")
                    if op == "renew":
                        if type(msg.get("seq")) is not int or msg["seq"] <= lease.seq:
                            return 409, dict(ok=False)
                        lease.seq = msg["seq"]
                        lease.deadline = time.monotonic() + TTL
                        return 200, dict(ok=True)
                    if op == "retry_decision":
                        result = lease.retry(msg)
                        if result["decision"] == "native":
                            lease.retry_fingerprint = fingerprint
                        return 200, result
                    if op == "cancel":
                        lease.abandon()
                        return 200, dict(ok=True)
                    if op != "finish":
                        return 409, dict(status="conflict")
                    status = lease.finish(msg, digest)
                else:
                    lease = None
        if op == "finish":
            if not lease:
                status = self.db.hybrid_check(rid, digest) or "conflict"
            if status == "conflict":
                self.p.log("hybrid settlement conflict", level="ERROR")
            return (409 if status == "conflict" else 200), dict(
                status=status, gateway_event_id=rid + ":0")
        return (200, dict(ok=True)) if op == "cancel" else (409, dict(ok=False))
