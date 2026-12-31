"""ModelRoutes mixin for the public gateway. See wb_proxy for runtime composition."""

import os
import re

import wb_codearts
import wb_modelsdev
import wb_raccoon
import wb_settings
import wb_tiers


_CODEX_EFFORT_DESCS = {
    "none": "Disable extended reasoning.",
    "minimal": "Minimal reasoning for fastest responses.",
    "low": "Light reasoning for simple tasks.",
    "medium": "Balanced reasoning depth.",
    "high": "Deep reasoning for complex problems.",
    "xhigh": "Maximum reasoning depth for the hardest tasks.",
    "max": "Maximum reasoning depth.",
}
_CODEX_UNIVERSAL_EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh"}
_CODEX_MEDIA_MODES = {
    "image_generation", "video_generation", "audio_transcription",
    "text_to_speech", "embeddings",
}
_SEMVER_RE = re.compile(r"^\s*v?(\d+)\.(\d+)(?:\.(\d+))?")


def _parse_semver(raw):
    if not raw:
        return None
    m = _SEMVER_RE.match(str(raw))
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def _is_codex_media_model(entry):
    if not isinstance(entry, dict):
        return True
    mode = str(entry.get("mode") or entry.get("type") or "").strip().lower()
    if mode in _CODEX_MEDIA_MODES:
        return True
    caps = entry.get("capabilities")
    if isinstance(caps, dict):
        for flag in ("image_generation", "video_generation", "audio_transcription", "text_to_speech"):
            if caps.get(flag) is True and not caps.get("chat", False):
                return True
    return False


def _codex_input_modalities(entry):
    mods = entry.get("input_modalities")
    if isinstance(mods, (list, tuple)):
        if any(str(x).strip().lower() == "image" for x in mods):
            return ["text", "image"]
    if any(bool(entry.get(k)) for k in ("supports_vision", "supports_images", "vision", "multimodal")):
        return ["text", "image"]
    return ["text"]


def build_codex_models_payload(models_list, client_version=""):
    """Project /v1/models entries into Codex CLI's GET /codex/models format."""
    ver = _parse_semver(client_version)
    allow_custom_efforts = ver is not None and ver >= (0, 138, 0)
    out = []
    for item in models_list or []:
        if not isinstance(item, dict) or _is_codex_media_model(item):
            continue
        slug = str(item.get("id") or "").strip()
        if not slug:
            continue
        display_name = str(item.get("name") or "").strip() or slug
        raw_efforts = item.get("reasoning_efforts")
        if not raw_efforts and item.get("reasoning_fixed_effort"):
            raw_efforts = [item.get("reasoning_fixed_effort")]
        levels = []
        seen_levels = set()
        for raw in raw_efforts or []:
            lvl = str(raw or "").strip().lower()
            if not lvl:
                continue
            if not allow_custom_efforts:
                if lvl in ("off", "disabled"):
                    lvl = "none"
                if lvl not in _CODEX_UNIVERSAL_EFFORTS:
                    continue
            if lvl in seen_levels:
                continue
            seen_levels.add(lvl)
            desc = _CODEX_EFFORT_DESCS.get(lvl, "Reasoning effort level: %s." % lvl)
            levels.append({"effort": lvl, "description": desc})
        entry = {
            "slug": slug,
            "display_name": display_name,
            "supported_reasoning_levels": levels,
            "shell_type": "shell_command",
            "visibility": "list",
            "supported_in_api": True,
            "priority": len(out),
            "support_verbosity": False,
            "truncation_policy": {"mode": "tokens", "limit": 10000},
            "experimental_supported_tools": [],
            "input_modalities": _codex_input_modalities(item),
            "base_instructions": "Help the user with their coding tasks.",
            "supports_reasoning_summaries": False,
            "supports_parallel_tool_calls": False,
        }
        description = str(
            item.get("description_en")
            or item.get("description")
            or item.get("description_zh")
            or ""
        ).strip()
        if description:
            entry["description"] = description
        default_lvl = str(
            item.get("default_reasoning_effort")
            or item.get("reasoning_default_effort")
            or item.get("reasoning_fixed_effort")
            or ""
        ).strip().lower()
        if default_lvl and not allow_custom_efforts and default_lvl in ("off", "disabled"):
            default_lvl = "none"
        if default_lvl and default_lvl in seen_levels:
            entry["default_reasoning_level"] = default_lvl
        ctx = item.get("context_length")
        try:
            ctx_int = int(ctx) if ctx is not None else 0
        except (TypeError, ValueError):
            ctx_int = 0
        if ctx_int > 0:
            entry["context_window"] = ctx_int
        out.append(entry)
    return {"models": out}


