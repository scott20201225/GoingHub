"""Panel sessions, external access grants, log management and software updates.

The proxy supplies live application state explicitly; this module never imports the launcher.
"""

import time

import wb_external_api
import wb_settings
import wb_time
import wb_update_request
import wb_updates
import wb_upstream_pool


def get_panel_status(app, handler):
    # Answer without a token: the dashboard needs to know whether to
    # show the login screen before it can hold a session.
    crypto_ok, crypto_reason = wb_settings.check_pbkdf2_available()
    info = {
        "panel_password_required": True,
        "panel_password_is_default": wb_settings.panel_password_is_default(app.ACCOUNTS_DIR),
        "authenticated": handler._panel_ok(),
        "crypto_ok": crypto_ok,
        "outbound_tls": wb_upstream_pool.tls_status(),
    }
    if not crypto_ok:
        info["crypto_error"] = crypto_reason
    settings_err = wb_settings.settings_load_error(app.ACCOUNTS_DIR)
    if settings_err:
        info["settings_parse_error"] = settings_err
    # Whether a key exists is not a secret; its value never leaves the
    # process, and the settings endpoint only reports a masked form.
    info["api_key_set"] = bool(app.API_KEY)
    return handler._json(200, info)


def get_external_accounts(app, handler, query):
    started = time.time()
    path = handler.path.split("?")[0]
    if not handler._external_authorized("account:read"):
        if handler._external_auth_failure_status() != 401:
            handler._external_call_log(
                path, "GET", handler._external_auth_failure_status(), "", started)
        return
    realm = handler._external_realm((query.get("realm") or [""])[0])
    if not realm:
        return handler._external_error(path, "GET", "", started, 400,
                                    "realm must be cn or intl")
    if app.POOL is None:
        return handler._external_error(path, "GET", realm, started, 503,
                                    "account pool unavailable", "api_error")
    try:
        rows = [wb_external_api.sanitize_account(row)
                for row in app.account_views(realm=realm)]
    except Exception as exc:
        app.log("external API account list failed: %s" % str(exc)[:240],
            level="WARN", tag="api")
        return handler._external_error(path, "GET", realm, started, 503,
                                    "account list unavailable",
                                    "api_error")
    return handler._external_json(path, "GET", realm, started, 200,
                               {"object": "list", "realm": realm,
                                "accounts": rows})


def get_external_authorize_status(app, handler, request_id):
    started = time.time()
    path = handler.path.split("?")[0]
    if not handler._external_authorized("account:auth"):
        if handler._external_auth_failure_status() != 401:
            handler._external_call_log(
                path, "GET", handler._external_auth_failure_status(), "", started)
        return
    key_id = (getattr(handler, "external_key_entry", None) or {}).get("id") or ""
    claimed = app.EXTERNAL_AUTH_REQUESTS.claim_poll(request_id, key_id)
    if claimed is None:
        return handler._external_error(path, "GET", "", started, 404,
                                    "unknown authorization request",
                                    "not_found")
    item, should_poll = claimed
    realm = item.get("realm") or ""
    result = item.get("result")
    if should_poll:
        if app.POOL is None:
            app.EXTERNAL_AUTH_REQUESTS.release_poll(request_id, key_id)
            return handler._external_error(path, "GET", realm, started, 503,
                                        "account pool unavailable", "api_error")
        try:
            result = app.POOL.poll_login(item.get("state"))
        except Exception as exc:
            app.log("external API authorization poll failed: %s" % str(exc)[:240],
                level="WARN", tag="api")
            result = {"status": "error",
                      "message": "could not query authorization status"}
        status = str((result or {}).get("status") or "pending")
        if status == "ok":
            result = {
                "status": "ok",
                "account": wb_external_api.sanitize_account(
                    (result or {}).get("account") or {}),
            }
            finished = app.EXTERNAL_AUTH_REQUESTS.finish(
                request_id, result, key_id)
            if finished is not None:
                result = finished.get("result") or result
        elif status in ("expired", "error", "unknown"):
            result = {"status": status,
                      "message": "authorization failed"}
            finished = app.EXTERNAL_AUTH_REQUESTS.finish(
                request_id, result, key_id)
            if finished is not None:
                result = finished.get("result") or result
        else:
            app.EXTERNAL_AUTH_REQUESTS.release_poll(request_id, key_id)
            result = {"status": "pending",
                      "message": "waiting for browser login"}
    elif result is None:
        # Another request owns the single upstream poll.  Return promptly
        # instead of duplicating the login-state exchange.
        result = {"status": "pending",
                  "message": "authorization check in progress"}
    payload = {"request_id": request_id, "realm": realm}
    payload.update(result or {"status": "pending"})
    return handler._external_json(path, "GET", realm, started, 200, payload)


