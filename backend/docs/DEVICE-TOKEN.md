# `X-Device-Token` 配置教程（国内版 CN）

本文提供 `v2.9.1` 起 `X-Device-Token` 的完整配置指南，用于解决国内版（CN）账号「重登后连续请求 20 次正常、第 21 次返回 `401` / `refresh` 返回 `12153 invalid_grant: refresh token revoked`」的问题。

> **说明**：本仓库与 Docker 镜像**不内置、不下载**官方 `turing-sdk`、`node.exe` 或 Wine 运行时，也不会伪造假的 `X-Device-Token`。未配置真实 token 时，网关会优雅省略该请求头。

---

## 0. 先看自己需不需要配

| 使用场景 | 是否需要配置 |
| --- | --- |
| **仅使用国际版（Intl）** | **不需要**（`upstream.device_token_intl` 默认为 `false`） |
| **使用国内版（CN）且遇到 20 次请求后 401 / `12153`** | **需要** |
| **使用 `product=cli` 身份** | **默认按区域生效**（官方 CLI **`2.192.0`** 已集成 `TuringShield 2.82.1`，CN 默认透传，Intl 仍遵循 `upstream.device_token_intl`，未配置时安全省略请求头） |

### 五层优先级与校验规则（Python + Go 双内核完全一致）

网关按以下顺序读取 `X-Device-Token`：

1. **按号 HTTP 推送**：`PUT /settings/device-token/accounts/<uid>`（落盘于受保护的 `.wb-device-tokens.state`，`0600` 权限，不进备份导出，双内核 **5 秒**缓存共读）
2. **`upstream.device_token_file`**：
   - **单文件模式**：文件内容非空即用（缓存 **5 秒**）
   - **按号目录模式**：路径指向目录时，按 `<dir>/<uid>.txt` → `<dir>/<uid>` 读取（**缺号严格不回退全局**，防止串号；OAuth 登录发起 `uid` 为空时读取 `<dir>/default.txt`）
3. **全局 HTTP 推送**：`PUT /settings/device-token`
4. **账号凭据 JSON 中的 `deviceToken` / `device_token`**（OAuth 登录时自动持久化）
5. **全局静态 `upstream.device_token`**（当存在按号推送且没有全局推送时，已知 `uid` **不回退**本项）

校验与区域边界：
- **长度与字符**：上限 **131072 字节（128 KiB）**（官方 SDK 实测完整 `v3:` 令牌常见 **1054–1250 字节**，Windows 官方 `5.13.2` 实测可达 **28–38 KB**；读文件留 64B 换行余量；若未来上游或反向代理单头上限低于 128 KiB，请留意 `431` / `400`），仅接受**单行可见 ASCII**（`0x21..0x7e`）。
- **国内版（CN）**：默认开启。
- **国际版（Intl）**：默认关闭（`upstream.device_token_intl: false`），避免多号共用同一设备 token 被关联。
- **CLI 身份（`product=cli`）**：自 CLI `2.192.0` 起不再跳过，与 WorkBuddy / VSCode 共用五层解析与 CN/Intl 区域边界（无令牌时安全省略请求头，不伪造 `X-Device-Token-Error`）。

### 官方四套 SDK 变体与渠道号对照（不可混用）

| 渠道 | SDK 包 / 形态 | `turing-sdk-variant.json` | 默认 `channelId` | 备注 |
| --- | --- | --- | --- | --- |
| **WorkBuddy 桌面端（CN `5.13.2`）** | `native/turing-sdk`（`.node` + `TuringShieldSDK.dll`） | `{"variant":"domestic"}` | **`109144`** | 国内版桌面账号**必须**用此变体 |
| **WorkBuddy AI 桌面端（Intl `5.13.4`）** | `native/turing-sdk`（`.node` + `TuringShieldSDK.dll`） | `{"variant":"overseas"}` | **`400111`** | 需传 `--tmf-url https://www.turingfraud.net` |
| **VSCode `5.1.46889733` / IDE CN `5.1.1`** | `@tencent/turing-shield-sdk@1.6.3`（单 `.node`） | 国内版 npm 包 | CN **`109137`** / 海外 **`400101`** | 与桌面端 DLL 二进制完全不同 |
| **CodeBuddy CLI `2.192.0`** | `vendor/turing/win32-x64`（`TuringShield 2.82.1`） | 独立构建 | **`400101`**（`product.json`） | 国内需按渠道配置 `CODEBUDDY_TURING_CHANNEL_ID` |

