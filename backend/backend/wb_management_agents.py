"""Local client integration, model selection and configuration backups.

The proxy supplies live application state explicitly; this module never imports the launcher.
"""

import os
import re

import wb_catalog
import wb_modelsdev
import wb_settings
import wb_tiers


def agents_client_allowed(app, handler):
    """本请求的来源地址能不能用一键配置（判定见模块级 agents_client_allowed）。"""
    peer = getattr(handler, "client_address", None)
    via_hybrid = app._hybrid_client_ip(
        getattr(handler, "headers", None),
        peer[0] if peer else "",
    )
    if via_hybrid:
        return app.agents_client_allowed((via_hybrid, 0))
    return app.agents_client_allowed(peer)


def agents_base_url_hint(app, handler):
    """Best guess at the URL a local client should point at.

    Derived from the bound socket; a 0.0.0.0 bind is unreachable for a
    client, so it is reported as 127.0.0.1 instead.
    """
    host, port = "", 0
    try:
        host, port = app.Handler._public_address(handler)
    except Exception:
        pass
    host = str(host or "").strip() or "127.0.0.1"
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    return "http://%s:%d/v1" % (host, int(port or 0))


def agents_realm(app, handler, payload):
    """Which exit the one-click config should read its model list from.

    Most specific first, then progressively broader:

      1. an explicit `realm` in the payload - the panel sends its current
         view (VIEW_REALM) and, when an API key is picked, that key's own
         binding;
      2. the exit bound to the key this request authenticated with;
      3. the global switch, CURRENT_REALM.

    Rule 3 alone is not enough, and that is the whole point of this
    helper: switching the panel view or binding a key to `intl` only ever
    affected inference requests (`_request_realm`). `/agents` never
    consulted either, so a picker opened with an `intl` key still listed
    the domestic catalogue and no international model could be selected.
    """
    if isinstance(payload, dict):
        explicit = str(payload.get("realm") or "").strip().lower()
        if explicit in ("intl", "cn"):
            return explicit
    try:
        bound = handler._key_realm()
    except Exception:
        bound = ""
    if bound in ("intl", "cn"):
        return bound
    return app.CURRENT_REALM if app.CURRENT_REALM in ("intl", "cn") else "intl"