def get_external_keys(app, handler):
    if not handler._panel_ok():
        return handler._error(401, "panel password required", "invalid_request_error")
    live = wb_external_api.list_keys(app.ACCOUNTS_DIR)
    deleted = wb_external_api.list_keys(app.ACCOUNTS_DIR, include_deleted=True)
    deleted = [row for row in deleted if row.get("deleted_at")]
    return handler._json(200, {
        "keys": [wb_external_api.panel_key_view(row) for row in live],
        "deleted_keys": [wb_external_api.panel_key_view(row) for row in deleted],
        "scopes": list(wb_external_api.SUPPORTED_SCOPES),
    })


def get_external_call_records(app, handler, query):
    if not handler._panel_ok():
        return handler._error(401, "panel password required", "invalid_request_error")
    # 默认走服务端分页；只有明确传入旧的 limit 参数时才保留兼容形状。
    if "page" in query or "page_size" in query or "limit" not in query:
        try:
            page = int((query.get("page") or ["1"])[0])
        except (TypeError, ValueError):
            page = 1
        try:
            page_size = int((query.get("page_size") or ["20"])[0])
        except (TypeError, ValueError):
            page_size = 20
        result = wb_external_api.recent_calls_page(
            app.USAGE_DIR, page=page, page_size=page_size)
    else:
        # Keep the old limit-only read shape usable for older panel clients.
        try:
            limit = int((query.get("limit") or ["100"])[0])
        except (TypeError, ValueError):
            limit = 100
        limit = max(1, min(wb_external_api.CALL_LOG_MAX_RECORDS, limit))
        ordered = wb_external_api.recent_calls(
            app.USAGE_DIR, limit=wb_external_api.CALL_LOG_MAX_RECORDS)
        rows = ordered[:limit]
        result = {
            "records": rows,
            "page": 1,
            "page_size": limit,
            "total": len(ordered),
            "pages": 1,
        }
    rows = result["records"]
    names = {row.get("id"): row.get("name") for row in
             wb_external_api.list_keys(app.ACCOUNTS_DIR, include_deleted=True)}
    for row in rows:
        row["key_name"] = names.get(row.get("key_id")) or "已删除 Key"
    return handler._json_panel(200, result)


