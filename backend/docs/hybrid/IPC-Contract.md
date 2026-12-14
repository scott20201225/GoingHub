# WorkBuddy2API-Hub 混合内核 IPC 契约规范（v1.0）

> **M2/M3 实现范围**　原生路由必须显式选择并使用 SQLite 主账本。Go 只执行 Python 授权的计划。首次 prepare 成功后禁止回退。重复 prepare 仅在同一租约、相同载荷且未切换账号时返回原计划。下文样例用于描述协议，实际字段及限制见 [验证报告](Report-M0-M3.md)。
>
> 所有控制请求必须同时包含 X-WB-Internal-Token 和 X-WB-Internal-Epoch；POST 正文还必须含匹配的 epoch。普通转发每次校验本次启动专属的 Token，并从 Go 提供的单一 X-WB-Client-IP 恢复客户端地址，继续原来的用户鉴权。向普通客户端隐藏控制端点和传输凭据。Go 会剥离外部转发头，放在其他反向代理之后时只能看到直接对端 IP，需要保留真实来源地址的部署暂时使用 Python。


- **协议版本**：`protocol_major = 1`, `protocol_minor = 0`
- **传输层**：仅限本机回环（Python supervisor 监听 `127.0.0.1:<ephemeral_port>`），所有内部控制与管理回程均经 `X-WB-Internal-Token`（每启动生成 256-bit 随机密钥，`hmac.compare_digest` 校验）与当前进程 `epoch` 双向隔离。
- **公共入口隔离**：Go 公共入口对任何 `/_internal/*` 请求直接返回 `404`；转发普通/兼容请求至 Python 时剥除外部伪造的 `X-WB-Internal-*` / `X-WB-Client-IP` / `X-Forwarded-For` / `X-Real-IP`，由 Go 写入真实对端 IP 到 `X-WB-Client-IP`。
- **时钟与精度**：所有时间戳使用 **UTC 毫秒整数**（`ts_ms`）；超时预算使用单调时钟（`deadline_mono_ms`）；积分精度保持原始双精度数值不做中间四舍五入。
- **单请求最大控制帧载荷**：`2 MiB`（超过直接回退 `delegate` 走 Python 兼容链路）。

---

## 一、控制端点清单（前缀 `/_internal/gateway`）

| 端点 | 方法 | 用途 | 失败语义 |
|---|---|---|---|
| `/hello` | GET | 校验 `protocol_major/minor`、`epoch`、能力列表 | 主版本不符或 `epoch` 不匹配返回 `409` / 拒绝启动 |
| `/ready` | POST | Go 绑定公共端口成功后上报就绪与内部管理回调地址 | Supervisor 就绪前健康检查不放行 |
| `/prepare` | POST | 统一鉴权、限额/白名单/别名解析、路由分流（`native`/`delegate`/`reject`）、占槽、写意图、发租约 | 同 `(epoch, request_id)` 幂等重放返回缓存计划 |
| `/renew` | POST | 延长长流租约有效期（每 10s 续约，TTL 45s） | 租约已取消/过期/epoch 不匹配返回 `409` |
| `/cancel` | POST | 客户端断线或上游放弃前立即撤单并归还槽位 | 幂等归还槽位，绝不重复扣减 |
| `/retry_decision` | POST | 首块业务内容前瞬时错误/正文超时重试判定与账号切换 | `first_content_emitted == true` 时一律拒绝重试；不重复占全局槽 |
| `/finish` | POST | 单一 SQLite 事务提交终态、Token/积分与元数据并释放槽位 | 返回 `committed` / `already_committed` / `unresolved` / `conflict` |
| `/status` | GET | 汇总实际内核、版本、在途/待结算数、原生/兼容/拒绝命中数 | 脱敏输出，不含明文密钥或正文 |
| `/drain` | POST | 排空指示（停接新请求并汇报当前待结算计数） | 等待在途完成后归零退出 |

---

## 二、消息 Schema 与示例（全部脱敏）