def agents_models(app, realm):
    """Flat model list for the picker; bundled intl+cn catalog, deduped.

    Live sources stay out of this path on purpose: the panel must answer
    even when the upstream is down, so a failure here is simply a shorter
    list, never an error.

    `realm` must be threaded through: without it fetch_models() falls back
    to the global CURRENT_REALM, so the picker would list one exit's
    catalogue no matter which exit the operator is configuring for. The
    "intl+cn" in the line above only holds for the bundled fallback
    below, which is what runs when the live catalogue is unavailable.
    """
    models = []
    seen = set()
    try:
        try:
            entries = app.fetch_models(realm=realm)
        except Exception:
            entries = []
        if entries:
            sources = ((mid, meta) for mid, meta in entries)
        else:
            sources = (
                (item.get("id"), item)
                for item in (list(getattr(wb_catalog, "STATIC_INTL_MODELS", []))
                             + list(getattr(wb_catalog, "STATIC_CN_MODELS", [])))
                if isinstance(item, dict)
            )
        for mid, meta in sources:
            mid = str(mid or "").strip()
            if not mid or mid in seen:
                continue
            seen.add(mid)
            meta = meta if isinstance(meta, dict) else {}
            entry = {"id": mid}
            if realm == "intl" and wb_tiers.requires_pro(mid, realm):
                entry["entitlement"] = {"source": "catalog", "required": "standard"}
            # 与 /v1/models 走同一条查找链（上游值 > 内建知识表 > 本地缓存 >
            # 默认）：否则一键配置写进客户端的窗口会和网关自己宣告的对不上
            # （目录里的 contextWindow.defaultLength 只是桌面端的默认档，
            # deepseek-v4.1-flash 是 300k，而网关宣告的是 1M）。
            try:
                ctx, out, _src = wb_modelsdev.lookup(
                    mid, meta.get("maxInputTokens"),
                    meta.get("maxOutputTokens"), directory=app.ACCOUNTS_DIR)
            except Exception:
                ctx = meta.get("maxInputTokens")
                out = meta.get("maxOutputTokens")
            if not ctx:
                window = meta.get("contextWindow")
                if isinstance(window, dict):
                    lengths = window.get("supportedLengths") or []
                    ctx = window.get("defaultLength") or (
                        lengths[-1] if lengths else None)
            if ctx:
                try:
                    entry["context_window"] = int(ctx)
                except (TypeError, ValueError):
                    pass
            if out:
                try:
                    entry["max_output"] = int(out)
                except (TypeError, ValueError):
                    pass
            name = meta.get("name")
            if name:
                entry["name"] = name
            # Vision support flag (DSH and clients use this)
            vision = bool(meta.get("supportsImages")) and not meta.get("disabledMultimodal")
            if mid == "glm-5.3-flash":
                vision = False
            if vision:
                entry["supports_vision"] = True
            # 可选的思考档位交给客户端（DSH 用它生成会话里的档位选择器）。
            # 只宣告目录明确列出档位的模型：固定档位的模型（只有
            # reasoning.effort、没有 supportedEfforts）不列，选了也不会改变
            # 上游实际跑的档位。
            efforts = (meta.get("reasoning") or {}).get("supportedEfforts")
            if isinstance(efforts, (list, tuple)):
                levels = [str(e).strip() for e in efforts
                          if str(e or "").strip()]
                if levels:
                    entry["reasoning_efforts"] = levels
            models.append(entry)
    except Exception:
        pass
    return models


def get_agents_cli(app, handler):
    """Serve wb_agents.py so a remote machine can fetch the configurator.

    No panel session and no loopback check on purpose: the callers are
    other machines, which is the whole point of the CLI (it writes the
    config files on the machine it runs on). The file carries no secrets
    - it is byte-identical to the copy in the repository.
    """
    path = os.path.join(os.path.dirname(os.path.abspath(app.__file__)),
                        "wb_agents.py")
    try:
        with open(path, "rb") as fh:
            body = fh.read()
    except OSError as exc:
        return handler._error(500, "wb_agents.py unavailable: %s" % exc)
    handler.send_response(200)
    handler.send_header("Content-Type", "text/plain; charset=utf-8")
    handler.send_header("Content-Disposition",
                     'inline; filename="wb_agents.py"')
    handler.send_header("Content-Length", str(len(body)))
    if app.cors_origin_allowed(handler.path):
        handler.send_header("Access-Control-Allow-Origin", "*")
    handler.end_headers()
    handler.wfile.write(body)
    return


def get_agents(app, handler, payload):
    if not handler._agents_client_allowed():
        # 远程看板（服务端 / Docker / OpenWrt）：一键配置改的是网关所在
        # 机器的配置目录，到不了用户自己的电脑，直接按不可用返回。
        return handler._json(200, {
            "enabled": False,
            "reason": "agent config is only available from the machine running the gateway",
        })
    wb_agents = app.agents_module()
    keys = []
    try:
        for entry in app.configured_keys():
            if entry.get("enabled"):
                keys.append({
                    "id": entry.get("id"),
                    "name": entry.get("name") or "",
                    "enabled": True,
                    # 出口绑定：面板据此提示「这个 Key 固定走哪个版本」。
                    # 没有它，看板就无法判断写进去的模型客户端调不调得动
                    # ——绑了出口的 Key 换版本会直接 400（_cross_realm_error）。
                    "realm": entry.get("realm") or "",
                })
    except Exception:
        keys = []
    selection = wb_settings.agent_model_selection(app.ACCOUNTS_DIR)
    realm = handler._agents_realm(payload)
    return handler._json(200, {
        "enabled": True,
        # 这份目录属于哪个出口：面板据此在标题旁标注，避免「以为在配
        # 国际版、实际拿到国内版清单」这种看不见的错位。
        "realm": realm,
        "clients": list(wb_agents.overview(app.ACCOUNTS_DIR).values()),
        "models": handler._agents_models(realm),
        # 「网关模型清单」里勾选的模型：一键配置只把这些写进客户端。
        # None（从未保存）时给空列表，由 models_configured 区分「没选过」
        # 与「选了 0 个」——前者 apply 退回完整目录，后者 apply 拒绝。
        "selected_models": selection or [],
        "models_configured": selection is not None,
        # 哪些客户端会把模型清单写进自身配置（前端据此决定「一个都没勾」
        # 时要不要在发请求前拦下来；Claude Code / Codex 不读清单）。
        "model_embedding_clients": sorted(app.MODEL_EMBEDDING_CLIENTS),
        "keys": keys,
        "global_key_set": bool(app.API_KEY),
        "auth_required": app.auth_required(),
        "gateway": {"base_url": handler._agents_base_url_hint()},
    })


