# `X-Device-Token` 配置指南

本文说明国内版（CN）账号出现「重登后连续请求 20 次正常、第 21 次返回 `401` / `refresh` 返回 `12153 invalid_grant: refresh token revoked`」的背景与网关侧配置方式。

> **说明**：本仓库与 Docker 镜像**不内置**官方 `turing-sdk`、`node.exe` 或 Wine 运行时，也不会伪造假的 `X-Device-Token`。未配置真实 token 时，网关会优雅省略该请求头。

## 1. 背景原因

国内版客户端会在登录（`/v2/plugin/auth/state`、`/v2/plugin/auth/token`）、续期（`/v2/plugin/auth/token/refresh`）以及对话请求上携带由腾讯 Turing Shield SDK 生成的真实 `X-Device-Token`（通常以 `v3:` 开头）。上游会对会话关联的设备 token 做周期性校验（社区实测为约每 20 次请求核验一次），缺失或无效会触发 `12153` 会话吊销。

## 2. 优先级与生效规则

网关（Python 与 Go 双内核一致）按以下顺序读取 `X-Device-Token`：

1. `upstream.device_token_file`（文件内容非空且 ≤ 1KB，进程内缓存 TTL 为 **60 秒**）
2. 账号凭据文件中的 `deviceToken` / `device_token`（OAuth 登录时自动持久化）
3. `upstream.device_token`（全局静态回退）

区域开关：
- **国内版（CN）**：默认开启。
- **国际版（Intl）**：默认关闭（避免把多个国际版账号关联到同一个设备 token）。如需显式开启，在 `settings.json` 中设置 `"device_token_intl": true`。
- **CLI 身份（`product=cli`）**：无论哪个区域均不发送 `X-Device-Token`。

## 3. `settings.json` 配置示例

```json
{
  "upstream": {
    "device_token_file": "/path/to/device-token.txt",
    "device_token": "",
    "device_token_intl": false
  }
}
```

登录接口也支持临时通过环境变量覆盖（仅对允许发送该头的区域生效）：
- `CODEBUDDY_LOGIN_DEVICE_TOKEN`：直接指定 token 值
- `CODEBUDDY_LOGIN_DEVICE_TOKEN_FILE`：从文件读取 token 值

保存后可调用管理端点 `POST /settings/device-token/reload` 立即清空 60 秒缓存（返回信息仅含状态与长度，不回显 token 明文）。

## 4. 外部 Feeder 刷新方案

由于网关本身不执行官方 SDK，建议使用外部进程每 3–4 分钟调用官方桌面端自带的 `native/turing-sdk` 刷新并原子写入 `device_token_file`（先写临时文件再 `mv`/`rename`）。

### Windows（Node 22 + 官方 `turing-sdk`）

1. 使用 Node.js 22 加载官方 WorkBuddy 安装目录下的 `native/turing-sdk` 模块生成真实 token。
2. 将返回的非空 token（去除首尾空白）原子写入 `device-token.txt`。
3. 通过计划任务或后台脚本每 3–4 分钟执行一次。

### Linux 无头服务器（`wine64` + Windows `node.exe` + systemd）

1. 安装 `wine64`，准备 Windows 版 `node.exe` 与官方 `native/turing-sdk`。
2. **注意管道阻塞坑**：通过 `wine64` 运行 `node.exe` 时，`wineserver` 可能继承并长期占用 stdout/stderr 管道句柄，导致直接捕获输出（如 `subprocess.check_output` 或 shell `$(...)`）卡死。请务必将 stdout/stderr 重定向到临时文件后再读取。
3. 使用 `systemd.timer`（如 `OnUnitActiveSec=180s`）定时执行并原子替换 `device_token_file`。

## 5. 重登要求

已经因缺失 `X-Device-Token` 而创建（或已被吊销）的国内版会话，仅在后期补充 `device_token_file` **不会**重置旧会话的校验状态。配置好真实 `device_token_file` 后，请重新执行一次 OAuth 登录：

- 登录开始（`POST /v2/plugin/auth/state`）与轮询取票（`GET /v2/plugin/auth/token`）会自动带上该 `X-Device-Token`（不会发往 `LOGIN_ACCOUNT_PATH`）；
- 登录成功后该 token 会写入账号凭据文件的 `deviceToken` 字段；
- 后续续期、对话与媒体请求也会优先读取最新的 `device_token_file`。