### 1. `POST /_internal/gateway/prepare`
请求体：
```json
{
  "epoch": "4d3c...",
  "request_id": "req_0194...",
  "route": "/v1/chat/completions",
  "method": "POST",
  "ts_ms": 1797210000123,
  "client_ip": "127.0.0.1",
  "headers": {
    "authorization": "Bearer ***REDACTED***",
    "x-realm": "",
    "x-session-id": ""
  },
  "body": {
    "model": "deepseek-v4.1-flash",
    "stream": true,
    "messages": [{"role": "user", "content": "..."}]
  }
}
```
响应体（三种互斥决策）：
- **`delegate`**：不占槽、不调用上游，由 Go 透传至 Python 兼容链路：
  ```json
  {"decision": "delegate", "reason": "route_not_native"}
  ```
- **`reject`**：Python 已记录错误账单并构造精确协议错误（OpenAI 或 Anthropic 信封），Go 原样回写：
  ```json
  {"decision": "reject", "status": 401, "headers": {"Content-Type": "application/json"}, "body": {"error": {"message": "invalid api key ...", "type": "invalid_request_error"}}}
  ```
- **`native`**：已占 `key_slot` + `chat_slot` + `account_slot`、写入 `hybrid_intent` 并颁发 45s 租约：
  ```json
  {
    "decision": "native",
    "route_kind": "chat",
    "lease_id": "lease_...",
    "attempt_id": "att_1",
    "lease_ttl_ms": 45000,
    "key_id": "k_test_1",
    "realm": "cn",
    "model": "deepseek-v4.1-flash",
    "billed_model": "deepseek-v4.1-flash",
    "echo_model": "deepseek-v4.1-flash",
    "effort": "",
    "stream": true,
    "upstream": {
      "url": "https://copilot.tencent.com/v2/chat/completions",
      "headers": {"Authorization": "Bearer ***", "X-User-Id": "***", "Content-Type": "application/json"},
      "body_b64": "...",
      "body_encoding": "identity",
      "proxy": "",
      "header_timeout_ms": 30000,
      "idle_timeout_ms": 180000,
      "body_timeout_ms": 180000,
      "account_uid": "mock-cn-acct-1"
    },
    "plan": {
      "stream_stop_at_done": false,
      "response_meta": null,
      "web_meta": null
    }
  }
  ```

### 2. `POST /_internal/gateway/retry_decision`
请求体：
```json
{
  "epoch": "4d3c...",
  "request_id": "req_0194...",
  "lease_id": "lease_...",
  "attempt_id": "att_1",
  "stage": 1,
  "first_content_emitted": false,
  "first_chunk_emitted": false,
  "error_kind": "idle_timeout",
  "http_status": 0,
  "detail": "body timeout after 180s"
}
```
实现限定为尚未输出任何帧、未获得用量且收到明确 HTTP 429、500、502、503 或 504 时，允许尝试一个不同的合规账号。连接或正文超时无法排除已发生扣费，保留未决记录，不自动重发。与原设计的两段正文重试存在差异。

### 3. `POST /_internal/gateway/finish`
请求体：
```json
{
  "epoch": "4d3c...",
  "request_id": "req_0194...",
  "lease_id": "lease_...",
  "attempt_id": "att_1",
  "sub_seq": 0,
  "gateway_event_id": "req_0194...:0",
  "outcome": "completed",
  "status": 200,
  "error_message": "",
  "auto_retry": false,
  "stream": true,
  "elapsed_ms": 142,
  "ttft_ms": 28,
  "gen_ms": 114,
  "usage": {
    "prompt_tokens": 55,
    "completion_tokens": 120,
    "total_tokens": 175,
    "completion_tokens_details": {"reasoning_tokens": 0},
    "prompt_tokens_details": {"cached_tokens": 8}
  }
}
```
响应体：
```json
{"status": "committed", "gateway_event_id": "req_0194...:0"}
```
当同 `gateway_event_id` 带着相同摘要重放时返回 `{"status": "already_committed"}`；摘要不一致时记录冲突告警并返回 `409` `{"status": "conflict"}` 且不覆盖原账本；`outcome = "unresolved"` 时记入 `extra(name='hybrid_unresolved')` 而不伪造成功用量。