def get_agents_model_selection(app, handler):
    """面板在「网关模型清单」勾选的模型（一键配置写进客户端的清单）。"""
    selection = wb_settings.agent_model_selection(app.ACCOUNTS_DIR)
    return handler._json(200, {
        "configured": selection is not None,
        "selected_models": selection or [],
    })


def agents_resolve_key(app, payload, warnings):
    """Pick the gateway key to hand to the client, per the payload.

    Returns the key string, or None when the request should fail. The
    failure message is appended to `warnings` only for the soft-fallback
    case; hard failures raise via the caller's 400 mapping.
    """
    wb_agents = app.agents_module()
    key_id = str(payload.get("key_id") or "").strip()
    if key_id == "__global":
        return app.API_KEY or None
    keys = app.configured_keys()
    if key_id:
        for entry in keys:
            if entry.get("id") == key_id:
                return entry.get("key") or None
        raise wb_agents.AgentConfigError(
            "no configured key with id %r" % key_id)
    # Default: the global key when set, else the first enabled panel key.
    if app.API_KEY:
        return app.API_KEY
    for entry in keys:
        if entry.get("enabled"):
            return entry.get("key") or None
    return None


def agents_apply(app, handler, payload):
    wb_agents = app.agents_module()
    client_id = str(payload.get("client") or payload.get("client_id") or "").strip()
    if not client_id:
        return handler._error(400, "client is required", "invalid_request_error")
    base_url = str(payload.get("base_url") or "").strip()
    if not re.match(r"^https?://", base_url):
        return handler._error(
            400, "base_url must start with http:// or https://",
            "invalid_request_error")
    model = str(payload.get("model") or "").strip() or None
    # 补模型规格（上下文窗口 / 输出上限 / 思考档位）必须和下拉框用同一个
    # 出口的目录：否则国际版模型在这里查不到规格，写进客户端的清单里只剩
    # 一个 id，DSH / Crush 这类客户端拿不到档位控件。
    realm = handler._agents_realm(payload)
    models = payload.get("models")
    if models is None:
        # 前端没带清单（老看板 / 直接调接口）：优先用「网关模型清单」里
        # 勾选的模型；从未保存过勾选（升级前的老安装）才退回该出口的
        # 完整目录。
        selection = wb_settings.agent_model_selection(app.ACCOUNTS_DIR)
        if selection is None:
            models = handler._agents_models(realm)
            if realm == "intl":
                def _account_paid(account):
                    paid = account.tier_paid() if hasattr(account, "tier_paid") else None
                    if paid is not None:
                        return paid is True
                    return bool(getattr(account, "is_paid_user", False))
                if not any(
                    account.realm == "intl" and account.enabled and _account_paid(account)
                    for account in (app.POOL.accounts if app.POOL else [])
                ):
                    models = [model for model in models if not model.get("entitlement")]
        else:
            models = [{"id": mid} for mid in selection]
    if not isinstance(models, list):
        return handler._error(400, "models must be a list",
                           "invalid_request_error")
    # A runaway picker must not turn into a megabyte config file.
    models = models[:80]
    cleaned_models = []
    for item in models:
        if isinstance(item, dict) and item.get("id"):
            cleaned_models.append(item)
        elif isinstance(item, str) and item.strip():
            cleaned_models.append({"id": item.strip()})
    # 看板只送模型 id，而 DSH / Crush 这类客户端要求把规格写进自己的配置
    # （上下文窗口、输出上限、思考档位）。这里按 id 把网关自己的目录规格
    # 补上（见 enrich_agent_models），显式带来的字段优先——否则一键配置
    # 写出来的模型列表只有 id，客户端就只能吃自己的内置默认值。
    try:
        specs = {}
        for spec in handler._agents_models(realm):
            if isinstance(spec, dict) and spec.get("id"):
                specs[str(spec["id"])] = spec
    except Exception:
        specs = {}
    cleaned_models = app.enrich_agent_models(cleaned_models, specs)
    if not cleaned_models and client_id in app.MODEL_EMBEDDING_CLIENTS:
        return handler._error(
            400,
            "请先在「网关模型清单」中勾选至少一个模型：只有勾选的模型"
            "才会写入客户端配置",
            "invalid_request_error")
    warnings = []
    try:
        api_key = handler._agents_resolve_key(payload, warnings)
    except wb_agents.AgentConfigError as exc:
        return handler._error(400, str(exc), "invalid_request_error")
    if not api_key:
        if app.auth_required():
            return handler._error(
                400, "no gateway key available - 请先配置 API Key",
                "invalid_request_error")
        api_key = "wb-local"
        warnings.append("gateway has no key configured; wrote placeholder "
                        "'wb-local' (auth is off, so any value works)")
    try:
        result = wb_agents.integrate(
            app.ACCOUNTS_DIR, client_id, base_url, api_key,
            model=model, models=cleaned_models)
    except wb_agents.AgentConfigError as exc:
        return handler._error(400, str(exc), "invalid_request_error")
    except Exception as exc:
        return handler._error(500, "agents apply failed: %s" % exc)
    result["warnings"] = warnings
    app.log("agents apply: client=%s base_url=%s model=%s files=%d"
        % (client_id, base_url, model or "-", len(result.get("files") or [])),
        tag="agents")
    return handler._json(200, result)