def initialize(runtime):
    global app
    app = runtime


def filter_models_by_selection(models, selection):
    """Restrict a model listing to the panel's 「网关模型清单」 selection.

    `selection` is the list stored by ``/agents/model-selection``:

      * ``None`` or ``[]`` - unrestricted (never saved or nothing ticked):
                             every model stays visible;
      * non-empty list     - only ids in the list survive. Ids that are no
                             longer in the current catalog simply contribute
                             nothing, so the response is the intersection of
                             the saved selection and the catalog.

    The panel itself bypasses this filter (see ``_collect_v1_models_payload``)
    so its checkbox table keeps showing the complete catalog and an unticked
    model can be ticked again.
    """
    if not selection:
        return models
    if not isinstance(models, list):
        return models
    chosen = set()
    for mid in selection:
        value = str(mid or "").strip()
        if value:
            chosen.add(value)
    if not chosen:
        return models
    return [m for m in models
            if isinstance(m, dict) and str(m.get("id") or "") in chosen]


def _is_panel_request(handler):
    """True when the handler carries a valid panel token (catalogue bypass)."""
    try:
        return bool(handler._panel_ok())
    except Exception:
        return False


def _apply_model_selection(data, handler):
    if _is_panel_request(handler):
        return data
    return filter_models_by_selection(
        data, wb_settings.agent_model_selection(app.ACCOUNTS_DIR))


def _all_models_payload(key_entry=None):
    """未定址到单号时的合并目录，按已启用出口汇总并去重。"""
    merged = []
    seen = set()
    filter_by_key = wb_settings.filter_models_by_key(app.ACCOUNTS_DIR) and bool(key_entry)

    def add(items, realm):
        for item in items or []:
            if not isinstance(item, dict):
                continue
            mid = str(item.get("id") or "").strip()
            if not mid or mid.lower() in seen:
                continue
            if filter_by_key and not wb_settings.key_allows_model(key_entry, mid):
                continue
            seen.add(mid.lower())
            row = dict(item)
            row["realm"] = realm
            merged.append(row)

    pool = getattr(app, "POOL", None)
    pool_accounts = list(getattr(pool, "accounts", ()) or ()) if pool is not None else []
    active_wb_realms = {
        (getattr(a, "realm", None) or "intl")
        for a in pool_accounts
        if not getattr(a, "disabled", False) and not getattr(a, "manual_disabled", False)
    }
    exposed = (wb_settings.load(app.ACCOUNTS_DIR) or {}).get("exposed_models") or {}
    for realm in ("intl", "cn"):
        if realm != getattr(app, "CURRENT_REALM", "intl") and realm not in active_wb_realms:
            continue
        try:
            entries = app.fetch_models(realm=realm)
            wb_data = [app.model_entry(mid, meta, realm) for mid, meta in entries]
            allow = exposed.get(realm)
            if isinstance(allow, list) and allow:
                allowed = {str(x).lower() for x in allow}
                wb_data = [m for m in wb_data
                           if str(m.get("id", "")).lower() in allowed]
            add(wb_data, realm)
        except Exception:
            pass
    try:
        cfg = wb_codearts.load_config(app.ACCOUNTS_DIR)
        if wb_codearts.configured_config(cfg):
            add(wb_codearts.model_entries(cfg), "codearts")
    except Exception:
        pass
    try:
        cfg = wb_raccoon.load_config(app.ACCOUNTS_DIR)
        if wb_raccoon.configured_config(cfg):
            add(wb_raccoon.model_entries(cfg), "raccoon")
    except Exception:
        pass
    return {
        "object": "list",
        "data": merged,
        "realm": "all",
        "catalog": {"source": "all"},
    }





