"""McpRoutes mixin for the public gateway. See wb_proxy for runtime composition."""

import time
import wb_mcp
import wb_media
import wb_settings


def initialize(runtime):
    global app
    app = runtime





class McpRoutes:
    def _handle_mcp(self, allowed_tools=None):
        """`POST /mcp`：JSON-RPC 2.0 单发请求。协议细节全在 wb_mcp 里。"""
        try:
            payload = self._read_payload(
                max_bytes=wb_mcp.MAX_BODY_BYTES, allow_list=False)
        except app.BodyTooLarge as exc:
            self._reject_body_after_reply = True
            self._json(200, wb_mcp.parse_error(
                "body too large (%d bytes > %d)" % (exc.length, wb_mcp.MAX_BODY_BYTES)))
            self._drain_rejected_body(exc.length)
            self.close_connection = True
            return
        except app.BadJSON:
            # 解析失败也必须是 JSON-RPC 的 -32700，而不是网关惯用的 400 信封：
            # MCP 客户端按协议解析错误，给它 OpenAI 形状等于没回。
            self._json(200, wb_mcp.parse_error())
            return
        def list_tools():
            tools = self._mcp_tools()
            if allowed_tools is not None:
                tools = [t for t in tools if t.get("name") in allowed_tools]
            return tools
        def call_tool(name, arguments):
            if allowed_tools is not None and name not in allowed_tools:
                raise wb_mcp.ToolError("managed_panel 模式仅允许转发只读工具：%s" % name)
            return self._mcp_call_tool(name, arguments)
        status, body = wb_mcp.dispatch(
            payload, list_tools, call_tool,
            instructions=app.MCP_INSTRUCTIONS,
            version=self.server_version.split("/", 1)[-1])
        if body is None:
            self._empty_response(status)
            return
        self._json(status, body)

    def _mcp_tools(self):
        """当前可用的工具清单。去水印关着就**不出现**，而不是出现后报错。"""
        tools = [
            {
                "name": "list_generation_models",
                "description": "列出当前出口可用的生图 / 生视频模型，含各自约束与实测单价。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "kind": {
                            "type": "string",
                            "enum": ["image", "video"],
                            "description": "image=生图/改图模型，video=生视频模型（默认 image）",
                        },
                        "realm": {
                            "type": "string",
                            "enum": ["cn", "intl"],
                            "description": "出口；不给则用面板配置的默认出口",
                        },
                    },
                },
            },
            {
                "name": "generate_image",
                "description": "文生图，同步返回 COS 签名 URL（约 24 小时失效）。一次约 5.7 积分。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "prompt": {"type": "string", "description": "画面描述（必填）"},
                        "model": {"type": "string", "description": "模型 id；不给则用该区默认模型"},
                        "size": {"type": "string", "description": "如 1024x1024"},
                        "quality": {"type": "string", "description": "质量档位，透传上游"},
                        "n": {"type": "integer", "description": "生成几张（默认 1）"},
                        "response_format": {
                            "type": "string", "enum": ["url", "b64_json"],
                            "description": "url（默认）或 b64_json；后者网关自己下载再编码",
                        },
                    },
                    "required": ["prompt"],
                },
            },
            {
                "name": "edit_image",
                "description": "改图 / 图生图，同步返回 COS 签名 URL。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "prompt": {"type": "string", "description": "改动要求（必填）"},
                        "image": {
                            "description": "输入图：data URL、公网 http(s) URL，或字符串数组",
                            "oneOf": [
                                {"type": "string"},
                                {"type": "array", "items": {"type": "string"}},
                            ],
                        },
                        "model": {"type": "string"},
                        "size": {"type": "string"},
                        "quality": {"type": "string"},
                        "n": {"type": "integer"},
                        "response_format": {"type": "string", "enum": ["url", "b64_json"]},
                    },
                    "required": ["prompt", "image"],
                },
            },
            {
                "name": "generate_video",
                "description": "生视频。默认立即返回任务（202 + id），wait=true 则阻塞到出片。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "prompt": {"type": "string", "description": "画面描述（必填）"},
                        "image": {"type": "string", "description": "首帧：data URL 或公网 http(s) URL"},
                        "model": {"type": "string"},
                        "seconds": {"type": "integer", "description": "时长（秒），受模型与面板上限约束"},
                        "resolution": {"type": "string", "description": "如 720p"},
                        "aspect_ratio": {"type": "string", "enum": ["16:9", "9:16", "1:1"]},
                        "negative_prompt": {"type": "string"},
                        "enable_audio": {"type": "boolean"},
                        "watermark": {"type": "boolean"},
                        "reference_images": {
                            "type": "array", "items": {"type": "string"},
                            "description": "参考图数组（data URL 或公网 URL）",
                        },
                        "wait": {
                            "type": "boolean",
                            "description": "true = 阻塞到任务结束（默认 false，立刻返回任务）",
                        },
                        "timeout_seconds": {
                            "type": "number",
                            "description": "wait=true 时的等待上限，默认 300，最大 900",
                        },
                    },
                    "required": ["prompt"],
                },
            },
            {
                "name": "get_video_task",
                "description": "查生视频任务的状态与产物地址。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string", "description": "任务 id（必填）"},
                    },
                    "required": ["task_id"],
                },
            },
            {
                "name": "get_credit_balance",
                "description": ("只读查询账户积分余额汇总（仅读本地缓存快照，不发上游请求、"
                                "不扣积分；balance 为 null 表示暂无有效快照而非 0）。"),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "realm": {
                            "type": "string",
                            "enum": ["cn", "intl", "codearts", "raccoon", "all"],
                            "description": "出口：cn/intl/codearts/raccoon/all；不给则按 Key 绑定或默认出口",
                        },
                    },
                },
            },
            {
                "name": "get_model_remaining",
                "description": ("只读查询模型 24h 滚动剩余额度估算与账号可用分布"
                                "（仅读本地缓存，不发上游请求、不扣积分）。"),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "model": {
                            "type": "string",
                            "description": "模型名筛选（小写子串模糊匹配，如 deepseek-v4.1-flash）；不给返回全部模型",
                        },
                        "realm": {
                            "type": "string",
                            "enum": ["cn", "intl", "codearts", "raccoon", "all"],
                            "description": "出口：cn/intl/codearts/raccoon/all；不给则按 Key 绑定或默认出口",
                        },
                    },
                },
            },
        ]
        try:
            watermark_on = bool(wb_settings.watermark_config(app.ACCOUNTS_DIR)["enabled"])
        except Exception:
            watermark_on = False
        if watermark_on:
            tools.append({
                "name": "strip_watermark",
                "description": ("裁掉图片底部的纯白留白（生图水印区）。本地后处理，"
                                "不消耗上游积分。"),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "image": {"type": "string",
                                  "description": "data URL、上游产物域 URL，或裸 base64"},
                        "min_blank_px": {"type": "integer",
                                         "description": "留白至少多少像素才算可裁（默认 90）"},
                        "keep_blank": {"type": "integer",
                                       "description": "裁切后额外保留多少行留白（默认 0）"},
                        "format": {"type": "string", "enum": ["png", "jpeg"],
                                   "description": "输出格式；不给则跟随输入"},
                        "quality": {"type": "integer", "description": "JPEG 质量 1-100（默认 92）"},
                    },
                    "required": ["image"],
                },
            })
        return tools

    def _mcp_call_tool(self, name, arguments):
        """执行一个工具。业务失败抛 ToolError（→ isError:true），不是 RPC 错误。"""
        handlers = {
            "list_generation_models": self._mcp_list_models,
            "generate_image": self._mcp_generate_image,
            "edit_image": self._mcp_edit_image,
            "generate_video": self._mcp_generate_video,
            "get_video_task": self._mcp_get_video_task,
            "strip_watermark": self._mcp_strip_watermark,
            "get_credit_balance": self._mcp_get_credit_balance,
            "get_model_remaining": self._mcp_get_model_remaining,
        }
        handler = handlers.get(name)
        if handler is None:
            raise wb_mcp.ToolError("没有这个工具：%s" % name)
        status, body = handler(arguments)
        if status >= 400:
            raise wb_mcp.ToolError(app._mcp_error_text(status, body))
        return body

    def _mcp_list_models(self, arguments):
        kind = arguments.get("kind") or "image"
        if kind not in ("image", "video"):
            raise wb_mcp.ToolError("kind 只能是 image 或 video")
        tag = (wb_media.TAG_TEXT_TO_VIDEO if kind == "video"
               else wb_media.TAG_TEXT_TO_IMAGE)
        query = {"tag": [tag]}
        realm = arguments.get("realm")
        if isinstance(realm, str) and realm.strip():
            query["realm"] = [realm.strip()]
        return self._capture_call(self._get_media_models, query)

    def _mcp_resolve_preflight_realm(self, arguments):
        """Resolve realm for read-only MCP preflight tools while enforcing Key binding."""
        valid = ("cn", "intl", "codearts", "raccoon", "all")
        raw_realm = arguments.get("realm")
        bound = ""
        try:
            bound = str(self._key_realm() or "").strip().lower()
        except Exception:
            bound = ""
        if raw_realm is not None:
            if not isinstance(raw_realm, str):
                raise wb_mcp.ToolError("realm 必须是字符串（cn/intl/codearts/raccoon/all）")
            req_realm = raw_realm.strip().lower()
            if req_realm not in valid:
                raise wb_mcp.ToolError("realm 只能是 cn、intl、codearts、raccoon 或 all")
            if bound and req_realm != bound:
                raise wb_mcp.ToolError(
                    "当前 API Key 已绑定到 %s 出口，不能查询 %s 出口" % (bound, req_realm)
                )
            return req_realm
        return self._request_realm() or app.CURRENT_REALM

    def _mcp_get_credit_balance(self, arguments):
        """Read-only cached account credit balance summary (zero upstream calls)."""
        realm = self._mcp_resolve_preflight_realm(arguments)
        summary = app.credit_balance_summary(
            realm, allowed_accounts=self._key_allowed_accounts())
        return 200, summary

    def _mcp_get_model_remaining(self, arguments):
        """Read-only 24h rolling model remaining estimates from local cache."""
        realm = self._mcp_resolve_preflight_realm(arguments)
        raw_model = arguments.get("model")
        if raw_model is not None and not isinstance(raw_model, str):
            raise wb_mcp.ToolError("model 必须是字符串")
        needle = str(raw_model or "").strip().lower()
        allowed = self._key_allowed_accounts()
        snap = app.remaining_usage() or {}
        row_keys = (
            "uid", "nickname", "realm", "model", "used", "budget",
            "budget_min", "budget_max", "samples", "remaining", "used_pct",
            "window_start", "window_iso", "reset_at", "reset_iso",
            "cooling", "estimated",
        )
        filtered_rows = []
        totals = {}
        for row in snap.get("rows") or []:
            if not isinstance(row, dict):
                continue
            row_uid = row.get("uid")
            if allowed is not None and row_uid not in allowed:
                continue
            row_realm = str(row.get("realm") or "")
            if realm != "all" and row_realm != realm:
                continue
            row_model = str(row.get("model") or "")
            if self.key_entry and not wb_settings.key_allows_model(self.key_entry, row_model):
                continue
            if needle and needle not in row_model.lower():
                continue
            copied = {k: row.get(k) for k in row_keys if k in row}
            filtered_rows.append(copied)

            agg = totals.get((row_realm, row_model))
            if agg is None:
                agg = totals[(row_realm, row_model)] = {
                    "realm": row_realm,
                    "model": row_model,
                    "total_remaining": None,
                    "budget": row.get("budget"),
                    "pairs": 0,
                    "available": 0,
                    "cooling": 0,
                    "unknown": 0,
                    "estimated": 0,
                }
            agg["pairs"] += 1
            if row.get("cooling"):
                agg["cooling"] += 1
            if row.get("estimated"):
                agg["estimated"] += 1
            rem = row.get("remaining")
            if rem is None:
                agg["unknown"] += 1
            else:
                agg["total_remaining"] = (agg["total_remaining"] or 0) + rem
                if not row.get("cooling"):
                    agg["available"] += 1

        models = sorted(
            totals.values(),
            key=lambda m: (
                m["total_remaining"] is None,
                -(m["total_remaining"] or 0),
                m["realm"],
                m["model"],
            ),
        )
        payload = {
            "realm": realm,
            "model_filter": needle or None,
            "window_seconds": snap.get("window_seconds", app.LIMIT_WINDOW_SECONDS),
            "generated_at": snap.get("generated_at"),
            "generated_iso": snap.get("generated_iso"),
            "estimated": any(bool(r.get("estimated")) for r in filtered_rows),
            "models": models,
            "rows": filtered_rows,
        }
        return 200, app._redact_account_names(payload)

    def _mcp_image_payload(self, arguments, edit):
        prompt = arguments.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise wb_mcp.ToolError("prompt 必填，且必须是非空字符串")
        payload = {"prompt": prompt}
        for key in ("model", "size", "quality", "response_format"):
            value = arguments.get(key)
            if value is not None:
                payload[key] = value
        if arguments.get("n") is not None:
            payload["n"] = arguments["n"]
        if edit:
            image = arguments.get("image")
            if image is None or image == "" or image == []:
                raise wb_mcp.ToolError("image 必填（改图要带输入图）")
            payload["image"] = image
        return payload

    def _mcp_billable_media_call(self, fn, *args):
        """Run one MCP media tool under the same key limits as REST.

        `/mcp` is dispatched before the generic POST path, so it would otherwise
        bypass both the key's cumulative credit quota and its concurrency slot.
        Only billable tools go through here; listing models, polling a task and
        local watermark stripping do not occupy a key slot.
        """
        hit, used, limit = app.key_credit_exhausted(self.key_entry, self._key_id())
        if hit:
            name = (self.key_entry or {}).get("name") or self._key_id() or "current key"
            raise wb_mcp.ToolError(
                "Credit quota exhausted for API key '%s' (%.2f of %g credits used); "
                "raise the limit for this key in the panel to continue"
                % (name, used, limit))
        ok, current, maximum = app._acquire_key_slot(self.key_entry)
        if not ok:
            name = (self.key_entry or {}).get("name") or self._key_id() or "current key"
            raise wb_mcp.ToolError(
                "Rate limit reached: API key '%s' reached its concurrency limit "
                "(%d in flight); retry shortly" % (name, maximum))
        try:
            return self._capture_call(fn, *args)
        finally:
            app._release_key_slot(self.key_entry)

    def _mcp_generate_image(self, arguments):
        payload = self._mcp_image_payload(arguments, edit=False)
        return self._mcp_billable_media_call(
            self._handle_media_post, "/v1/images/generations", payload)

    def _mcp_edit_image(self, arguments):
        payload = self._mcp_image_payload(arguments, edit=True)
        return self._mcp_billable_media_call(
            self._handle_media_post, "/v1/images/edits", payload)

    def _mcp_generate_video(self, arguments):
        prompt = arguments.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise wb_mcp.ToolError("prompt 必填，且必须是非空字符串")
        payload = {"prompt": prompt}
        for key in ("image", "model", "seconds", "resolution", "aspect_ratio",
                    "negative_prompt", "enable_audio", "watermark",
                    "reference_images"):
            value = arguments.get(key)
            if value is not None:
                payload[key] = value
        status, body = self._mcp_billable_media_call(
            self._handle_media_post, "/v1/videos", payload)
        if status >= 400 or arguments.get("wait") is not True:
            return status, body
        task_id = app._mcp_task_id(body)
        if not task_id:
            return status, body
        try:
            timeout = float(arguments.get("timeout_seconds"))
        except (TypeError, ValueError):
            timeout = 300.0
        timeout = max(5.0, min(timeout, 900.0))
        deadline = time.time() + timeout
        while time.time() < deadline:
            task = app.media_tasks().get(task_id)
            if not self._media_task_visible(task):
                return status, body
            public = self._media_task_public(task)
            if str(public.get("status") or "") in app._MCP_TASK_FINAL_STATES:
                return 200, public
            time.sleep(2.0)
        task = app.media_tasks().get(task_id)
        public = self._media_task_public(task) if task else dict(body)
        public["hint"] = ("等待 %d 秒仍未出片，任务仍在后台跑；"
                          "用 get_video_task 继续查 %s" % (int(timeout), task_id))
        return 200, public

    def _mcp_get_video_task(self, arguments):
        task_id = arguments.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            task_id = app._mcp_task_id(arguments)
        if not task_id:
            raise wb_mcp.ToolError("task_id 必填")
        return self._capture_call(
            self._get_media_video, "/v1/videos/%s" % task_id.strip(), {})

    def _mcp_strip_watermark(self, arguments):
        return self._capture_call(self._handle_watermark_post, dict(arguments))
