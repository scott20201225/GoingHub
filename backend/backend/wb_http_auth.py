"""RequestAuth mixin for the public gateway. See wb_proxy for runtime composition."""

import hmac
from urllib.parse import urlparse, parse_qs
import os
import re
import time
import urllib.error
import urllib.request
import wb_external_api
import wb_settings


def initialize(runtime):
    global app
    app = runtime





class RequestAuth:
    def _supplied_key(self):
        """The key the caller presented.

        Accepts the spellings clients actually send: the Authorization header
        with or without the "Bearer" scheme, the x-api-key / api-key headers
        used by several OpenAI-compatible clients, and the ?key= query the
        dashboard falls back to when it cannot set headers.
        """
        # The auth scheme is case-insensitive per RFC 7235, so "bearer sk-x"
        # and "BEARER sk-x" must strip just like "Bearer sk-x". The old
        # removeprefix("Bearer ") left the scheme attached for other casings
        # and the whole "bearer sk-x" string was then compared as a key.
        header = (self.headers.get("Authorization") or "").strip()
        supplied = ""
        if header:
            scheme, _, value = header.partition(" ")
            if scheme.lower() == "bearer":
                supplied = value.strip()
            else:
                supplied = header
            # Tolerate a quoted credential, which some SDKs add.
            if len(supplied) >= 2 and supplied[0] == supplied[-1] and supplied[0] in "\"'":
                supplied = supplied[1:-1].strip()
        if supplied:
            return supplied
        for name in ("x-api-key", "api-key", "x-auth-token"):
            value = (self.headers.get(name) or "").strip()
            if value:
                return value
        # Browsers cannot set headers on a top-level navigation, so accept the
        # key as a query parameter too - the dashboard uses this when opened
        # from another device.
        try:
            query = parse_qs(urlparse(self.path).query)
            for name in ("key", "api_key", "api-key"):
                value = (query.get(name) or [""])[0].strip()
                if value:
                    return value
            return ""
        except Exception:
            return ""

    def _key_ok(self):
        """True when the request carries a right key (or no key is needed)."""
        # An authenticated panel session also unlocks the management APIs,
        # so the browser never has to keep the API key in localStorage.
        #
        # Deliberately the strict check, not _panel_ok(): the loopback trust
        # added there is for the local dashboard only. Letting it satisfy
        # _key_ok() would let any local process call the inference endpoints
        # without an API key.
        try:
            token = self._panel_token()
        except AttributeError:
            token = ""
        if app.PANEL.valid(token):
            return True
        if getattr(getattr(self, 'server', None), 'managed_panel', False) is True:
            # Inference keys belong to the Go listener. Never fall through
            # to Python's unconfigured local mode in the private worker.
            return False
        self.key_entry = app.identify_key(self._supplied_key())
        if self.key_entry:
            return True
        if not app.auth_required():
            return True
        return False

    def _key_realm(self):
        """Realm bound to the key this request used, or "" when unbound."""
        return (self.key_entry or {}).get("realm") or ""

    def _key_pool_scope(self):
        """Pool/model exposure scope for the key: '', 'media', or 'all'."""
        return wb_settings.key_pool_scope(self.key_entry)

    def _key_id(self):
        """Settings id of the key that paid for this request, or None.

        None covers a panel session and a deployment that runs without any key
        configured - both are real, and the usage log keeps them apart from
        rows written before the key field existed.
        """
        return (self.key_entry or {}).get("id") or None

    def _cross_realm_error(self, model, realm):
        """Explain a model/exit mismatch instead of letting upstream reject it.
        Sending gpt-6-astra to the domestic exit (or deepseek-v4-pro to the
        international one) earns an opaque 403 from upstream, so catch it here
        and say which key is bound where.
        """
        if not realm or not model:
            return ""
        if realm == "codearts":
            # CodeArts 的模型名和 WorkBuddy 大量重叠（GLM-5.2、
            # deepseek-v4-pro-0813…），按模型名猜出口在这里必然误判。出口已经
            # 由 Key/面板显式选定，直接放行。
            return ""
        if realm == "raccoon":
            return ""
        owner = app.exclusive_realm(model)
        if not owner or owner == realm:
            return ""
        name = (self.key_entry or {}).get("name") or "当前 Key"
        served = "国内版" if owner == "cn" else "国际版"
        used = "国内版" if realm == "cn" else "国际版"
        return ("模型 %s 只在%s提供，但「%s」绑定的是%s出口。"
                "请改用对应出口的 Key，或把该 Key 的出口改为「跟随面板切换」。"
                % (model, served, name, used))

    def _banned_model_error(self, model):
        """被封锁的模型直接报错，不碰上游、不扣任何点数。"""
        if not app.is_model_banned(model):
            return ""
        return app.banned_model_message(model)

    def _key_model_error(self, model):
        """Per-key model restriction: reject before the request reaches upstream.

        A key that lists no models stays unrestricted, so this is a no-op
        unless the operator asked for a limit.

        Two names are accepted: the resolved upstream id (what `model` holds by
        the time this runs) and the name the client actually sent. An operator
        alias is a client-facing name, and a key restricted to that alias would
        otherwise be rejected the moment the alias is rewritten to its target —
        the request would be blocked by the gateway's own convenience feature.
        """
        entry = self.key_entry
        if not entry:
            return ""
        if wb_settings.key_allows_model(entry, model):
            return ""
        original = str(getattr(self, "_client_model", "") or "").strip()
        if original and original != model \
                and wb_settings.key_allows_model(entry, original):
            return ""
        return app.key_model_message(entry, model)

    def _key_allowed_accounts(self):
        """The account ids this request's key may use, or None when unrestricted."""
        return wb_settings.key_allowed_accounts(self.key_entry)

    def _key_account_error(self, account):
        """Refuse a pinned account the requesting key may not use."""
        entry = self.key_entry
        if not entry or account is None:
            return ""
        if wb_settings.key_allows_account(entry, account.uid):
            return ""
        return ("API Key「%s」的账号限制不允许账号 %s。"
                "请在看板「设置」页修改这个 Key 的允许账号，或改用允许该账号的 Key。"
                % ((entry or {}).get("name") or "未命名", account.uid))

    def _request_realm(self, explicit=None):
        """Pick the upstream exit for this request.
        Priority: an explicit ?realm= argument, then the realm bound to the
        API key, then the X-Realm header / ?realm= query, and finally the
        global switch. Returning None lets open_upstream() fall back to
        model-based detection.
        """
        if explicit:
            return explicit
        bound = self._key_realm()
        if bound:
            return bound
        headers = getattr(self, "headers", None)
        header = headers.get("X-Realm") if hasattr(headers, "get") else None
        if header:
            return header
        try:
            return parse_qs(urlparse(self.path).query).get("realm", [None])[0]
        except Exception:
            return None

    def _authorized(self):
        if self._key_ok():
            return True
        if os.environ.get("WB_PANEL_LOOPBACK_OPEN", "").strip().lower() in ("1", "on", "true", "yes"):
            path = self.path.split("?", 1)[0]
            catalog = (self.command == "GET" and path in (
                "/models", "/v1/models", "/codex/models", "/v1/media/models", "/v1/media/tasks", "/v1/balance-summary")) or path == "/realm"
            # 本机免密面板（WB_PANEL_LOOPBACK_OPEN=1）下去水印允许用面板会话调用：
            # 仍必须过 _panel_ok() 的回环 peer / Host / Origin / Sec-Fetch-Site 严格校验。
            watermark = (self.command == "POST"
                         and path in getattr(app, "WATERMARK_POST_PATHS", ()))
            if (self._is_panel_route(path) or catalog or watermark) and self._panel_ok():
                return True
        # Say how a key must be presented, so a key that merely looks identical
        # (masked copy, trailing whitespace) is diagnosable straight from the
        # client error. Deliberately does not echo key names or values.
        hint = ("send it as 'Authorization: Bearer <key>' or '?key=<key>'; "
                "copy the value from the panel's 设置 page")
        try:
            if not any(k.get("enabled") for k in app.configured_keys()) and not app.API_KEY:
                hint = ("no key is configured - open the dashboard and add one, "
                        "or restart with --api-key")
        except Exception:
            pass
        self._error(401, "invalid api key - " + hint, "invalid_request_error")
        return False

    def _device_token_api_ok(self):
        """Authenticate device-token push/status/reload via panel session or API key."""
        if self._panel_ok():
            return True
        supplied = (self._supplied_key() or "").strip()
        if not supplied:
            return False
        try:
            if app.identify_key(supplied):
                return True
        except Exception:
            pass
        # Also verify against settings.json directly so headless --push works
        # when the Python worker runs with managed_panel=True.
        try:
            data = wb_settings.load(app.ACCOUNTS_DIR)
            raw_key = str(data.get("api_key") or "").strip()
            if raw_key and hmac.compare_digest(supplied, raw_key):
                return True
            raw_keys = data.get("api_keys")
            if isinstance(raw_keys, list):
                for entry in raw_keys:
                    if not isinstance(entry, dict) or entry.get("enabled", True) is False:
                        continue
                    candidate = str(entry.get("key") or "").strip()
                    if candidate and hmac.compare_digest(supplied, candidate):
                        return True
        except Exception:
            pass
        return False

    def _external_authorized(self, scope):
        """Authenticate only against the separate external API key store."""
        self.external_auth_status = 401
        entry = wb_external_api.match_key(app.ACCOUNTS_DIR, self._supplied_key())
        self.external_key_entry = entry
        if entry is None:
            self._error(401, "missing or invalid external API key",
                        "authentication_error")
            return False
        if not wb_external_api.has_scope(entry, scope):
            self.external_auth_status = 403
            self._error(403, "external API key lacks scope %s" % scope,
                        "insufficient_scope")
            return False
        return True

    def _external_auth_failure_status(self):
        return int(getattr(self, "external_auth_status", 401) or 401)

    def _external_call_log(self, path, method, status, realm, started):
        try:
            logged_path = str(path or "")
            if logged_path.startswith("/v1/accounts/authorize/"):
                logged_path = "/v1/accounts/authorize/{request_id}"
            logged_path = logged_path[:240]
            wb_external_api.record_call(app.USAGE_DIR, {
                "key_id": (getattr(self, "external_key_entry", None) or {}).get("id") or "",
                "method": method,
                "path": logged_path,
                "realm": realm or "",
                "status": int(status),
                "elapsed_ms": int((time.time() - started) * 1000),
            })
        except Exception as exc:
            app.log("external API call record failed: %s" % type(exc).__name__,
                level="WARN", tag="api")

    @staticmethod
    def _external_realm(value):
        realm = str(value or "").strip().lower()
        return realm if realm in ("cn", "intl") else ""

    def _external_error(self, path, method, realm, started, status, message, kind="invalid_request_error"):
        self._external_call_log(path, method, status, realm, started)
        return self._error(status, message, kind)

    def _external_json(self, path, method, realm, started, status, payload):
        self._external_call_log(path, method, status, realm, started)
        return self._json(status, payload)

    def _external_panel_required(self):
        return self._panel_ok()

    # ---- web panel access ----
    def _panel_token(self):
        """Session token from the X-Panel-Token header.
        Deliberately header-only: a token in the query string leaks through
        browser history, the Referer header and any reverse-proxy access log.
        """
        token = (self.headers.get("X-Panel-Token") or "").strip()
        return token

    def _panel_ok(self):
        if os.environ.get("WB_PANEL_LOOPBACK_OPEN", "").strip().lower() in ("1", "on", "true", "yes"):
            peer = (getattr(self, "client_address", None) or ("",))[0]
            # _accept_hybrid_request has already authenticated the hop, replaced
            # client_address with the public peer and removed IPC headers.
            if getattr(app, "_HYBRID_IPC_TOKEN", None) and self.client_address[1] != 0:
                peer = None
            if peer in ("127.0.0.1", "::1") and not any(
                    self.headers.get(k) for k in ("Forwarded", "X-Forwarded-For", "X-Real-IP")):
                host = (self.headers.get("Host") or "").strip().lower()
                origin = (self.headers.get("Origin") or "").strip().lower()
                site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
                if (re.fullmatch(r"(?:localhost|127[.]0[.]0[.]1|\[::1\])(?::[0-9]{1,5})?", host)
                        and (not origin or origin == "http://" + host)
                        and site in ("", "same-origin", "none")):
                    return True
        return app.PANEL.valid(self._panel_token())

    @staticmethod
    def _is_panel_route(path):
        """Management endpoints shown in the web panel.
        Model listings stay reachable with the API key alone so that plain
        OpenAI clients can keep discovering models.
        """
        if path.startswith("/accounts"):
            return True
        if path.startswith("/usage") or path.startswith("/v1/usage"):
            return True
        if path.startswith("/activity"):
            return True
        if path.startswith("/tasks") or path.startswith("/scheduler"):
            return True
        if path.startswith("/settings"):
            return True
        if path.startswith("/updates"):
            return True
        if path.startswith("/logs"):
            return True
        # 控制台窗口显隐 / 服务关闭是本机操作者的面板功能，与 /updates、
        # /logs 同属 panel-only。
        if path.startswith("/console"):
            return True
        # The pricing table is the panel's own view of the estimate, not part
        # of the OpenAI-compatible surface: its writes (/pricing/refresh,
        # /pricing/mapping) were already panel-only, and the read side returns
        # the same management state plus resolved project-local file paths.
        if path.startswith("/pricing"):
            return True
        if path.startswith("/agents"):
            return True
        if path.startswith("/codearts"):
            return True
        if path.startswith("/raccoon"):
            return True
        return False

    def _strip_pinned_prefix_only(self):
        """Strip /u/<ref> from self.path; returns False for a malformed ref."""
        app._PINNED.ref = None
        app._PINNED.account = None
        parsed = urlparse(self.path)
        path = parsed.path
        if not path.startswith("/u/"):
            return True
        rest = path[3:]
        ref, sep, tail = rest.partition("/")
        ref = urllib.parse.unquote(ref).strip()
        if not ref or not sep:
            return False
        app._PINNED.ref = ref
        self.path = "/" + tail + (("?" + parsed.query) if parsed.query else "")
        return True

    def _apply_pinned_route(self):
        """Validate the pinned ref and resolve it to exactly one account."""
        if not self._strip_pinned_prefix_only():
            self._error(404, "pinned account route must be /u/<ref>/v1/...",
                        "invalid_request_error")
            return False
        ref = app.pinned_ref()
        if not ref:
            return True
        if app.POOL is None:
            self._error(503, "pinned account '%s' is not usable: account pool is not ready" % ref,
                        "invalid_request_error")
            return False
        account, why = app.POOL.find_unique(ref)
        if account is None:
            status = 409 if why == "is ambiguous" else 404
            self._error(status, "pinned account '%s' %s" % (ref, why),
                        "invalid_request_error")
            return False
        app._PINNED.account = account
        return True

    def _reject_blacklisted_ip(self):
        """Return 403 ip_blocked at entry without touching accounts or usage logs."""
        if not app._ip_blacklist_networks():
            return False
        path = str(getattr(self, "path", "") or "").split("?", 1)[0]
        if app.is_ip_blacklist_exempt(path):
            return False
        peer_ip = (self.client_address[0]
                   if getattr(self, "client_address", None) else "")
        client_ip = app.client_ip_of(peer_ip, getattr(self, "headers", None))
        if app.ip_is_blacklisted(client_ip):
            self._error(403, "access denied: ip blocked", "ip_blocked")
            return True
        return False
