# WorkBuddy2API-Hub 路由、认证与状态映射清单（v2.6.1 M0 基线）

- **基准标签 / 提交**：`v2.6.1` (`e0518b73cfe6fead67fbe49b9aa231bf19f44ea5`)
- **相较 `Go-Python-Plan.md` 基准 (`v2.6.0` / `0284db0`) 的上游差异（13 commits）**：
  1. **PR #106** (`9608508`): 媒体任务 `reserve_credits` 改为硬下限（预估扣除后不得低于保留积分线）。
  2. **PR #101** (`b9c773b` + `88f6863`): 账号表头排序跨自动刷新持久化（含分页守护）。
  3. **PR #104** (`e798769`): 互备模型命中展示对外名 `unified_name` 徽章。
  4. **PR #103** (`d640155` + `ec02aa3`): 新增 `upstream.body_timeout_seconds` 正文超时与无正文两段重试，看板展示 `auto_retry` 徽章，测试适配 SQLite 主账本 `wb_usage_io`。
  5. **Issue #99** (`574c901`): 新增 `wb_socks5.py` 纯 Python 标准库 RFC 1928/1929 SOCKS5 代理隧道（支持 `socks5://` / `socks5h://` 账密认证与远端 DNS）。
  6. **Issue #92 / #89** (`e41aa03`): `Account._refresh_locked()` 保留 HTTP 401 `WWW-Authenticate` 与响应体，准确识别 JSON `invalid_grant` 并避免裸 HTML 401 误杀；批量 `/accounts/refresh` 补齐乱序与节流；巡检仅在相邻真实上游动作间延时。
  7. **Release v2.6.1** (`e0518b7`): 同步 `server_version = "wb-proxy/2.6.1"`、OpenWrt Makefile、README、CHANGELOG，全量套件 **383** 个（289 Python + 94 JS）。

---

> M3 实现仅让 /v1/chat/completions、/v1/responses、/v1/messages 的普通 JSON POST 进入原生候选。短别名、查询参数、带压缩的请求、分块上传和超出控制帧限制的请求走兼容路径。矩阵中其他扩展能力是目标范围，实测边界见 [验证报告](Report-M0-M3.md)。

## 一、HTTP 路由与内核归属矩阵（M1–M3）

| 路由 / 前缀 | 方法 | 鉴权门控 | M1 引擎行为 | M2 引擎行为 | M3 引擎行为 | 备注 |
|---|---|---|---|---|---|---|
| `/v1/chat/completions`, `/chat/completions` | POST | `_authorized` + Key 限额/日限/模型白名单 + `_acquire_key_slot` + `_chat_slots` | Go 透传至 Python | **`chat` 开启时 Go 原生**（CodeArts/Raccoon/Web/文本禁池等回退 Python） | **同左 + 完整多工具交错分片** | `/v1/completions`, `/completions` 同源处理 |
| `/v1/responses`, `/responses` | POST | 同 Chat 门控 | Go 透传至 Python | Go 透传至 Python | **`responses` 开启时 Go 原生**（`compaction`/`previous_response_id`/`custom_names`/内部 `web_search`/CodeArts/Raccoon 走 Python） | 保持 SSE 事件序号与 `incomplete_details` |
| `/v1/responses/compact`, `/responses/compact` | POST | 同 Chat 门控 | Go 透传 | Python 兼容 | Python 兼容（`delegate`） | 远程压缩摘要逻辑保留在 Python |
| `/v1/messages`, `/messages` | POST | `_key_ok` + `WB_ENABLE_ANTHROPIC_MESSAGES`（默认关）+ 限额/槽位 | Go 透传 | Go 透传 | **`messages` 开启时 Go 原生**（`web_meta` 多轮/CodeArts/Raccoon 走 Python） | 保留 Anthropic JSON 错误封装与默认关闭门控 |
| `/v1/messages/count_tokens`, `/messages/count_tokens` | POST | 同 `/v1/messages` | Go 透传 | Go 透传 | Python 兼容（`delegate`） | 本地估算 token，不触上游 |
| `/v1beta/models/*` | POST | `_authorized` | Go 透传 | Python 兼容 | Python 兼容（内部走 `_call_self_chat` 回环，仅经内部地址防重入） | Gemini 协议桥接 |
| `/v1/images/*`, `/v1/videos/*`, `/v1/audio/*`, `/v1/embeddings`, `/v1/watermark/*`, `/v1/tools/*` | GET/POST | `_authorized` / 媒体号池边界 / 功能开关 | Go 透传 | Python 兼容 | Python 兼容（`delegate`） | 保留各自 payload 上限与媒体计费 |
| `/v1/models`, `/v1/balance-summary`, `/v1/accounts*`, `/mcp` | GET/POST | `_authorized` / `_external_authorized` / JSON-RPC | Go 透传 | Python 兼容 | Python 兼容 | 外部 API 与 MCP 保持原样 |
| `/`, `/health`, `/panel/*`, `/accounts*`, `/usage*`, `/settings*`, `/tasks*`, `/scheduler*`, `/logs*`, `/pricing*`, `/updates*`, `/proxy/*`, `/agents*`, `/codearts*`, `/raccoon*` | GET/POST | 面板会话 / 本机限制 / 公开状态 | Go 透传（清洗外部伪造内部头并重建 `X-WB-Client-IP`） | Python 兼容 | Python 兼容 | 面板 UI 与管理写入唯一由 Python 处理 |
| `/_internal/gateway/*` | GET/POST | **强随机 `X-WB-Internal-Token` (`hmac.compare_digest`)** | 公共入口一律 404 | 公共入口一律 404 | 公共入口一律 404 | 仅限 Go ↔ Python 本机 IPC |

---

## 二、SQLite 主账本 Schema（`wb_ledger.py` v1，`APP = 0x57424C31`）

`wb_ledger.validate()` 严格校对 `sqlite_master`、`PRAGMA application_id`、`PRAGMA user_version = 1`、`PRAGMA integrity_check` 以及 `events` 与 `metadata` 字节偏移/条数/Token/积分总和一致性。

- **`events`**：`(id INTEGER PRIMARY KEY, at REAL, day TEXT, key TEXT, account TEXT, realm TEXT, model TEXT, n INTEGER, prompt INTEGER, completion INTEGER, reasoning INTEGER, cached INTEGER, total_tokens INTEGER, credit REAL, raw BLOB)`
  - 通过 `raw` JSON 内追加可选字段 `"gateway_event_id": "<request_id>:<sub_seq>"` 保持向后完全兼容。
- **`metadata`**：`(id INTEGER PRIMARY KEY, state TEXT NOT NULL)` —— `offset, rows, requests, tokens, credit, legacy, skipped, generation, archived`
- **`extra`**：`(id INTEGER PRIMARY KEY, name TEXT, data BLOB, stamp INTEGER)` —— 辅助存储与混合内核原子幂等记录：
  - `hybrid_intent`: 准备阶段写入最小意图（`request_id, lease_id, attempt_id, started_at, key_id, model, account` — 无密钥/正文）
  - `hybrid_settled`: 同一 `BEGIN IMMEDIATE` 事务中随 `_insert` + `_save` 写入，记录 `gateway_event_id` 与负载摘要，用于重放去重与冲突告警
  - `hybrid_unresolved`: 远端结果未知或异常终止记录，待人工/对账核查，不编造成功记录