def _media_model_v1_entries(handler, realms):
    """Build OpenAI `/v1/models`-compatible entries for media models in `realms`."""
    import wb_media

    out = []
    seen = set()
    filter_by_key = bool(wb_settings.filter_models_by_key(app.ACCOUNTS_DIR)
                         and getattr(handler, "key_entry", None))
    for r in realms:
        if r not in wb_settings.MEDIA_REALMS:
            continue
        try:
            models = handler._media_catalog(r)
        except (wb_media.MediaError, Exception):
            continue
        for m in models or []:
            if not isinstance(m, dict):
                continue
            mid = str(m.get("id") or "").strip()
            if not mid or mid in seen:
                continue
            if filter_by_key and not wb_settings.key_allows_model(handler.key_entry, mid):
                continue
            seen.add(mid)
            entry = {
                "id": mid,
                "object": "model",
                "created": 0,
                "owned_by": "workbuddy",
                "name": m.get("name") or mid,
                "realm": r,
                "kind": "media",
                "tags": list(m.get("tags") or []),
            }
            if m.get("videoGeneration"):
                entry["videoGeneration"] = m["videoGeneration"]
            out.append(entry)
    return out


def _collect_v1_models_payload(handler):
    """Build (status, payload, error_msg) for /v1/models and /codex/models."""
    key_scope = (handler._key_pool_scope()
                 if callable(getattr(handler, "_key_pool_scope", None)) else "")
    if key_scope == "media":
        req = handler._request_realm()
        if req in wb_settings.MEDIA_REALMS:
            m_realm = req
        else:
            m_realm = app._media_realm_for_key(handler)
        media_data = _media_model_v1_entries(handler, [m_realm])
        return 200, {
            "object": "list",
            "data": media_data,
            "realm": m_realm,
            "pool_scope": "media",
        }, None
    requested = handler._request_realm()
    pinned = app.pinned_account() if hasattr(app, "pinned_account") else None
    # Match the Go catalog for an unbound key when cross-realm routing is on.
    merge = requested == "all"
    if requested is None and pinned is None:
        override = os.environ.get("WB_GO_AUTO_ROUTE")
        merge = (override == "1" if override is not None else
                 wb_settings.go_options(app.ACCOUNTS_DIR)["go_auto_route"])
    if merge and pinned is None:
        payload = _all_models_payload(handler.key_entry)
        if not _is_panel_request(handler):
            payload = dict(payload)
            payload["data"] = _apply_model_selection(
                payload.get("data"), handler)
        if key_scope == "all":
            realms = []
            for r in (app.CURRENT_REALM, "cn", "intl"):
                if r in wb_settings.MEDIA_REALMS and r not in realms:
                    realms.append(r)
            existing = {str(m.get("id") or "") for m in (payload.get("data") or [])
                        if isinstance(m, dict)}
            extra = [m for m in _media_model_v1_entries(handler, realms)
                     if m["id"] not in existing]
            payload = dict(payload)
            payload["data"] = list(payload.get("data") or []) + extra
            payload["pool_scope"] = "all"
        return 200, payload, None
    req_realm = app.CURRENT_REALM if requested in (None, "all") else requested
    if req_realm == "codearts":
        cfg = wb_codearts.load_config(app.ACCOUNTS_DIR)
        if not wb_codearts.configured_config(cfg):
            return 503, None, "CodeArts 出口未启用：请到设置页填写 Base URL 和 API Key。"
        try:
            data = wb_codearts.model_entries(cfg)
        except (wb_codearts.CodeArtsAuthError, wb_codearts.CodeArtsError) as exc:
            return 502, None, str(exc)
        if wb_settings.filter_models_by_key(app.ACCOUNTS_DIR) and handler.key_entry:
            data = [m for m in data
                    if wb_settings.key_allows_model(handler.key_entry, m.get("id"))]
        return 200, {
            "object": "list",
            "data": data,
            "realm": "codearts",
            "catalog": wb_codearts.models_meta(cfg),
        }, None
    if req_realm == "raccoon":
        cfg = wb_raccoon.load_config(app.ACCOUNTS_DIR)
        if not wb_raccoon.configured_config(cfg):
            return 503, None, "小浣熊出口未启用：请到设置页打开「启用小浣熊出口」。"
        try:
            data = wb_raccoon.model_entries(cfg)
        except (wb_raccoon.RaccoonAuthError, wb_raccoon.RaccoonError) as exc:
            return 502, None, str(exc)
        try:
            unified = wb_settings.effective_unified_models(app.ACCOUNTS_DIR)
        except Exception:
            unified = {}
        if unified:
            data = app.advertise_unified_models(data, unified, "raccoon")
        if wb_settings.filter_models_by_key(app.ACCOUNTS_DIR) and handler.key_entry:
            data = [m for m in data
                    if wb_settings.key_allows_model(handler.key_entry, m.get("id"))]
        return 200, {
            "object": "list",
            "data": data,
            "realm": "raccoon",
            "catalog": wb_raccoon.models_meta(cfg),
        }, None
    try:
        entries = app.fetch_models(realm=req_realm)
    except Exception as exc:
        return 502, None, str(exc)
    try:
        wb_modelsdev.refresh_async(app.ACCOUNTS_DIR, log=app.log)
    except Exception:
        pass
    data = [app.model_entry(mid, meta, req_realm) for mid, meta in entries]
    try:
        import wb_webgateway

        if wb_settings.web_gateway(app.ACCOUNTS_DIR).get("enabled"):
            data.extend(wb_webgateway.web_model_entries())
    except Exception:
        pass
    # 「网关模型清单」的勾选同时作为客户端发现的白名单：API 客户端的
    # /v1/models 与 /codex/models 只宣告勾选且当前目录里存在的模型。面板
    # 自己带着有效的 X-Panel-Token 仍看完整目录，否则未勾选的模型会被过滤
    # 掉，用户就无法在表里把它勾回来。
    data = _apply_model_selection(data, handler)
    try:
        aliases = wb_settings.effective_model_aliases(app.ACCOUNTS_DIR)
    except Exception:
        aliases = {}
    pinned = app.pinned_account()
    if pinned is not None:
        data = [m for m in data if not pinned.model_disabled(m.get("id"))]
    if wb_settings.filter_models_by_key(app.ACCOUNTS_DIR) and handler.key_entry:
        allowed_targets = {
            target for alias, target in aliases.items()
            if wb_settings.key_allows_model(handler.key_entry, alias)
        }
        data = [m for m in data
                if wb_settings.key_allows_model(handler.key_entry, m.get("id"))
                or m.get("id") in allowed_targets]
    if wb_settings.models_only_available(app.ACCOUNTS_DIR):
        data = [m for m in data
                if app.models_available_for(m.get("id"),
                                            req_realm or app.CURRENT_REALM)]
    label_realm = req_realm or app.CURRENT_REALM
    gate_at = wb_tiers.ingested_at(label_realm)
    for m in data:
        if wb_tiers.requires_pro(m.get("id"), label_realm):
            m["entitlement"] = {
                "source": "catalog",
                "required": "standard",
                "at": gate_at,
            }
    data = app.alias_model_entries(data, aliases)
    try:
        unified = wb_settings.effective_unified_models(app.ACCOUNTS_DIR)
    except Exception:
        unified = {}
    if unified:
        data = app.advertise_unified_models(
            data, unified, req_realm or app.CURRENT_REALM)
    payload = {"object": "list", "data": data,
               "realm": req_realm or app.CURRENT_REALM}
    meta = app.catalog_meta(req_realm)
    if meta:
        payload["catalog"] = meta
    if key_scope == "all":
        m_realms = ([payload["realm"]] if payload["realm"] in wb_settings.MEDIA_REALMS
                    else [r for r in (app.CURRENT_REALM, "cn", "intl") if r in wb_settings.MEDIA_REALMS])
        dedup_realms = []
        for r in m_realms:
            if r not in dedup_realms:
                dedup_realms.append(r)
        existing = {str(m.get("id") or "") for m in payload["data"] if isinstance(m, dict)}
        extra = [m for m in _media_model_v1_entries(handler, dedup_realms)
                 if m["id"] not in existing]
        payload["data"] = list(payload["data"]) + extra
        payload["pool_scope"] = "all"
    return 200, payload, None


