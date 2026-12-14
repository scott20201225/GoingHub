# 网关内核选择与状态监控

2026-12-14，基于开发分支 v2.6.1-go 的 1aa9fb6。默认仍为 Python。本轮为 M4.1 至 M8 开发构建。

## 运行

使用 Python 启动原网关。在「设置 → 网关内核」或 `/?tab=settings&group=kernel` 查看当前运行和已保存配置。优先级为命令行、环境变量、设置文件。前两项指定内核或路由时，面板仅允许查看。

| 模式 | 执行路径 | 依赖 |
|---|---|---|
| Python 经典 | 原有 Python 监听和业务处理 | 无需 Go |
| Go 原生（实验性） | Chat、Responses、Messages 在允许的范围内原生处理，其余走兼容路径 | 同版 wb-gateway 和 SQLite 主账本，无未决账单 |

独立 Go 兼容模式已移除。旧设置文件只有 go 且原生路由为空时，系统使用 Python，保留原设置并在面板提示。显式指定 WB_GATEWAY_ENGINE=go 或 --gateway-engine go 时，优先沿用有效路由子集，否则启用三条原生路由。显式将 WB_GATEWAY_NATIVE_ROUTES 设为空仍回到 Python。

源码用户在 tools/wb-gateway 目录运行 `go build -trimpath -o ../../bin/wb-gateway.exe ./cmd/wb-gateway`，非 Windows 去掉 .exe。也可通过 WB_GATEWAY_BIN 指定程序。手工配置的原生路由子集会在原生模式内保留。旧 JSONL 不会因切换而转换。

「仅保存」写入配置，下次启动按保存的模式运行。自动回退策略保存后立即供监督进程使用。「保存并切换」等待已有请求完成，期间新请求可能收到 503，监听切换时会短暂断开。排空超过 30 秒保留当前服务，已保存的选择仍待生效。必要时重新选择当前内核并保存。切换保留 Python 进程、登录会话和账本。若面板无法连接，可用 `--gateway-engine python` 启动并检查日志和配置。

自动回退默认关闭。开启后 Go 异常退出会尝试切回 Python，不重放已发出的请求。原生请求状态不明时请检查未决账单，避免重复操作。命令行环境 WB_GATEWAY_FALLBACK_PYTHON 可覆盖回退策略。

## 指标

页面可见时每 5 秒更新。CPU 按单核计，首次采样或系统不支持时显示横线。进程表包含 PID、内存、线程、TCP 连接。Go 监控展示排队、在途请求（扣除当前查询）、IPC、连接复用与路由分布。原生占比按原生和兼容两者之和计算，拒绝另列。其他路由含管理请求。进程计数会随重启重置。关注待结算、未决和回退原因。

## M5 和 M6 请求路径

| 业务 | Go 处理 | Python 保留 |
|---|---|---|
| Chat、Responses、Messages | 受支持请求的连接、流式协议处理、工具调用与取消 | 鉴权、账号、额度、上游计划与最终记账 |
| Gemini 文本 | 带 Authorization 的标准 generateContent 与 streamGenerateContent 适配，计入 Chat 原生命中 | 搜索、扩展参数等沿用原适配器 |
| CodeArts、小浣熊、Embeddings | 上游 HTTP 请求、代理连接、响应传输 | 供应商协议、签名、重试决策与用量换算 |
| 图片、视频、TTS、ASR | 生成与编辑、视频提交及轮询、预签名上传及产物下载、语音的上游传输 | 输入检查、任务状态、编码转换和计费 |

管理端点与不符合原生条件的请求仍可转交 Python。媒体和供应商的业务适配仍需 Python。面板的 Go 上游转发计数只覆盖独立的内部出站调用，不代表原生对话总数。平均授权与调度统计 prepare 调用，平均结算统计 finish 调用，单位为毫秒。旧版本无数据时显示横线。

## M7 恢复

新内核要求就绪握手声明 outbound_v1。未确认执行结果的租约进入未决，保留账本证据，限制新原生请求。重复结算校验请求身份，切换期间只允许已接收请求继续续租和结算。关闭时回收旧进程持有的租约。排查时先检查面板的待结算、未决和运行日志，勿盲目重发可能已经计费的请求。

## M8 部署

- Windows 便携版带 Python 运行时，解压到独立目录，通过原启动脚本启动。验证后再迁移数据，避免两个实例同时使用同一账本。
- Linux 源码版在 tools/wb-gateway 运行 `go build -trimpath -o ../../bin/wb-gateway ./cmd/wb-gateway`，返回根目录运行 `python3 wb_proxy.py`。仅在需要锁定 Go 时追加 `--gateway-engine go`。
- Docker 在源码根目录执行 `docker build -t workbuddy-hybrid:dev .`。保留 /app/accounts、/app/usage 与 /app/subbridge-data 挂载。需要在面板切换时，移除 WB_GATEWAY_ENGINE 与 WB_GATEWAY_NATIVE_ROUTES 环境覆盖。不要把私有管理端口映射给外部。
- 更新 Python 和 Go 时使用配套版本。Windows 可执行文件仍在运行时，先正常关闭再更新。回退时保留 SQLite 主账本和账号目录。

## 隔离功能验收

在 Windows 使用本地模拟上游，分别核对基线、Python 与 Go 的协议行为和 SQLite 事件。使用 `python tests/run_all.py --jobs 6`、`python -m unittest discover -s tests/hybrid`、`python tests/hybrid/faults.py -v`。Chrome 测试需 Playwright，执行 `python tests/hybrid/check_panel.py`。在 Go 模块目录执行 `go vet ./...` 和 `go test -race ./...`。

本批未验证真实供应商，未执行压测和长稳。Linux 与 macOS 交叉编译不等于平台运行验证。Docker 重建、跨平台进程退出与其他未完成的发布门槛保留在 Acceptance.csv。
