"""MediaRoutes mixin for the public gateway. See wb_proxy for runtime composition."""

import base64
from urllib.parse import urlparse, parse_qs
import re
import time
import wb_accounts
import wb_classic_media
import wb_media
import wb_media_client
import wb_pool_scope
import wb_pool_text
import wb_raccoon
import wb_settings


def initialize(runtime):
    global app
    app = runtime





class MediaRoutes:
    def _media_config(self):
        return wb_settings.media_config(app.ACCOUNTS_DIR)

    def _media_realm(self, config):
        """这次媒体请求走哪个出口：Key 绑定优先，否则自动选择可用出口。"""
        return app._media_realm_for_key(self)

    def _media_prepare(self, path, payload, config):
        """挑出模型、拼好请求体。**一个字节都不发**。

        放在这里而不是散在路由里，是因为「参数不对」和「上游拒绝」必须能分开：
        前者一分钱没花、不进冷却，后者可能已经扣过积分。
        """
        realm = self._media_realm(config)
        kind = "edit" if path in ("/v1/images/edits", "/images/edits") else "generate"
        prompt = payload.get("prompt")
        if not isinstance(prompt, str) or prompt.strip() == "":
            raise wb_media.MediaError("INVALID_ARGS", "prompt 必填，且必须是非空字符串")
        requested = payload.get("model")
        if isinstance(requested, str) and requested.strip():
            blocked = self._key_model_error(requested.strip())
            if blocked:
                raise wb_media.MediaError("NO_MEDIA_MODEL", blocked)
        models = self._media_catalog(realm)
        tag = (wb_media.TAG_IMAGE_TO_IMAGE if kind == "edit"
               else wb_media.TAG_TEXT_TO_IMAGE)
        models = self._media_models_allowed(models)
        model = wb_media.pick_model(models, payload.get("model"), tag)
        size = wb_media.check_size(payload.get("size"))
        count = payload.get("n")
        if count is None or count == "":
            count = 1
        try:
            count = int(count)
        except (TypeError, ValueError):
            raise wb_media.MediaError("INVALID_ARGS", "n 必须是整数 1")
        if kind == "edit":
            images = self._media_images(payload)
            if not images:
                raise wb_media.MediaError("INVALID_ARGS", "改图要带 image")
            body = wb_media.build_edit_body(model["id"], prompt, size, images)
            mode = "edit"
        else:
            body = wb_media.build_image_body(model["id"], prompt, size, count)
            mode = "generate"
        wanted = app._as_text(payload.get("response_format")) or "url"
        if wanted not in ("url", "b64_json"):
            raise wb_media.MediaError(
                "INVALID_ARGS",
                "response_format 只能是 url 或 b64_json（给定 %r）" % wanted)
        return {"realm": realm, "kind": kind, "mode": mode, "model": model,
                "body": body, "size": size, "response_format": wanted}

    def _media_images(self, payload):
        """把客户端给的输入图归一成 data URL 数组。

        只接受 data URL 与公网 http(s)：本地路径在 `classify_image_input` 里就被拒，
        公网 URL 由 client 层过公网地址校验并禁掉 3xx 跟随。见 docs/MEDIA-IMPL.md §13.1。
        """
        raw = payload.get("image")
        values = raw if isinstance(raw, list) else ([raw] if raw is not None else [])
        return [wb_media_client.resolve_input_image(value) for value in values]

    def _media_catalog(self, realm):
        """该区的媒体模型清单：内存 → 留档副本 → 现拉一次。"""
        allowed = self._key_allowed_accounts()
        payload = app._catalog_raw.get(realm)
        if payload is None:
            payload = app.read_catalog_dump(realm)
            if payload is not None:
                app._catalog_raw[realm] = payload
        if payload is None:
            texts, medias = app._ensure_pools()
            account = (medias.pick(realm=realm, allowed=allowed)
                       if medias is not None
                       else app.representative_account(
                           realm=realm, scope=wb_pool_scope.SCOPE_MEDIA))
            if account is None:
                detail = medias.empty_detail(realm) if medias is not None else "该区没有可用账号。"
                # 没有账号是上游暂时不可用，不是媒体路由不存在。404 会让
                # 客户端把“稍后重试”误判成“这个部署没有媒体能力”。
                raise wb_media.MediaError("UPSTREAM", detail)
            payload = wb_media_client._get_json(
                account, wb_media_client.CONFIG_PATH,
                wb_media_client.CONFIG_TIMEOUT_SECONDS)
            app._catalog_raw[realm] = payload
        models = wb_media.media_models(payload)
        if not models:
            raise wb_media.MediaError(
                "NO_MEDIA_MODEL",
                "该区目录里没有任何媒体模型（该账号可能没有生图权限）")
        return models

    def _media_models_allowed(self, models):
        """Hide media models this API key is not allowed to call."""
        allowed = []
        for model in models:
            if not self._key_model_error(model.get("id")):
                allowed.append(model)
        if not allowed:
            raise wb_media.MediaError(
                "NO_MEDIA_MODEL",
                "当前 API Key 的模型白名单不包含任何该出口的媒体模型")
        return allowed

    def _pick_media_account(self, realm, model_id, cost_hint, excluded):
        """挑一个账号跑这次媒体请求：四道闸门全过才派发。

        与 chat 共用同一个 `POOL.pick()`，所以面板权重、临期积分优先、轮转、账号级
        熔断全都自动继承（`note_error(model=…)` 只写模型级冷却，画图失败不连累 chat）。
        这里补的是 `pick()` 不知道、但 chat 在 `open_upstream()` 里做了的四件事：
        派发前刷新护栏、连坐暂停、Key 的账号白名单、钉住的账号。
        """
        app.apply_daily_guards()
        app.apply_reserve_credits()
        hold = app.restriction_hold_remaining(realm)
        if hold > 0:
            # 整池暂停期间一个上游请求都不发：继续打只会把同设备的其它账号送走。
            raise wb_media.MediaError(
                "RATE_LIMIT",
                "上游账号级限制生效中（整池暂停），%d 秒后再试" % (int(hold) + 1))
        allowed = self._key_allowed_accounts()
        require_media_scope = (
            callable(getattr(self, "_key_pool_scope", None))
            and self._key_pool_scope() == "media"
        )
        _, medias = app._ensure_pools()
        if medias is None:
            raise wb_media.MediaError("UPSTREAM", "账号池未加载")
        pinned = app.pinned_account()
        if pinned is not None:
            try:
                medias.require(pinned, require_media_scope=require_media_scope)
            except wb_pool_scope.ScopeViolation as exc:
                raise wb_media.MediaError("AUTH", str(exc))
            except wb_pool_text.PoolBoundaryBlocked as exc:
                raise wb_media.MediaError("NO_ROUTE", str(exc))
            if allowed is not None and pinned.uid not in allowed:
                raise wb_media.MediaError("AUTH", "钉住的账号不在本 Key 的绑定范围内")
            if pinned.realm != realm:
                raise wb_media.MediaError(
                    "INVALID_ARGS",
                    "钉住的账号属于 %s 出口，媒体只走 %s" % (pinned.realm, realm))
            if not pinned.ready(model=model_id):
                raise wb_media.MediaError(
                    "UPSTREAM", "钉住的账号此刻不可用：%s"
                    % pinned.unavailable_reason(model=model_id))
            ok, reason = app.media_budget_ok(pinned, cost_hint, model=model_id)
            if not ok:
                raise wb_media.MediaError(
                    "NO_CREDIT", "钉住的账号付不起这次调用：%s" % reason)
            return pinned
        skipped = []
        for _ in range(4):
            account = medias.pick(realm=realm, exclude=excluded, model=model_id,
                                  allowed=allowed,
                                  require_media_scope=require_media_scope)
            if account is None:
                if skipped:
                    # 有账号、但都被预算刷掉了：说清是谁差多少，别让人以为是池子空了。
                    raise wb_media.MediaError(
                        "NO_CREDIT",
                        "没有账号付得起这次调用（预估 %g 积分）：%s"
                        % (cost_hint, "；".join(skipped)))
                raise wb_media.MediaError(
                    "UPSTREAM", "没有可用账号跑这次媒体请求；"
                    + medias.empty_detail(realm, require_media_scope=require_media_scope))
            ok, reason = app.media_budget_ok(account, cost_hint, model=model_id)
            if ok:
                return account
            skipped.append("%s %s" % ((account.uid or "?")[:8], reason))
            excluded.add(account.uid)
        raise wb_media.MediaError(
            "NO_CREDIT",
            "没有账号付得起这次调用（预估 %g 积分）：%s"
            % (cost_hint, "；".join(skipped)))

    def _media_note_failure(self, account, exc, model_id):
        """记一次媒体失败。**只有真花过钱的失败才冷却**，且冷却只作用于这个模型。"""
        if exc.code in ("REJECTED", "INVALID_ARGS", "NO_MEDIA_MODEL"):
            return                      # 没建任务、没扣钱：冷却只会让人以为工具坏了
        if exc.code == "AUTH" and app.restriction_is_account_level(exc.detail or exc.message):
            # 账号级风控（403 / 11140）：整池暂停，且**绝不换号**——换号继续打同一台
            # 设备正是这条红线要防的事。
            account.note_restricted(detail=exc.detail or exc.message)
            app._persist_restriction(account)
            app.note_account_restriction(account.realm, account.uid)
            return
        if exc.code in app.MEDIA_BILLABLE:
            # model=… 让冷却只作用于这个媒体模型：note_error 命中这个分支后直接
            # return，账号级的 cooldown_until 一个字不动，所以画图失败不会连累 chat。
            account.note_error(exc.message, cooldown=60, model=model_id,
                               detail=exc.detail or "")

    def _media_note_success(self, account, model_id, credit, kind, started_at, realm):
        account.note_success(model=model_id)
        app.media_key_spend_add(self._key_id(), credit)
        if kind == "image" and credit is not None:
            # 学到之后，生图的"付得起吗"就用实价，而不是 6.0 这个上界。
            app.learn_image_price(model_id, credit)
        app.record_usage(
            model_id,
            {"credit": credit} if credit is not None else {},
            stream=False,
            elapsed_ms=(time.time() - started_at) * 1000.0,
            account=account.uid, outcome="completed", key=self._key_id(),
            realm=realm, kind=kind)

    def _handle_raccoon_media_post(self, path, payload):
        """`/v1/images/generations` 与 `/v1/images/edits` 的小浣熊出口分支。"""
        cfg = wb_raccoon.load_config(app.ACCOUNTS_DIR)
        if not wb_raccoon.configured_config(cfg):
            return self._error(
                400, "小浣熊出口未启用：请到设置页打开「启用小浣熊出口」。",
                "invalid_request_error")
        model_name = str((payload or {}).get("model") or "").strip()
        if model_name:
            blocked = self._key_model_error(model_name)
            if blocked:
                return self._error(400, blocked, "invalid_request_error")
        is_edit = path in ("/v1/images/edits", "/images/edits")
        started_at = time.time()
        try:
            if is_edit:
                res, acct = wb_raccoon.edit_image(
                    cfg, payload, allowed_accounts=self._key_allowed_accounts())
            else:
                res, acct = wb_raccoon.generate_image(
                    cfg, payload, allowed_accounts=self._key_allowed_accounts())
        except wb_raccoon.RaccoonBadRequest as exc:
            app.record_error(model_name or wb_raccoon.IMAGE_MODEL_ID, 400,
                         str(exc)[:200],
                         elapsed_ms=int((time.time() - started_at) * 1000),
                         realm="raccoon", key=self._key_id(), kind="image")
            return self._error(400, str(exc), "invalid_request_error")
        except wb_raccoon.RaccoonError as exc:
            status = 429 if getattr(exc, "status", None) == 429 else 502
            err_type = "rate_limit_error" if status == 429 else "server_error"
            app.record_error(model_name or wb_raccoon.IMAGE_MODEL_ID, status,
                         str(exc)[:200],
                         elapsed_ms=int((time.time() - started_at) * 1000),
                         realm="raccoon", key=self._key_id(), kind="image")
            return self._error(status, str(exc), err_type)
        usage = res.get("usage") if isinstance(res.get("usage"), dict) else {}
        app.record_usage(
            wb_raccoon.IMAGE_MODEL_ID, usage,
            requested_model=model_name or wb_raccoon.IMAGE_MODEL_ID,
            stream=False,
            elapsed_ms=(time.time() - started_at) * 1000.0,
            account=acct.uid, outcome="completed", key=self._key_id(),
            realm="raccoon", kind="image")
        return self._json(200, res)

    def _handle_media_post(self, path, payload):
        """媒体 POST 的入口：开关 → 参数 → 限流 → 并发槽 → 选号 → 发请求 → 记账。"""
        if not wb_pool_scope.entry_allows(wb_pool_scope.SCOPE_MEDIA):
            return self._error(
                403, "这个入口只服务文本模型；图片 / 视频请走媒体号池的入口",
                "pool_boundary")
        if path in ("/v1/images/generations", "/images/generations",
                    "/v1/images/edits", "/images/edits"):
            explicit_realm = self._request_realm()
            req_realm = explicit_realm or app.CURRENT_REALM
            req_model = str((payload or {}).get("model") or "").strip().lower()
            if req_realm == "raccoon" or (
                    not explicit_realm
                    and wb_raccoon.configured(app.ACCOUNTS_DIR)
                    and req_model == wb_raccoon.IMAGE_MODEL_ID):
                return self._handle_raccoon_media_post(path, payload)
        if path in ("/v1/videos", "/videos"):
            # 生视频是异步任务，流程与生图完全不同（提交 / 轮询 / 下载），单独一条。
            return self._media_video_submit(payload)
        config = self._media_config()
        try:
            prepared = self._media_prepare(path, payload, config)
        except wb_media.MediaError as exc:
            return self._media_error(exc)

        allowed_now, wait = app.media_rate_allow(self._key_id(), config["image_max_per_minute"])
        if not allowed_now:
            return self._rate_limited(app.MediaRateLimited(wait))

        guard = wb_accounts.CreditGuard(app, prepared["realm"])
        cost_hint = app.media_image_cost_hint(prepared["model"]["id"])
        spend_ok, spend_why = app.media_key_spend_allow(
            self._key_id(), cost_hint, int(config.get("daily_credits_per_key") or 0))
        if not spend_ok:
            return self._media_error(wb_media.MediaError("NO_CREDIT", spend_why))
        if not app.acquire_media_slot():
            return self._error(
                503, "media slots busy (%d in flight); retry shortly" % app.MEDIA_SLOTS,
                "server_error")
        excluded = set()
        tried = 0
        try:
            while tried < app.MEDIA_ROTATE_MAX:
                guard.release()
                try:
                    model_id = prepared["model"]["id"]
                    account = wb_classic_media.guarded_media_pick(
                        guard, lambda avoid: self._pick_media_account(
                            prepared["realm"], model_id, cost_hint, avoid),
                        excluded, model_id, prepared["body"], cost_hint)
                except wb_media.MediaError as exc:
                    return self._media_error(exc)
                started_at = time.time()
                try:
                    if prepared["kind"] == "edit":
                        outcome = wb_media_client.edit_image(account, prepared["body"])
                    else:
                        outcome = wb_media_client.generate_image(account, prepared["body"])
                except wb_media.MediaError as exc:
                    self._media_note_failure(account, exc, prepared["model"]["id"])
                    # 账号级风控（403 / code 11140）**绝不换号**：换号继续打同一台
                    # 设备会把同设备的其它账号一起送走，那是仓库明写的红线。
                    restricted = (exc.code == "AUTH" and app.restriction_is_account_level(
                        exc.detail or exc.message))
                    if (not restricted and exc.code in app.MEDIA_RETRYABLE
                            and tried + 1 < app.MEDIA_ROTATE_MAX):
                        excluded.add(account.uid)
                        tried += 1
                        continue
                    return self._media_error(exc)
                self._media_note_success(account, prepared["model"]["id"],
                                         outcome.get("credit"), "image",
                                         started_at, prepared["realm"])
                return self._json(200, self._media_image_body(outcome, prepared, account))
            return self._error(502, "media request failed on every account",
                               "server_error")
        finally:
            if guard:
                guard.release()
            app.release_media_slot()

    def _media_image_body(self, outcome, prepared, account):
        """生图响应按 OpenAI Images 的形状回：`{created, data:[{url|b64_json}]}`。

        `response_format` 是**客户端要什么**，与上游给什么无关：
          - `url`（默认）：上游给 COS 签名 URL 就原样转交（24 小时有效）
          - `b64_json`：上游给 URL 的话，网关自己下载、编码成 base64 再交出去
            （`fetch_bytes`，不落盘）。拿不到就退回 URL 并在 hint 里说明——
            宁可给一个能用的链接，也不要因为转码失败丢掉一张已经付过钱的图。
        """
        item = {}
        if outcome.get("url") is not None:
            item["url"] = outcome["url"]
        if outcome.get("b64") is not None:
            # 上游在「其它」模型分支上按 b64_json 回：直接转给客户端，
            # 不落盘、不把几 MB 的 base64 写进日志。
            item["b64_json"] = outcome["b64"]
        if outcome.get("revised_prompt") is not None:
            item["revised_prompt"] = outcome["revised_prompt"]
        degraded = ""
        if prepared.get("response_format") == "b64_json":
            if item.get("url") is not None:
                try:
                    raw = wb_media_client.fetch_bytes(account, item["url"])
                    item["b64_json"] = base64.b64encode(raw).decode("ascii")
                    item.pop("url", None)
                except wb_media.MediaError as exc:
                    degraded = "（要 b64_json 但转码失败，已退回 url：%s）" % exc.message
        body = {
            "created": outcome.get("created") or int(time.time()),
            "model": prepared["model"]["id"],
            "mode": prepared["mode"],
            "data": [item],
        }
        if outcome.get("credit") is not None:
            body["credit"] = outcome["credit"]
        if item.get("url") is not None:
            body["hint"] = "COS 签名 URL 约 24 小时失效；要长期保留请及时下载。" + degraded
        elif degraded:
            body["hint"] = degraded
        return body

    # ------------------------------------------------------------ 生视频（异步任务）

    def _media_video_submit(self, payload):
        """`POST /v1/videos`：提交一个生视频任务，立刻返回 202 + task id。

        与生图最大的不同是「钱在提交时就花了，产物要等」。所以：队列上限在**提交之前**
        检查（提交之后队列满，任务已经花了钱，丢掉就是丢钱）；上游在建任务之前退回的
        4xx 一律 REJECTED，可以立刻重试。
        """
        config = self._media_config()
        store = app.media_tasks()
        if store.pending_count() >= store.max_pending:
            # 还没花钱：让客户端看到 429，比让它排队几十分钟好。
            return self._media_error(wb_media.MediaError(
                "QUEUE_FULL",
                "生视频队列已满（%d 条在排队）；等一会儿再试，或先减少并发"
                % store.pending_count()))
        try:
            realm = self._media_realm(config)
            requested = payload.get("model")
            if isinstance(requested, str) and requested.strip():
                blocked = self._key_model_error(requested.strip())
                if blocked:
                    return self._media_error(
                        wb_media.MediaError("NO_MEDIA_MODEL", blocked))
            models = self._media_catalog(realm)
            # 参考素材也算"有输入图"：选模型要按 image-to-video 那一组走。
            ref_images = wb_media._reference_list(payload, "reference_images")
            wants_image = bool(app._as_text(payload.get("image"))
                               or app._as_text(payload.get("input_reference"))
                               or ref_images)
            tag = (wb_media.TAG_IMAGE_TO_VIDEO if wants_image
                   else wb_media.TAG_TEXT_TO_VIDEO)
            model = wb_media.pick_model(
                self._media_models_allowed(models), payload.get("model"), tag)
            # **先只校验、不下载**：数量上限与首尾帧互斥只用字段本身就能判断。
            # 放在下载之前有两层理由——拒得早（客户端改一行参数就能重试），
            # 也免得别人拿十个坏地址让我们白下载一轮。
            generation = dict(model.get("videoGeneration") or {})
            try:
                wb_media.read_reference_materials(payload, generation)
            except wb_media.MediaError as exc:
                return self._media_error(exc)
            request = dict(payload)
            if app._as_text(request.get("image")) or app._as_text(request.get("input_reference")):
                # 输入图只接受 data URL 与公网 http(s)：本地路径在 classify 阶段就被拒，
                # 公网 URL 由 client 层校验公网地址并禁掉 3xx 跟随。
                raw_image = app._as_text(request.get("image")) or app._as_text(request.get("input_reference"))
                request["image"] = wb_media_client.resolve_input_image(raw_image)
            if ref_images:
                # 逐张归一：data URL 原样通过，公网地址过公网判据（禁 3xx 跟随），
                # 本地路径直接 400——与首帧同一套规则，不能因为"是参考图"就放宽。
                request["reference_images"] = [
                    wb_media_client.resolve_input_image(app._as_text(item))
                    if app._as_text(item) else item
                    for item in ref_images]
            for kind in ("reference_videos", "reference_audios"):
                items = wb_media._reference_list(payload, kind)
                if not items:
                    continue
                # 参考视频/音频：公网 URL 收，data URL **收但会被上传换地址**。
                #
                # 早先只收公网 URL，理由是"data URL 对这两类没有意义"。后来一度
                # 放宽成"原样透传 data URL"并附了一段声称实测成功的注释——那段是
                # 错的：账本里所有带参考视频的任务都是 failed / credit=None，唯一那条
                # 128.57 是 11-01 22:34 一条与参考素材无关的 kling 任务。
                #
                # 真实情况（2026-11-02 查上游原始响应得到）：上游对 `video_url`
                # **是真去下载的**，data URL 抓不到 →
                #   2013: content[4].video_url: media url unreachable
                # 正解是官方客户端那套：预签名 → PUT 到 COS → 填 download_url。
                # 所以这里放行 data URL，但真正的替换在 `resolve_reference_uploads()`
                # 里做（建 body 之后、排队之前，排队路径也能用到可抓的地址）。
                #
                # 本地路径仍然一律拒绝：那是任意文件读取的口子。
                label = "参考视频" if kind == "reference_videos" else "参考音频"
                for item in items:
                    text = app._as_text(item) or ""
                    if wb_media.is_data_url(text):
                        wb_media.assert_data_url_size(
                            text, wb_media.MAX_INPUT_IMAGE_BYTES, label)
                        continue
                    # 报错要指名是哪类素材：说成"输入图"会把调用方引到首帧上排查。
                    wb_media_client.assert_public_url(text, label)
                request[kind] = items
            learned = app.learned_video_seconds(realm, model["id"])
            if learned is not None:
                # 上游上一次拒绝时自报的区间比目录更晚、更真。
                generation["minSeconds"], generation["maxSeconds"] = learned
            params = wb_media.resolve_video_params(request, generation)
            cap = int(config.get("video_max_seconds") or 0)
            if cap and params["seconds"] > cap:
                raise wb_media.MediaError(
                    "INVALID_ARGS",
                    "本网关的媒体设置把视频时长限制在 %d 秒以内（给定 %d 秒）"
                    % (cap, params["seconds"]))
            body = wb_media.build_video_body(model["id"], request, params)
            # 参考视频/音频的 data URL 上游抓不到（2013 media url unreachable）：
            # 在这里换成"先上传拿 download_url"。放在建 body 之后、排队之前，
            # 是为了让**排队路径**存进任务表的也是已经可抓的地址——否则排到半夜
            # 才提交时上游照样 2013，而且那时候调用方早已拿到 202、以为成了。
            body = app.resolve_reference_uploads(
                body, realm, model["id"],
                allowed=self._key_allowed_accounts(),
                require_media_scope=(callable(getattr(self, "_key_pool_scope", None))
                                     and self._key_pool_scope() == "media"))
            cost_hint = app.media_cost_hint(
                model["id"], params["seconds"], params.get("resolution"),
                with_reference=bool(body.get("reference_images")
                                    or body.get("reference_videos")
                                    or body.get("reference_audios")),
                audio=params.get("enable_audio") is not False)
        except wb_media.MediaError as exc:
            return self._media_error(exc)

        spend_ok, spend_why = app.media_key_spend_allow(
            self._key_id(), cost_hint, int(config.get("daily_credits_per_key") or 0))
        if not spend_ok:
            return self._media_error(wb_media.MediaError("NO_CREDIT", spend_why))
        # **并发生视频的闸**：已经在跑的任务达到上限时，本次不提交上游、也不花钱，
        # 先在我们这边排队（status=queued，对外仍是 queued）。等有条跑完，
        # 任务表的调度泵会自动提交它。
        if store.active_count() >= store.concurrency:
            queued = store.create_pending(model["id"], params, body,
                                          realm=realm, key=self._key_id())
            app.log("media: 并发已满（%d/%d），生视频任务 %s 进入排队"
                % (store.active_count(), store.concurrency, queued["id"]), tag="media")
            public = self._media_task_public(queued)
            public["queue_position"] = store.queue_position(queued["id"])
            public["hint"] = ("已进入队列，未提交上游、未扣积分；轮询 GET /v1/videos/%s 查看进度"
                              % queued["id"])
            return self._json(202, public)

        guard = wb_accounts.CreditGuard(app, realm)

        def pick_video(avoid):
            return wb_classic_media.guarded_media_pick(
                guard, lambda skip: self._pick_media_account(realm, model["id"], cost_hint, skip),
                avoid, model["id"], body, cost_hint)

        if not app.acquire_media_slot():
            return self._error(503, "media slots busy (%d in flight); retry shortly"
                               % app.MEDIA_SLOTS, "server_error")
        try:
            try:
                # 并行任务优先摊到**没在跑任务**的账号上；都在跑才退一步复用。
                busy = set(store.busy_accounts() or ())
                account = None
                if busy:
                    try:
                        account = pick_video(busy)
                    except wb_media.MediaError:
                        account = None
                if account is None:
                    account = pick_video(set())
            except wb_media.MediaError as exc:
                return self._media_error(exc)
            started_at = time.time()
            try:
                submission = wb_media_client.submit_video(account, body)
            except wb_media.MediaError as exc:
                self._media_note_failure(account, exc, model["id"])
                if exc.code == "REJECTED":
                    # 学一次区间：同一个越界值下次在本地就被拦下。
                    learned = app.learn_video_seconds(realm, model["id"], exc.detail or exc.message)
                    if learned is not None:
                        app.log("media: 学到 %s 的时长区间 %s 秒（来自上游拒绝文案）"
                            % (model["id"], learned), tag="media")
                return self._media_error(exc)
            account.note_success(model=model["id"])
            task = store.create(model["id"], params, account.uid, body,
                                submission["taskId"], realm=realm,
                                key=self._key_id(),
                                **({"release_credit": guard.release} if guard.held else {}))
            guard = None  # The store owns the hold until cancellation or terminal usage.
            app.log("media: 已提交生视频任务 %s（%s，%d 秒，预估 %.0f 积分，%.1f 秒）"
                % (task["id"], model["id"], params["seconds"], cost_hint,
                   time.time() - started_at), tag="media")
            public = self._media_task_public(task)
            # `?wait=1` 在 query 上（这是 OpenAI 客户端最自然的写法），body 里也认。
            # 曾经只读 body，于是 `?wait=1` 静默失效、客户端拿到 202 却没在等。
            query_wait = (parse_qs(urlparse(self.path).query).get("wait") or [""])[0]
            wait = str(query_wait or app._as_text(payload.get("wait")) or "").lower()
            if wait in ("1", "true", "yes"):
                # 阻塞式：给不会轮询的客户端。最长等到轮询上限，仍没完成就返回当前状态
                # （status 仍是 in_progress，客户端可以继续轮询）。
                done = store.wait(task["id"],
                                  timeout=wb_media_client.VIDEO_POLL_TIMEOUT_SECONDS)
                public = self._media_task_public(done or task)
            return self._json(202, public)
        finally:
            if guard:
                guard.release()
            app.release_media_slot()

    def _media_task_visible(self, task):
        """这个任务对当前调用者可见吗？

        **多 Key 部署下的越权口子**：任务行里带着 prompt 头、模型、花费和下载地址，
        如果不按所有者过滤，Key A 能列出 Key B 的全部任务。面板会话例外——运维本来
        就该看全部。
        """
        if task is None:
            return False
        if self._panel_ok():
            return True
        return (task.get("key") or "") == (self._key_id() or "")

    def _media_task_public(self, task):
        """任务行 → 对外形状（含签名的下载地址）。签名只在服务端算。"""
        if not task:
            return {}
        url = None
        if task.get("videos"):
            token = app.media_tasks().sign(task["id"], 0)
            url = "/v1/videos/%s/content?i=0&t=%s" % (task["id"], token)
        return wb_media.public_task(task, content_url=url)

    def _get_media_video(self, path, query):
        """`GET /v1/videos/{id}`：查任务状态；`…/content` 走下载分支。

        鉴权顺序在这里很关键：**content 分支必须在要求 API Key 之前分出去**。
        它有自己的鉴权（签名令牌），而浏览器与播放器根本带不上 Authorization 头。
        曾经把 `_authorized()` 放在最前面，结果签名 URL 一打开就是 401——下载地址
        明明是对的，客户端却拿不到产物。
        """
        rest = path[len("/v1/videos/"):].strip("/")
        if rest.endswith("/content"):
            return self._get_media_content(rest[:-len("/content")].strip("/"), query)
        if not self._authorized():
            return
        task_id = rest.split("/")[0]
        task = app.media_tasks().get(task_id)
        if not self._media_task_visible(task):
            # 用 404 而不是 403：不向别的 Key 确认"这个 id 存在"。
            return self._error(404, "no such task: %s" % task_id, "invalid_request_error")
        return self._json(200, self._media_task_public(task))

    def _get_media_content(self, task_id, query):
        """`GET /v1/videos/{id}/content?i=0&t=…`：下载 mp4。

        鉴权有两条路：签名令牌（浏览器 / 播放器没有 Authorization 头）或 API Key
        （命令行客户端带得起头）。签名覆盖 task + index + 过期时刻，换索引也要换令牌。
        """
        store = app.media_tasks()
        try:
            index = int((query.get("i") or ["0"])[0])
        except (TypeError, ValueError):
            index = 0
        token = (query.get("t") or [""])[0]
        if not store.verify(task_id, index, token):
            if not self._authorized():
                # 明确的 401，而不是"什么都不发"——空响应会让客户端挂到超时。
                return self._error(401, "missing or invalid download token",
                                   "authentication_error")
            # 令牌只是"打包好的授权"，持有 Key 时仍要确认这条任务属于该 Key。
            if not self._media_task_visible(store.get(task_id)):
                return self._error(404, "no content for this task",
                                   "invalid_request_error")
        path = store.content_path(task_id, index)
        if path is None:
            return self._error(404, "no content for this task (yet)",
                               "invalid_request_error")
        try:
            with open(path, "rb") as handle:
                payload = handle.read()
        except OSError as exc:
            return self._error(500, "cannot read artifact: %s" % exc, "server_error")
        safe = re.sub(r"[^0-9A-Za-z_-]+", "-", str(task_id))[:48] or "video"
        return self._send_bytes(payload, "video/mp4",
                                filename="%s-%d.mp4" % (safe, index))

    def _media_cancel(self, task_id):
        """取消一个**还在排队**的生视频任务。

        上游没有 cancel 接口（未证实有），所以这只能停掉本地的轮询。已经交给上游的
        任务照样会跑完、照样计费——所以只允许取消 `queued`：`running` 必须等它出
        结果，否则连"钱有没有花、产物在哪"都查不到。
        """
        store = app.media_tasks()
        task = store.get(task_id)
        if not self._media_task_visible(task):
            return self._error(404, "no such task: %s" % task_id, "invalid_request_error")
        if not store.cancel(task_id):
            return self._error(
                409,
                "只能取消还在排队的任务（当前 %s）。上游没有取消接口，"
                "已提交的任务会照常跑完并计费。" % task.get("status"),
                "invalid_request_error")
        return self._json(200, self._media_task_public(store.get(task_id)))

    def _get_media_tasks(self, query):
        """`GET /v1/media/tasks`：最近的任务（面板用）。"""
        if not self._authorized():
            return
        if not wb_pool_scope.entry_allows(wb_pool_scope.SCOPE_MEDIA):
            return self._error(
                403, "这个入口只服务文本模型；图片 / 视频请走媒体号池的入口",
                "pool_boundary")
        try:
            limit = int((query.get("limit") or ["50"])[0])
        except (TypeError, ValueError):
            limit = 50
        store = app.media_tasks()
        rows = [task for task in store.list(limit) if self._media_task_visible(task)]
        return self._json(200, {
            "tasks": [self._media_task_public(task) for task in rows],
            "stats": store.stats(),
        })

    def _send_bytes(self, payload, content_type, filename=None):
        """发一段二进制（产物下载）。与 `_download()` 同一套头，只是不是 JSON。"""
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        if filename:
            safe = re.sub(r"[^A-Za-z0-9._-]", "_", str(filename))[:120] or "file"
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % safe)
        self.send_header("Cache-Control", "no-store")
        if app.cors_origin_allowed(self.path):
            self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(payload)

    def _get_media_models(self, query):
        """`GET /v1/media/models`：该区有哪些媒体模型、各自约束是什么。

        与 `/v1/models` 分开是刻意的：那个清单是给聊天客户端用的，把生图模型塞进去
        客户端会拿它去对话。这里返回**未经投影**的媒体条目，`videoGeneration` 原样
        带走，调用方据此知道自己能要几秒、哪些分辨率。未传 `realm` 时自动选择
        当前有可用媒体账号的出口。
        """
        if not self._authorized():
            return
        if not wb_pool_scope.entry_allows(wb_pool_scope.SCOPE_MEDIA):
            return self._error(
                403, "这个入口只服务文本模型；图片 / 视频请走媒体号池的入口",
                "pool_boundary")
        requested = (query.get("realm") or [None])[0]
        realm = app._media_realm_for_key(self, requested)
        if realm not in wb_settings.MEDIA_REALMS:
            return self._error(400, "realm must be one of %s"
                               % ", ".join(wb_settings.MEDIA_REALMS),
                               "invalid_request_error")
        tag = (query.get("tag") or [None])[0]
        try:
            models = self._media_catalog(realm)
            models = self._media_models_allowed(models)
        except wb_media.MediaError as exc:
            return self._media_error(exc)
        if tag:
            models = [model for model in models if tag in model.get("tags", ())]
        # 带上**实测单价**：调用方要预估花费时不该再自己硬编码一张价格表
        # （那张表一旦与实扣不符，报出来的数就是错的，而且没人会发现）。
        # 没观测过的模型如实返回 null，不要编一个数。
        for model in models:
            tags = model.get("tags") or []
            if not any(tag in tags for tag in (wb_media.TAG_TEXT_TO_VIDEO,
                                               wb_media.TAG_IMAGE_TO_VIDEO)):
                # 生图按张计费，挂"每秒"价格只会误导；单独给张价。
                image_price = app.media_image_price(model.get("id"))
                model["creditPerImage"] = (image_price if image_price
                                           else wb_media.COST_IMAGE_ESTIMATE)
                model["creditPerImageMeasured"] = image_price is not None
                continue
            generation = model.get("videoGeneration") or {}
            model["creditPerSecond"] = app.media_price_per_second(
                model.get("id"), generation.get("defaultResolution"), exact_only=True)
            # **同一个模型换分辨率就是另一个价**：minimax 4 秒 768P 实扣 57.14，
            # 2K 实扣 91.43（1.6 倍）。只报一个 creditPerSecond（默认分辨率的价）
            # 会让调用方按 768P 的价算 2K 的花费，差 60%。所以把每一档都列出来，
            # 没观测过的那档不出现（不要拿别档的价冒充）。
            per_resolution_ref = {}
            for name in (generation.get("resolutions") or ()):
                price = app.media_price_per_second(model.get("id"), name,
                                               exact_only=True, with_reference=True)
                if price:
                    per_resolution_ref[name] = price
            if per_resolution_ref:
                # 带参考素材是另一档价（实测正好 2 倍）。不列出来，调用方按
                # creditsPerSecond 估"多图+参考视频"的花费会少算一半。
                model["creditsPerSecondWithReference"] = per_resolution_ref
            per_resolution = {}
            for name in (generation.get("resolutions")
                         or [generation.get("defaultResolution")]):
                if not name:
                    continue
                price = app.media_price_per_second(model.get("id"), name, exact_only=True)
                if price is not None:
                    per_resolution[name] = price
            if per_resolution:
                model["creditsPerSecond"] = per_resolution
            # 关掉声音是另一个价（2026-11-04 实测 kling-video-v3 720P 3 秒：
            # 有声 32.37 = 10.79/秒，静音 21.58 = 7.1933/秒，正好 2/3）。不单列
            # 出来，调用方会以为 `enable_audio:false` 也照收原价。
            per_resolution_muted = {}
            for name in (generation.get("resolutions")
                         or [generation.get("defaultResolution")]):
                if not name:
                    continue
                price = app.media_price_per_second(model.get("id"), name,
                                               exact_only=True, audio=False)
                if price is not None:
                    per_resolution_muted[name] = price
            if per_resolution_muted:
                model["creditsPerSecondMuted"] = per_resolution_muted
            if model["creditPerSecond"] is None:
                # 如实说明现在的估算依据是上界，而不是装作知道价格。
                model["creditPerSecondCeiling"] = wb_media.COST_VIDEO_PER_SECOND_CEILING
        return self._json(200, {
            "realm": realm,
            "enabled": True,
            "models": models,
        })