class ModelRoutes:
    def _get_codearts_models(self):
        """CodeArts 出口的模型目录：实时拉 codearts2api，失败回退缓存。"""
        cfg = wb_codearts.load_config(app.ACCOUNTS_DIR)
        if not wb_codearts.configured_config(cfg):
            return self._error(
                503, "CodeArts 出口未启用：请到设置页填写 Base URL 和 API Key。",
                "invalid_request_error")
        try:
            data = wb_codearts.model_entries(cfg)
        except wb_codearts.CodeArtsAuthError as exc:
            return self._error(502, str(exc), "invalid_request_error")
        except wb_codearts.CodeArtsError as exc:
            return self._error(502, str(exc), "invalid_request_error")
        if wb_settings.filter_models_by_key(app.ACCOUNTS_DIR) and self.key_entry:
            data = [m for m in data
                    if wb_settings.key_allows_model(self.key_entry, m.get("id"))]
        payload = {
            "object": "list",
            "data": data,
            "realm": "codearts",
            "catalog": wb_codearts.models_meta(cfg),
        }
        return self._json(200, payload)

    def _get_raccoon_models(self):
        """小浣熊出口的模型目录：实时拉 /model_catalog，失败回退兜底。"""
        cfg = wb_raccoon.load_config(app.ACCOUNTS_DIR)
        if not wb_raccoon.configured_config(cfg):
            return self._error(
                503, "小浣熊出口未启用：请到设置页打开「启用小浣熊出口」。",
                "invalid_request_error")
        try:
            data = wb_raccoon.model_entries(cfg)
        except wb_raccoon.RaccoonAuthError as exc:
            return self._error(502, str(exc), "invalid_request_error")
        except wb_raccoon.RaccoonError as exc:
            return self._error(502, str(exc), "invalid_request_error")
        try:
            unified = wb_settings.effective_unified_models(app.ACCOUNTS_DIR)
        except Exception:
            unified = {}
        if unified:
            data = app.advertise_unified_models(data, unified, "raccoon")
        if wb_settings.filter_models_by_key(app.ACCOUNTS_DIR) and self.key_entry:
            data = [m for m in data
                    if wb_settings.key_allows_model(self.key_entry, m.get("id"))]
        payload = {
            "object": "list",
            "data": data,
            "realm": "raccoon",
            "catalog": wb_raccoon.models_meta(cfg),
        }
        return self._json(200, payload)

    def _get_v1_models(self):
        if not self._authorized():
            return
        status, payload, err = _collect_v1_models_payload(self)
        if err is not None:
            return self._error(status, err, "invalid_request_error" if status == 503 else None)
        return self._json(status, payload)

    def _get_codex_models(self, query):
        if not self._authorized():
            return
        status, payload, err = _collect_v1_models_payload(self)
        if err is not None:
            return self._error(status, err, "invalid_request_error" if status == 503 else None)
        client_version = ""
        if isinstance(query, dict):
            vals = query.get("client_version") or []
            if vals:
                client_version = str(vals[0] or "")
        return self._json(200, build_codex_models_payload(payload.get("data") or [], client_version))

    def _get_v1_balance_summary(self):
        if not self._authorized():
            return
        realm = self._request_realm() or app.CURRENT_REALM
        return self._json(200, app.credit_balance_summary(
            realm, allowed_accounts=self._key_allowed_accounts()))

    def _get_v1_usage(self, query):
        if not self._authorized():
            return
        req_realm = query.get('realm', [None])[0] or self.headers.get('X-Realm') or app.CURRENT_REALM
        req_range, req_since, req_until = app.range_query(query)
        # 取数与取校验符必须看到同一套参数（否则 tag 落到另一条缓存条目上），
        # 但"先取戳、再取数、再取一次戳"的配对顺序由 _json_cached 保证。
        return self._json_cached_panel(
            200,
            lambda: app.usage_snapshot(realm=req_realm, range=req_range,
                                   since=req_since, until=req_until),
            lambda: app.usage_snapshot_etag(realm=req_realm, range=req_range,
                                        since=req_since, until=req_until))