def external_keys_post(app, handler):
    if not handler._panel_ok():
        return handler._error(401, "panel password required", "invalid_request_error")
    payload = handler._payload_or_error()
    if payload is None:
        return
    action = str(payload.get("action") or "create").strip().lower()
    current = wb_external_api.list_keys(app.ACCOUNTS_DIR)
    by_id = {row.get("id"): row for row in current}
    if action == "create":
        name = str(payload.get("name") or "").strip() or "未命名"
        scopes = wb_external_api._clean_scopes(payload.get("scopes"))
        if not scopes:
            return handler._error(400, "at least one supported scope is required",
                               "invalid_request_error")
        secret = wb_external_api.new_key()
        saved = wb_external_api.save_keys(
            app.ACCOUNTS_DIR,
            [{"name": name, "key": secret, "scopes": scopes, "enabled": True}],
            delete_ids=[],
        )
        row = next((item for item in saved if item.get("key") == secret), None)
        return handler._json(200, {"key": secret,
                                "entry": wb_external_api.panel_key_view(row or {})})
    wanted = str(payload.get("id") or "").strip()
    old = by_id.get(wanted)
    if old is None:
        return handler._error(404, "no such external API key", "not_found")
    if action == "delete":
        wb_external_api.save_keys(app.ACCOUNTS_DIR, [], delete_ids=[wanted])
        return handler._json(200, {"deleted": True, "id": wanted})
    if action != "update":
        return handler._error(400, "unknown external API key action", "invalid_request_error")
    updated = dict(old)
    if "name" in payload:
        updated["name"] = str(payload.get("name") or "").strip() or old.get("name")
    if "scopes" in payload:
        scopes = wb_external_api._clean_scopes(payload.get("scopes"))
        if not scopes:
            return handler._error(400, "at least one supported scope is required",
                               "invalid_request_error")
        updated["scopes"] = scopes
    if "enabled" in payload:
        updated["enabled"] = payload.get("enabled") is not False
    saved = wb_external_api.save_keys(app.ACCOUNTS_DIR, [updated], delete_ids=[])
    row = next((item for item in saved if item.get("id") == wanted), None)
    if row is None:
        # Deleting a key wins over an update built from a stale panel
        # snapshot.  Never acknowledge a credential that no longer exists.
        return handler._error(404, "no such external API key", "not_found")
    return handler._json(200, {"entry": wb_external_api.panel_key_view(row)})


def get_updates(app, handler):
    """What the running build is, and whether a newer stable release exists.

    Read-only and cheap: it reports the last check's outcome, never runs
    one. The panel's "check now" is the POST below.
    """
    if not handler._authorized():
        return
    if app.UPDATES:
        payload = app.UPDATES.status()
    else:
        payload = {
            "current_version": app.running_version(),
            "latest_version": None, "update_available": False,
            "enabled": wb_settings.update_check_enabled(app.ACCOUNTS_DIR),
            "checking": False, "last_attempt": None, "last_success": None,
            "last_error": "", "release_url": "", "latest_tag": "",
            "published_at": "",
            "msg": "更新检查未运行",
        }
    payload.update(wb_update_request.status())
    return handler._json(200, payload)


def get_update_backups(app, handler):
    """What a rollback could restore, for the panel's rollback card.

    Read-only: it lists the backups the registered executor kept, says which
    ones are complete (and why not, when they are not), and reports the
    retention setting so the card can explain an empty list. The panel never
    sees a path - only versions, sizes and times.
    """
    if not handler._authorized():
        return
    try:
        payload = wb_update_request.backups()
    except Exception as exc:
        payload = {"source": "", "backups": [],
                   "msg": "无法读取备份列表: %s" % str(exc)[:120]}
    payload["current_version"] = app.running_version()
    payload["keep_backups"] = wb_settings.keep_backups(app.ACCOUNTS_DIR)
    payload["keep_backups_max"] = wb_settings.MAX_KEEP_BACKUPS
    payload["rollback_enabled"] = wb_update_request.install_enabled()
    return handler._json(200, payload)


def get_logs(app, handler, query):
    if not handler._authorized():
        return
    try:
        limit = int(query.get("limit", ["200"])[0])
    except (ValueError, TypeError):
        limit = 200
    level = query.get("level", [""])[0]
    tag = query.get("tag", [""])[0]
    search = query.get("search", [""])[0]
    try:
        since_id = int(query.get("since_id", ["0"])[0])
    except (ValueError, TypeError):
        since_id = 0
    result = app.get_logs(limit=limit, level=level, tag=tag, search=search, since_id=since_id)
    # 面板要据 mode 决定顶部文案（内存保留 vs 落库保留）与是否显示库容量，
    # 所以把模式与库统计一并带回；统计失败不该让整个日志请求失败。
    result["mode"] = "db" if app._log_db_active() else "memory"
    if app._log_db_active():
        try:
            stats = app.LOG_STORE.stats() or {}
        except Exception:
            stats = {}
        result["stored"] = stats.get("rows", 0)
        result["db_bytes"] = stats.get("bytes", 0)
    return handler._json_panel(200, result)