> **防呆校验与三产品模式**：`scripts/device-token/generate.cjs` 支持 `--client workbuddy|cli|vscode`（WorkBuddy 桌面 `109144`、CLI `2.192.0` `109137`、VSCode `5.1.46889733` `@tencent/turing-shield-sdk@1.6.3` `109137`）。当 SDK 目录存在 `turing-sdk-variant.json` 时会自动拒绝渠道号错配（可用 `--allow-mismatch` 覆盖），并支持 `--tmf-url` / `WB_TURING_TMF_URL` 传入海外/自定义网关地址。

---

## 1. 第一步：准备外部 Feeder（`scripts/device-token/generate.cjs`）

仓库附带了无外部依赖的纯 Node 脚本 `scripts/device-token/generate.cjs`，可调用你本机已安装官方客户端里的 `native/turing-sdk`，支持 **`--out` 原子写文件** 和 **`--push` 直接推送 HTTP API**（可同时使用），且日志只输出长度、绝不打印令牌正文。

### 方案 0（最省心）：Windows 本机一键开启内置自动供给器（默认关闭）

如果你在装有官方 WorkBuddy 桌面端的 **Windows 本机**运行网关（便携版 / 源码 / Go 内核均可），无需手动配置计划任务或填路径：

1. 打开看板 **「设置 → 网络 → 设备 Token 文件 → Windows 本机自动供给器」**；
2. 点击 **「检测本机 SDK」**（优先匹配国内版 `domestic` 变体及同目录 Electron Node `WorkBuddy-app.exe`，避免误调外层启动器）；
3. 点一次 **「立即刷新」** 验证脱敏状态变为已就绪；
4. 勾选 **「启用自动供给」** 并点 **「保存供给器」**（默认每 240 秒在隔离子进程刷新一次，令牌 TTL 900 秒，写入双内核共享的 `0600` `.wb-device-tokens.state`，Python / Go 5 秒热读，绝不回显或打印明文）。

> 仍遵循五层优先级（按号推送与 `device_token_file` 优先级高于内置全局自动供给）。Linux / Docker / NAS 部署请继续使用下方的 `--push` 或 `wine64` 伴生容器方案。

### 方案 A：Windows 宿主机（手动脚本 / 任务计划程序）

可直接复用官方 WorkBuddy 桌面端自带 Electron 的 Node 模式：

```powershell
$env:ELECTRON_RUN_AS_NODE = "1"
& "C:\path\to\WorkBuddy.exe" scripts\device-token\generate.cjs `
  --sdk "C:\path\to\resources\app.asar.unpacked\native\turing-sdk" `
  --out "C:\workbuddy\device-token.txt" `
  --push "http://127.0.0.1:8788" `
  --api-key "<面板密码或API Key>" `
  --ttl 600
