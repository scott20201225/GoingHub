暂停扩大迁移。三条原生路径均可在隔离环境试用，尚未达到第 6.2 节的性能验收要求。Python 仍是默认内核。这个分支不用于正式发布。

# 混合网关 M0 至 M3 验证记录

2026-12-14，基线 v2.6.1 e0518b7，开发起点 23048cf。Windows amd64，Python 3.11.9，Go 1.27.5。测试使用随机回环端口、两名合成账号和独立 SQLite 主库。只有下述三条冒烟请求使用临时隔离的真实账号。没有迁移现有实例或数据。

## 已验证的行为

- 383 套原项目测试通过，零失败和跳过。Go 包的 vet、单元测试和 race 通过。混合测试的 POSIX SIGTERM 用例在 Windows 跳过，交由 Linux 工作流运行。
- 干净基线、同版 Python、Go 透传、Go 原生各跑 12 个冻结用例。对比响应结构、SSE 顺序、错误和路径，四组无差异。各组 9 次模拟上游调用，9 条计费事件，合计 629 Token，逐笔对账零差异、零重复、零未决。原生组 Chat 4、Responses 2、Messages 2，8 次 Go 出站。compact 和 count_tokens 均回到 Python，只有 compact 访问模拟上游。错误 Key 和未知路径均未出站。命中率按原生候选为 8/8，按计费请求为 8/9。
- 14 项故障注入覆盖续租、取消、丢失确认、重复执行、写锁、持久化失败、重启、429/500、首帧后中断、超大请求与分片工具调用。另以 SQLite 事务测试覆盖进程丢失、空间不足、并发写、文件更换、历史裁剪与备份恢复。
- 合成测试验证跨两种路径的全局、Key、账号并发限制，排队时撤销 Key 或停用账号，以及按北京时间跨月、跨日、百万 Token 边界和实时统计。兼容性对照覆盖面板、LAN 强制鉴权、会话失效、来源地址、别名、Gemini 和其他供应商关闭时的行为。未接入真实媒体、CodeArts 或 Raccoon 服务。
- Chrome 隔离登录后打开用量页，积分换算 HTTP 200，无页面脚本错误。真实模型 deepseek-v4.1-flash 的 Chat、Responses、Messages 各一次非流式最小请求，分别为 17、17、61 Token，均返回 HTTP 200 和 OK。原生出站计数从 0 递增至 3，3 条独立 completed 事件。账本 credit 均为 0，不能据此推断供应商最终扣费。此后修正了排队拒绝时 429 响应的转交，未重复发送真实请求。

## 使用及回退

在独立目录构建。Windows 用以下命令，Linux 去掉 exe 后缀。

~~~powershell
New-Item -ItemType Directory -Force bin | Out-Null
Push-Location tools/wb-gateway
go vet ./...
go test -race -count=1 ./...
go build -trimpath -o ../../bin/wb-gateway.exe ./cmd/wb-gateway
Pop-Location
python wb_proxy.py --host 127.0.0.1 --port 18878 --accounts-dir ./lab/accounts --usage-dir ./lab/usage --gateway-engine go --gateway-native-routes chat,responses,messages
~~~

必须已有 SQLite 主账本，旧 JSONL 数据不会自动迁移。未启用 Messages 时仍按原开关拒绝。仅设 Go 引擎且路由列表为空时是透传。回退前关闭整个隔离实例，原目录保持不变，改用 --gateway-engine python 启动。不要让两个实例共写同一目录。Dockerfile 包含 Go 二进制，容器仍以 Python 为默认入口，环境变量为 WB_GATEWAY_ENGINE 和 WB_GATEWAY_NATIVE_ROUTES。本次未发布镜像。

Go 负责单端口入口、上游 HTTP 连接池、SOCKS5、超时、SSE 和三种协议转换。Python 复用原有准入、配额、账号与上游请求构造逻辑，SQLite 只由 Python 写。租约有效期 45 秒，长流每 10 秒续约。意图先持久化，终态、事件、汇总和结算摘要在同一事务提交。客户端最终成功帧等到提交确认后才发送。相同 finish 重放不重复扣减，冲突返回 409。

出现无法确认的出站结果时保留 hybrid_unresolved 并拒绝新的原生计划。停止实例、备份完整数据，核对运营商侧记录和账本后再做人工处置。可以暂时切回 Python。没有自动清除未决记录或自动补扣机制。普通 Python 兼容流量不受这个原生门控保护。

## 限制与性能

- 新入口只看到直接对端 IP。依赖外层代理还原 IP 的部署继续使用 Python。短路径别名、带查询串的请求、压缩或分块输入、超出 2 MiB 控制帧的请求走兼容路径。结构化工具事件已经覆盖，尚未完整移植从普通文本恢复泄漏工具调用的启发式逻辑。未确认的超时不会自动重放。
- 初版压测中合成账号可能在第 20 秒触发独立积分检查，从而失效。测试夹具已关闭启动积分预热并隔离用户目录。模拟器改为单调时钟绝对调度。修正后干净基线标准 SSE 10 并发，预热 30 秒、测量 120 秒，240 次成功、零错误，TTFT P95 为 140.42 ms。这只是一轮校准。
- 短测仅用于定位瓶颈。初测 10 并发短响应原生约 61 RPS，同版 Python 约 102 RPS。短测长流中干净基线和同版 Python 未通过模拟上游断开检查，Go 透传和原生均通过。后续复用了 SQLite 写连接。每次原生请求仍需要至少两次 IPC 和意图、结算两笔事务。不能将短测、并行运行期间的数据或固定上游延迟推导为正式容量。
- Linux、容器和长测结果以本提交的 Actions 日志及 synthetic 结果为准。长测按提交标记触发，短响应、SSE、混合负载对比四引擎，长流单独核验冻结基线。两小时混合负载记录首末小时内存、线程和句柄，必须检查排空和趋势。未跑满、缺样本或有路径差异的结果不得判通过。

## 复现

先将干净 v2.6.1 导出至旁边的 baseline261 目录。仅用模拟器运行下列命令。长流标准测试将正式时长自动延长至 300 秒。bench 运行通过只代表负载、路由和响应校验通过，另需对照性能门槛。

~~~powershell
python tests/run_all.py --jobs 6
python -m unittest discover -s tests/hybrid -p "test_*.py" -v
python tests/hybrid/faults.py -v
python tests/hybrid/run_matrix.py --baseline-dir ../baseline261 --engines baseline,python,passthrough,go --out ../matrix
python tests/hybrid/reconcile.py --strict --input ../matrix/go
python tests/hybrid/bench.py --preset standard --profile sse --baseline-dir ../baseline261 --engines baseline,python,passthrough,go --concurrency 10,50,100,200,500 --out ../sse
python tests/hybrid/bench.py --profile soak --engines go --seconds 7200 --concurrency 10 --out ../soak
~~~