def get_logs_export(app, handler):
    if not handler._authorized():
        return
    log_data = app.get_logs(limit=5000)
    # 导出走的是 send_response/wfile，不经过 _json_panel，所以掩码得自己来：
    # 新写入的条目在 add_log_entry 里已掩码，但落库打开之前的历史行仍是明文，
    # 直接拼进下载文件就把「出口脱敏」这条从侧门绕过去了。
    lines = [f"[{item['ts']}] [{item['level']}] [{item['tag']}] {app._mask_text(str(item['msg']))}"
             for item in log_data["logs"]]
    text_content = "\n".join(lines).encode("utf-8")
    filename = f"wb-proxy-{wb_time.strftime('%Y%m%d-%H%M%S')}.log"
    handler.send_response(200)
    handler.send_header("Content-Type", "text/plain; charset=utf-8")
    handler.send_header("Content-Disposition", f'attachment; filename="{filename}"')
    handler.send_header("Content-Length", str(len(text_content)))
    if app.cors_origin_allowed(handler.path):
        handler.send_header("Access-Control-Allow-Origin", "*")
    handler.end_headers()
    handler.wfile.write(text_content)
    return


def get_settings_reveal(app, handler, query):
    # The panel only ever draws masked keys, so copying one needs an
    # explicit request. Panel session required, API key is not enough.
    if not handler._panel_ok():
        return handler._error(401, "panel password required", "invalid_request_error")
    wanted = (query.get("id") or [""])[0]
    for entry in app.configured_keys():
        if entry.get("id") == wanted:
            return handler._json(200, {"id": wanted, "key": entry.get("key") or ""})
    return handler._error(404, "no such key", "invalid_request_error")


def panel(app, handler, path):
    """Panel login, logout and the settings screen (password + API key)."""
    payload = handler._payload_or_error()
    if payload is None:
        return
    if path == "/panel/login":
        peer_ip = handler.client_address[0] if hasattr(handler, "client_address") and handler.client_address else "127.0.0.1"
        # 限流键不能直接取对端地址：反代后对端是代理本身，见 login_rate_limit_key
        client_ip = app.login_rate_limit_key(peer_ip, getattr(handler, "headers", None))
        now = time.time()
        with app._login_lock:
            app._prune_login_attempts(now)
            attempts = [t for t in app._login_attempts.get(client_ip, []) if now - t < 60]
            app._login_attempts[client_ip] = attempts
            if len(attempts) >= 5:
                wait_sec = int(60 - (now - attempts[0]))
                return handler._error(
                    429, f"too many login attempts, please wait {max(1, wait_sec)}s",
                    "rate_limit_error", reset_at=attempts[0] + 60)
        password = str(payload.get("password") or "")
        try:
            valid = wb_settings.verify_panel_password(app.ACCOUNTS_DIR, password)
        except (wb_settings.PanelPasswordCryptoError, wb_settings.SettingsCorrupt) as exc:
            app.log("panel      : failed verifying password: %s" % exc)
            return handler._error(500, str(exc), "server_error")
        if not valid:
            with app._login_lock:
                app._login_attempts.setdefault(client_ip, []).append(now)
            # Small backoff delay to mitigate automated brute force
            time.sleep(0.5)
            return handler._error(401, "invalid panel password", "invalid_request_error")
        with app._login_lock:
            app._login_attempts.pop(client_ip, None)
        token = app.PANEL.create()
        return handler._json(200, {
            "ok": True,
            "token": token,
            "using_default_password": wb_settings.panel_password_is_default(app.ACCOUNTS_DIR),
        })
    if path == "/panel/logout":
        app.PANEL.revoke(handler._panel_token())
        return handler._json(200, {"ok": True})
    # Everything past this point requires an authenticated panel session.
    if not handler._panel_ok():
        return handler._error(401, "panel password required", "invalid_request_error")
    if path == "/panel/password":
        current = str(payload.get("current") or "")
        new = str(payload.get("new") or "")
        try:
            valid = wb_settings.verify_panel_password(app.ACCOUNTS_DIR, current)
        except (wb_settings.PanelPasswordCryptoError, wb_settings.SettingsCorrupt) as exc:
            app.log("panel      : failed verifying current password: %s" % exc)
            return handler._error(500, str(exc), "server_error")
        if not valid:
            return handler._error(401, "current password is wrong", "invalid_request_error")
        if len(new) < 4:
            return handler._error(400, "new password must be at least 4 characters", "invalid_request_error")
        try:
            wb_settings.set_panel_password(app.ACCOUNTS_DIR, new)
        except (wb_settings.PanelPasswordCryptoError, wb_settings.SettingsCorrupt) as exc:
            app.log("panel      : failed setting password: %s" % exc)
            return handler._error(500, str(exc), "server_error")
        app.log("panel      : password changed")
        current_tok = handler._panel_token()
        if new != wb_settings.DEFAULT_PANEL_PASSWORD:
            # Rotating the password invalidates every other browser session
            # while keeping this caller's session alive so in-flight polls
            # on the same tab cannot race into a spurious 401 logout.
            app.PANEL.revoke_others(current_tok)
        token = (current_tok if (current_tok and app.PANEL.valid(current_tok))
                 else app.PANEL.create())
        return handler._json(200, {
            "ok": True, "token": token,
            "using_default_password":
                new == wb_settings.DEFAULT_PANEL_PASSWORD,
        })
    return handler._error(404, "not found", "invalid_request_error")