```

按号隔离推送时加上 `--uid <账号UID>`。用「任务计划程序」每 **3–4 分钟**执行一次。

### 方案 B：Linux 无头服务器（`wine64` + Windows `node.exe` + systemd）

1. 安装 `wine64`：
   ```bash
   sudo apt-get install -y --no-install-recommends wine64
   ```
2. 将官方 Windows 版 `native/turing-sdk/` 目录与 Windows 版 `node.exe`（v22）放到 `/opt/turing-linux/`。
3. **避坑**：直接用 `subprocess.check_output` 或 shell `$(...)` 捕获 `wine64` 输出可能被 `wineserver` 继承管道句柄而卡死，请重定向 stdout/stderr 到临时文件再读取（systemd 写 journal 不受影响）。
4. 使用 `systemd.timer`（如 `OnUnitActiveSec=180s`）定时执行 `generate.cjs` 原子更新文件或 `--push`。

### Docker / NAS 部署建议

- **免挂载方案（推荐跨机场景）**：直接用 `--push http://<网关地址>:8788 --api-key <key> --ttl 600`，令牌写入账号目录 `.wb-device-tokens.state`，Python/Go 双内核 5 秒内自动生效，无需挂载额外目录。
- **挂载文件方案**：建议**只读挂载目录**而非单文件（避免宿主机 `mv` 替换单文件后 inode 脱钩）：
  ```yaml
  volumes:
    - /host/turing-token:/app/turing-token:ro
  ```
  网关里填容器内路径：`/app/turing-token/device-token.txt`（单文件）或 `/app/turing-token`（按号目录）。

---

## 1.5 懒人方式：直接交给 AI 编程助手自动配置（可选）

> **说明与安全边界**：
> - 官方 WorkBuddy 安装目录里**没有现成的静态 `device-token.txt`** 可供复制，令牌必须通过本仓库的 `scripts/device-token/generate.cjs` 调用**你本机已合法安装的官方客户端 `native/turing-sdk`** 动态签发，并每 3–4 分钟刷新一次。
> - 本仓库与 Docker 镜像**不内置、不分发**任何官方闭源 SDK 二进制。
> - 把任务交给 AI 编程助手（如 Claude Code / Cursor / Codex 等）时，**请先审阅 AI 列出的待执行命令与定时任务再放行**，且不要把面板密码、API Key 或令牌正文发到公网日志或群聊。

### 模板 A：本机部署（定时写入 `device_token_file`）

```text
请先阅读本仓库的 docs/DEVICE-TOKEN.md，然后按以下要求帮我完成 X-Device-Token 本机自动刷新配置（先列出你要执行的全部命令和计划，等我确认后再运行）：
1. 检测我本机已安装的官方 WorkBuddy（或 CLI / VSCode）客户端目录，找到其 native/turing-sdk（注意不要去翻不存在的静态 device-token.txt）。
2. 使用本仓库自带的 scripts/device-token/generate.cjs（优先复用官方客户端 Electron 的 ELECTRON_RUN_AS_NODE=1 或本机 Node），先手动测试生成一次单行 v3:... 令牌到 <本机路径>/device-token.txt（只报告字节长度，绝不要打印令牌正文）。
3. 配置系统定时任务（Windows 任务计划程序 / Linux systemd.timer / macOS launchd 或 cron）每 3–4 分钟原子刷新一次该文件。
4. 帮我把 upstream.device_token_file 填入网关配置（或指导我在看板「设置 → 网络 → 设备 Token 文件」保存并重新加载），验证脱敏状态为 ready / loaded。
5. 完成后提醒我对受影响的国内版（CN）账号重新执行一次 OAuth 登录。
```

### 模板 B：Docker / NAS / 远程部署（使用 `--push` 推送 API）

```text
请先阅读本仓库的 docs/DEVICE-TOKEN.md，然后按以下要求帮我在装有官方 WorkBuddy 客户端的这台机器上配置远程 X-Device-Token 推送（先列出你要执行的全部命令，等我确认后再运行）：
1. 找到本机已安装的官方 WorkBuddy 目录下的 native/turing-sdk。
2. 使用本仓库的 scripts/device-token/generate.cjs，配合 --push http://<网关地址>:8788 --api-key <我的管理API Key> --ttl 600（如需按号隔离再加 --uid <账号UID>），先测试推送一次（只输出状态和字节长度，绝不要回显 API Key 或令牌正文）。
3. 配置每 3–4 分钟自动执行一次的定时任务持续推送。
4. 调用 GET http://<网关地址>:8788/settings/device-token（带 Authorization: Bearer 头）确认脱敏状态已就绪。
5. 完成后提醒我对受影响的国内版（CN）账号重新执行一次 OAuth 登录。
```

