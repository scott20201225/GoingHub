"""ModelRoutes mixin for the public gateway. See wb_proxy for runtime composition."""

import os

import wb_codearts
import wb_modelsdev
import wb_raccoon
import wb_settings
import wb_tiers


def initialize(runtime):
    global app
    app = runtime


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
        requested = self._request_realm()
        pinned = app.pinned_account() if hasattr(app, "pinned_account") else None
        # Match the Go catalog for an unbound key when cross-realm routing is on.
        merge = requested == "all"
        if requested is None and pinned is None:
            override = os.environ.get("WB_GO_AUTO_ROUTE")
            merge = (override == "1" if override is not None else
                     wb_settings.go_options(app.ACCOUNTS_DIR)["go_auto_route"])
        if merge and pinned is None:
            return self._json(200, _all_models_payload(self.key_entry))
        req_realm = app.CURRENT_REALM if requested in (None, "all") else requested
        if req_realm == "codearts":
            return self._get_codearts_models()
        if req_realm == "raccoon":
            return self._get_raccoon_models()
        try:
            entries = app.fetch_models(realm=req_realm)
        except Exception as exc:
            return self._error(502, str(exc))
        # Level 4 is best effort: warm the local cache in the background at
        # most once per cooldown; offline deployments just keep the fallback.
        try:
            wb_modelsdev.refresh_async(app.ACCOUNTS_DIR, log=app.log)
        except Exception:
            pass
        data = [app.model_entry(mid, meta, req_realm) for mid, meta in entries]
        try:
            # web 网关开启时，把三个伪模型（wb-search / wb-fetch /
            # wb-search-fetch）一起列出来，客户端才能在下拉框里选到。
            import wb_webgateway

            if wb_settings.web_gateway(app.ACCOUNTS_DIR).get("enabled"):
                data.extend(wb_webgateway.web_model_entries())
        except Exception:
            pass
        try:
            # 别名开关关着时 effective_model_aliases() 返回空表：别名既不进
            # 清单也不改写请求，原模型名照旧可用。
            aliases = wb_settings.effective_model_aliases(app.ACCOUNTS_DIR)
        except Exception:
            aliases = {}
        pinned = app.pinned_account()
        if pinned is not None:
            # 定址路由宣告的是「这个账号实际能接的模型」：该账号禁用的模型
            # 不出现在清单里，客户端按账号拆 provider 时才不会选到必失败的项。
            data = [m for m in data if not pinned.model_disabled(m.get("id"))]
        # 可选：清单只宣告当前 Key 能用的模型。默认关闭时保持原来的全量
        # 目录语义；打开后，配了模型限制的 Key 不会再看到会被本地 400 拒掉
        # 的项，自动发现型客户端也就不会选到必失败的模型。
        if wb_settings.filter_models_by_key(app.ACCOUNTS_DIR) and self.key_entry:
            # An alias is a client-facing name, so a key restricted to that
            # alias must keep the alias's target in the list: the alias entry
            # appended below is a copy of it. Dropping the target here would
            # make the alias disappear too, and the client would be told it
            # has no model although calling the alias works.
            allowed_targets = {
                target for alias, target in aliases.items()
                if wb_settings.key_allows_model(self.key_entry, alias)
            }
            data = [m for m in data
                    if wb_settings.key_allows_model(self.key_entry, m.get("id"))
                    or m.get("id") in allowed_targets]
        # 可选：清单只宣告当前账号池里至少有一个账号能服务的模型。默认关闭
        # 保持全量目录；PRO ONLY 模型只有在池里有付费账号时才列出。
        if wb_settings.models_only_available(app.ACCOUNTS_DIR):
            data = [m for m in data
                    if app.models_available_for(m.get("id"),
                                            req_realm or app.CURRENT_REALM)]
        # #505: 单向标注——只说「免费账号不可用」，从不宣称可用。数据源就是
        # 调度器拦人用的那份 tier map（上游目录的 `modelTiers`），所以标注与
        # 实际拦截不可能互相矛盾：被门控的模型在本地就被拒，请求根本发不到
        # 上游——这也是「撞到 11158 才写标」那条旧通道后来一直空着的原因。
        # 没有标注 = 未知，不等于可用。
        label_realm = req_realm or app.CURRENT_REALM
        gate_at = wb_tiers.ingested_at(label_realm)
        for m in data:
            if wb_tiers.requires_pro(m.get("id"), label_realm):
                m["entitlement"] = {
                    "source": "catalog",
                    "required": "standard",
                    "at": gate_at,
                }
        # Operator aliases are advertised next to their target (see
        # alias_model_entries): clients that discover the catalogue must be
        # able to see the name they are expected to send.
        data = app.alias_model_entries(data, aliases)
        # Advertise unified names next to their per-exit target, the same way
        # operator aliases are advertised: a client that discovers the
        # catalogue must see the single name it is expected to send.
        try:
            unified = wb_settings.effective_unified_models(app.ACCOUNTS_DIR)
        except Exception:
            unified = {}
        if unified:
            data = app.advertise_unified_models(
                data, unified, req_realm or app.CURRENT_REALM)
        payload = {"object": "list", "data": data,
                   "realm": req_realm or app.CURRENT_REALM}
        # 来源说明（面板展示用）：这批清单是上游 API 实时取的，还是读的
        # 本机桌面缓存文件/内置快照，以及各自的时间戳。
        meta = app.catalog_meta(req_realm)
        if meta:
            payload["catalog"] = meta
        return self._json(200, payload)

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
