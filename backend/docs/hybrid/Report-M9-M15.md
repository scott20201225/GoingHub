# 深度 Go 化开发版 M9–M15

本地开发包基于 v2.6.1-go 的 1aa9fb6，包含此前 M4–M8 开发改动。该包不改变默认引擎。只使用隔离、合成数据做功能验收，没有压测或真实上游验收。

## 在独立目录试用

1. 解压便携包，在 wb-proxy 目录打开 PowerShell。用独立的账号目录和用量目录，勿与另一个网关同时使用同一份账本。
2. 首次使用可先运行 Python 管理面板，设置账号和 API Key，确保已启用 SQLite 主账本。启动独立请求链路前正常关闭旧实例。启用后请求必须带有效密钥，即使原有设置允许匿名访问。
3. 同一 PowerShell 窗口执行以下命令。端口 8899 仅作示例。

```powershell
$env:WB_GATEWAY_DEEP = '1'
.\python\python.exe -X utf8 .\wb_proxy.py --host 127.0.0.1 --port 8899
```

在内核面板选择 Go 原生并应用。已经保存 Go 原生的安装会直接进入新链路。环境变量 WB_GATEWAY_ENGINE 或显式 --gateway-engine 会锁定面板选择，需通过启动参数切换。Docker 构建使用本分支的 Dockerfile，设置 WB_GATEWAY_DEEP=1 并选择 Go 原生。已发布的旧镜像不包含该实现。

4. 登录面板查看“Go 独立结算”。管理接口 /settings/gateway 的 runtime.independent 为 true 表示已使用新链路。正常 Chat 请求应增加 deep_settled，prepare、finish 不参与。面板管理和策略发布仍会使用内部通信。
5. 回退前让在途请求完成，核查待结算和未决均为 0。面板可切回 Python。要使用上一代 Go 原生，正常关闭，清除本窗口的 WB_GATEWAY_DEEP 后重新启动。任何未决记录先核实上游结果，勿删除记录或盲目重放。独立模式关闭自动回退。

## 职责和限制

| 范围 | 实现与已知边界 |
| --- | --- |
| M9、M15 管理 | 账号、任务、面板、网络、设置、用量、供应商和智能体处理拆为 8 个 Python 模块。登录、账号刷新、模型目录、备份、旧链路及管理 API 仍由 Python 提供。主文件仍有约 3.2 万行。 |
| M10 请求 | Go 解析 Chat、Responses、Messages 和 Gemini 文本请求，处理工具历史及流式输出。部分高级字段、服务端历史续接、内置联网工具、文档与远程 Schema 不支持。模型推理缺省值使用静态映射。 |
| M11 供应商与媒体 | Go 处理 CodeArts 签名、小浣熊文本、Embeddings、WorkBuddy 图片、视频、语音合成和转录。小浣熊图片、部分供应商权益模型不在范围内。向量请求最多 256 项，面板上限小于 256 时关闭该路径。 |
| M12–M13 调度 | Go 校验密钥、模型和账号范围，控制全局、每 Key 和每账号并发，执行会话粘性、冷却和发出内容前的 429 换号。未知结果不自动重放。Key 日 Token 和累计积分按已落账用量准入，已并发放行的请求可能超出最后一笔剩余额度。 |
| M14 数据 | Go 直接使用已有 ledger.sqlite3 的事务、意图、代际隔离、结算记录与元数据。SQLite 由 Python 初始化或迁移。Python 读取新增事件更新面板统计。账号和设置继续用 JSON。 |

管理进程周期发布有效期 10 秒的内存策略。设置文件变化时校验摘要，等待新策略期间可以返回 503。账号可用性、每日账号保护及余额来自最近一次快照，存在刷新延迟。密钥、签名凭证与账号头仅在受保护的本机通道传送，切勿记录策略请求体。视频任务只保留在本进程，最多 4096 条、有效期 24 小时。提交后须查询终态才能取得异步扣费信息，重启会丢失任务跟踪。下载需要原 API Key，已提交任务不支持撤销。视频快照按默认时长估算预算。

## 无 Python 进程的验证入口

wb-gateway --standalone 只绑定回环地址，读取可信父进程通过标准输入提供的一行 JSON，字段为 listen_addr、ledger_path 和 policy。标准输入关闭时排空退出。使用已初始化的独立账本、非空 keys 和 accounts，参考 tests/hybrid/test_deep_engine.py 的 test_standalone。没有面板、动态登录、目录刷新或自动续期。不要把真实策略写入示例文件、命令行或日志。

## 验收方式

```powershell
python -X utf8 tests/run_all.py --jobs 6
python -X utf8 -m unittest discover -s tests/hybrid -p 'test_deep*.py' -v
python -X utf8 tests/hybrid/test_management_modules.py -v
python -X utf8 tests/hybrid/faults.py -v
Set-Location tools/wb-gateway
go vet ./...
go test -race -count=1 ./...
```

混合测试使用仓库 bin 目录下的当前平台 wb-gateway 可执行文件。竞态检测需要带 C 编译器的 Go 开发环境。验收核查相同请求只记一账、Python 可验证 Go 账本备份、密钥撤销和配额生效、跨账号隔离、故障暂停、进程排空及切回 Python。跨平台编译不能替代目标平台实机验证。