def update_check(app, handler):
    """Run one release check now, on the operator's explicit request.

    Inline rather than "started, poll /updates": it is a single bounded
    GitHub request, and the answer is what the button is for. `manual=True`
    ignores both the daily switch and the 24h window.
    """
    if not app.UPDATES:
        return handler._json(200, {"ok": False, "msg": "更新检查未运行"})
    status = app.UPDATES.check(manual=True)
    status.update(wb_update_request.status())
    status["ok"] = True
    return handler._json(200, status)


def update_install(app, handler):
    """Queue the checked stable release for the root-owned systemd worker."""
    if not app.UPDATES:
        return handler._json(503, {"ok": False, "msg": "更新检查未运行"})
    status = app.UPDATES.status()
    if status.get("last_error"):
        return handler._json(409, {"ok": False, "msg": "请先成功检查更新"})
    if not status.get("update_available"):
        return handler._json(409, {"ok": False, "msg": "当前没有可安装的新版本"})
    if not status.get("latest_tag") or not status.get("release_url"):
        return handler._json(409, {"ok": False, "msg": "请先点击立即检查更新"})
    try:
        host, public_port = app.Handler._public_address(handler)
        lan = host not in ("127.0.0.1", "::1", "localhost")
        queued = wb_update_request.request_install(
            status["latest_tag"], status["current_version"],
            port=public_port, lan=lan,
            repo=wb_updates.configured_repository())
    except wb_update_request.UpdateRequestError as exc:
        return handler._json(409, {"ok": False, "msg": str(exc)})
    queued["ok"] = True
    return handler._json(202, queued)


def update_rollback(app, handler, payload):
    """Restore one retained backup, on the operator's explicit request.

    409 with a Chinese reason for everything the panel could have got wrong:
    an unknown version, a half-written backup, or a task already in flight.
    """
    version = str(payload.get("version") or "").strip()
    if not version:
        return handler._json(409, {"ok": False, "msg": "请选择要回退的版本"})
    try:
        host, public_port = app.Handler._public_address(handler)
        lan = host not in ("127.0.0.1", "::1", "localhost")
        queued = wb_update_request.request_rollback(
            version, app.running_version(),
            port=public_port, lan=lan)
    except wb_update_request.UpdateRequestError as exc:
        return handler._json(409, {"ok": False, "msg": str(exc)})
    queued["ok"] = True
    return handler._json(202, queued)


def logs_clear(app, handler, payload):
    app.clear_logs()
    return handler._json(200, {"ok": True})