def agents_restore(app, handler, payload):
    wb_agents = app.agents_module()
    client_id = str(payload.get("client") or payload.get("client_id") or "").strip()
    if not client_id:
        return handler._error(400, "client is required", "invalid_request_error")
    try:
        result = wb_agents.restore(app.ACCOUNTS_DIR, client_id)
    except wb_agents.AgentConfigError as exc:
        return handler._error(400, str(exc), "invalid_request_error")
    except Exception as exc:
        return handler._error(500, "agents restore failed: %s" % exc)
    app.log("agents restore: client=%s files=%d"
        % (client_id, len(result.get("restored") or [])), tag="agents")
    return handler._json(200, result)


def agents_model_selection(app, handler, payload):
    """保存「网关模型清单」里勾选的模型；空列表是合法输入（全部取消）。"""
    models = payload.get("models")
    if models is None:
        return handler._error(400, "models is required", "invalid_request_error")
    if not isinstance(models, list):
        return handler._error(400, "models must be a list",
                           "invalid_request_error")
    try:
        selection = wb_settings.set_agent_model_selection(app.ACCOUNTS_DIR, models)
    except wb_settings.SettingsCorrupt as exc:
        return handler._error(409, str(exc), "settings_corrupt")
    app.log("agents model selection: %d model(s)" % len(selection),
        tag="agents")
    return handler._json(200, {
        "ok": True,
        "configured": True,
        "selected_models": selection,
    })