---

## 2. 第二步：在网关配置路径或使用推送 API

### 方式 1：网页看板配置单文件 / 按号目录（推荐，免重启）

1. 打开看板 **「设置 → 网络 → 设备 Token 文件」**；
2. 填入绝对路径（单文件如 `/app/turing-token/device-token.txt`，按号目录如 `/app/turing-token`）；
3. 点 **「保存路径」**，再点 **「重新加载」**，查看脱敏状态（来源、模式、长度、按号推送数）。

### 方式 2：编辑 `settings.json`

```json
{
  "upstream": {
    "device_token_file": "/app/turing-token/device-token.txt",
    "device_token": "",
    "device_token_intl": false
  }
}
```

### 方式 3：HTTP 推送 API（鉴权支持面板会话 `X-Panel-Token` 或 `Authorization: Bearer <api_key>`）

```bash
# 全局推送（ttl_seconds 可选 0..86400，0 = 不设硬过期；请求体上限 256 KiB）
curl -fsS -X PUT "http://127.0.0.1:8788/settings/device-token" \
  -H "Authorization: Bearer <key>" -H "Content-Type: application/json" \
  -d '{"token":"v3:...","ttl_seconds":600}'

# 按号推送（删号时自动清理该号推送，最多 2048 个账号）
curl -fsS -X PUT "http://127.0.0.1:8788/settings/device-token/accounts/<uid>" \
  -H "Authorization: Bearer <key>" -H "Content-Type: application/json" \
  -d '{"token":"v3:...","ttl_seconds":600}'

# 查询脱敏状态（含 mode/source/ready/stale/token_prefix/length/pushed_accounts，绝不回显全文）
curl -fsS "http://127.0.0.1:8788/settings/device-token" -H "Authorization: Bearer <key>"

# 立即清缓存重读并淘汰过期推送（仅限面板会话 X-Panel-Token）
curl -fsS -X POST "http://127.0.0.1:8788/settings/device-token/reload" -H "X-Panel-Token: <panel_token>" -d '{}'

# 清除全局 / 按号 / 全部推送
curl -fsS -X DELETE "http://127.0.0.1:8788/settings/device-token" -H "Authorization: Bearer <key>"
curl -fsS -X DELETE "http://127.0.0.1:8788/settings/device-token/accounts/<uid>" -H "Authorization: Bearer <key>"
curl -fsS -X DELETE "http://127.0.0.1:8788/settings/device-token?all=1" -H "Authorization: Bearer <key>"
```

登录接口也支持环境变量覆盖（仅对允许发送该头的区域生效）：
- `CODEBUDDY_LOGIN_DEVICE_TOKEN`
- `CODEBUDDY_LOGIN_DEVICE_TOKEN_FILE`

---

## 3. 第三步：重登国内版（CN）账号（关键）

已因缺失 `X-Device-Token` 创建或已被 `12153` 吊销的旧会话，**仅事后补填文件或推送不会重置上游校验状态**。请确认令牌就绪后重新执行一次 OAuth 扫码登录：
- `POST /v2/plugin/auth/state` 与 `GET /v2/plugin/auth/token` 会自动携带令牌并写入账号文件的 `deviceToken`（不会发往 `LOGIN_ACCOUNT_PATH`）；
- 后续续期、对话与媒体请求均按五层优先级热读最新令牌。

---

## 4. 常见排查

- **显示未加载 / 长度为 0**：检查路径权限、是否为单行可见 ASCII 且 **≤ 131072 字节**（`128 KiB`，兼容 28–38 KB 完整 `v3:` 令牌及后续扩容）。
- **Docker 文件更新后容器内不变**：请改用**目录只读挂载**或直接使用 `--push` HTTP 推送 API。
- **多号隔离提示**：全局单文件 / 全局推送会让全部非 `cli` 的 CN 账号共享同一设备令牌；需要隔离请使用按号目录或按号推送（同一台机器跑同一 SDK 生成的仍是同一底层设备画像）。
