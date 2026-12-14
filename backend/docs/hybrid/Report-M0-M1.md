# v2.6.1-go · M0 校准与 M1 入口联调

**决策：保留 Python 默认，允许在隔离环境试用 Go 透传。** 本轮交付覆盖模拟器、严格对账、Go 公共入口与 Python 控制面。当前没有 Go 原生 Chat、Responses 或 Messages。所有上游业务流仍在 Python 处理。禁止用本报告估算 Go 原生收益、宣称正式容量或开启自动迁移。

## 运行方式

基线为 v2.6.1（e0518b73cfe6fead67fbe49b9aa231bf19f44ea5），开发起点为 55f7f78。原有 TLS 桥与本入口是两个程序，不能互相替换。入口只依赖 Go 标准库，程序版本 2.6.1-go，Python 对外版本保持 2.6.1。普通 Python 启动无需 Go。手动在独立开发目录构建：

~~~powershell
New-Item -ItemType Directory -Force bin | Out-Null
Push-Location tools/wb-gateway
go vet ./...
go test -count=3 ./...
go build -trimpath -o ../../bin/wb-gateway.exe ./cmd/wb-gateway
Pop-Location
~~~

Linux/macOS 改为无扩展名的 bin/wb-gateway。Go 竞态检测需在支持 CGO、有 C 编译器的环境另跑 go test -race -count=3 ./...，不可使用竞态构建压测。

使用独立账号和用量目录，端口自行选择空闲回环端口。不要让两个实例共写相同目录。第一行和第二行分别用于启动和回退，运行第二行之前先在面板关闭整个实例、确认进程退出。替换示例路径。

~~~powershell
python wb_proxy.py --host 127.0.0.1 --port 18878 --accounts-dir ./lab/accounts --usage-dir ./lab/usage --gateway-engine go
python wb_proxy.py --host 127.0.0.1 --port 18878 --accounts-dir ./lab/accounts --usage-dir ./lab/usage --gateway-engine python
~~~

优先级为 CLI、WB_GATEWAY_ENGINE、设置项 gateway_engine、默认 python。不要配置 native_routes 来验证 M1。Go 二进制缺失默认显式报错；只有 WB_GATEWAY_FALLBACK_PYTHON=1 才允许缺包时回退。只在受控开发机使用 WB_GATEWAY_BIN 指定可信二进制。内核切换不需要修改数据库或恢复旧快照。

### 入口限制

- 只有 Go 绑定公共地址，Python 与 Go 的内部服务分别使用随机回环端口。启动管道传入一次性凭据，父进程负责排空和关闭存储。内部转发不会继承环回特权。面板、OAuth 回调与对外地址提示继续使用原公共端口。
- 当前 Go 按直接 TCP 对端识别客户端，清除外部转发头。依赖可信反向代理的 IP 限制、黑名单或源地址日志时，保留 Python 入口。未验证 WebSocket 升级、容器停止、OpenWrt、ARM 和其他操作系统。
- WB_GATEWAY_TEST_STATUS_FILE 仅供隔离测试写入白名单状态，不能设为用户文件。测试观察进程代次、真实命中计数与排空状态。M1 的 delegate 表示已转交 Python，包含后续被 Python 鉴权拒绝的请求；rejected 表示在 Go 层拒绝。native 的计数必须为零。

## 为什么撤回上一轮吞吐量结论

旧 quick SSE 配置为首帧 25 ms、后续 19 个间隔各 5 ms，单次不应短于 120 ms。用旧测试脚本在本机复测 10 并发、5 秒，两轮分别得到 96.8 和 92.4 RPS。模拟器记录的 484 和 462 次调用都命中了 sse，但实际持续时间中位数均仅 16 ms。本机 Python 3.11.9 的 monotonic 使用 15.625 ms 分辨率的 GetTickCount64。并发 I/O 使 asyncio 合并提前到期的计时器，导致部分延时几乎消失。

隔离模拟循环改用 perf_counter 及其实际分辨率，不调整系统时钟或真实网关。复跑旧请求驱动时两轮模拟最小耗时分别为 247.3 和 229.0 ms。Windows 定时器调度也会延后，实际时长可大于理论值。每轮现在检查模拟器最小耗时与实际模式计数。原始 112.9 RPS 不再作为对照。首次复现异常时同时有其他本地测试，复现用于诊断错误而非性能排名。

另外已确认 HTTP 200 加空 SSE、提前 EOF、错误事件或无效 JSON 在旧驱动中会被误记为成功。新驱动检查正文、协议终止、错误、usage 和 HTTP 帧边界，兼容现有空 delta 的 usage 尾帧。分别记录测量窗口与排空后的吞吐，不丢弃在途失败。使用固定模拟内容，不要求真实业务所有响应都有文本。

## 验收记录

- Windows amd64，Ryzen 5 5600X，12 逻辑处理器，Go 1.27.5，Python 3.11.9，Node 25.8.1。原项目 383 个回归套件与独立的 hybrid 测试分别运行。Go vet、单元测试三轮及 race 三轮通过。
- 混合测试 37 项通过。三组矩阵各 12 个用例，比较 HTTP 状态、MIME、JSON/SSE 正文、工具序列、终帧、调用次数和处理路径。每组 9 次模拟上游调用对应 9 条已完成账本记录，重复、未决、差异均为 0。见 [矩阵](evidence/matrix.json)。
- 旧版本账本没有跨层请求 ID，严格对账仅在黄金样本中使用互异的消息指纹，歧义、缺真值和额外记录均报错。逐项核验账号、模型、Key、出口、五种 Token 和积分。不可据此推断任意重复提示、多尝试、取消、未知终态或崩溃恢复的正确性。M2 要使用逻辑请求 ID、尝试 ID 和计费子事件 ID。
- 通过 Windows 回环实例验证面板登录和积分换算 HTTP 200，无页面 JS 异常。活跃 SSE 期间发起面板关闭，末帧到达后进程退出且端口释放。隔离实例最小真实 Chat 一次，HTTP 200、模型回复 OK、17 Token、账本一条 completed，记录积分 0。delegate 变化 1，native 变化 0。未触碰已有服务，未提交账号或数据库。
- 这不是完整验收。T004、T005、T011、T012 中超出本轮测试的数据规模、异常路径、全平台验证或标准负载按清单保留阻塞，禁止据此宣称全部 M0/M1 通过。

## 断流和排空回归

模拟长流的首轮测试使用 10 并发和 3 秒发起窗口。共 23 次请求，20 次完整，3 次主动断开，模拟上游收到 **0 次取消**，按预期标记失败。原因是上游只发注释心跳时，Python 不写下游，因此没有感知 Go 已经关闭连接。只对混合入口的 Chat 流，在下一次读取上游块前检查回环连接的 EOF，沿用 client_aborted 分支结算。复测 20 次完整、3 次主动断开，模拟上游收到 **3 次取消**。另有独立测试要求两秒内取消、释放在途槽，并查询 SQLite 验证取消与随后排空的正常请求各有一条终态。

局限：如果上游连心跳都不发送，当前检查要等下一次读取返回，不保证在两秒内结束。其他协议未作同样承诺。三秒混合负载 136 次请求通过。以上仅验证功能，不代表长期稳定性。

[失败证据](evidence/long.json) · [修复复测](evidence/long-fixed.json) · [混合负载](evidence/mixed.json)

## 本机快速对照

三组分别为独立归档 v2.6.1、工作分支纯 Python、Go 入口透传。以相同种子交错次序，各档预热 1 秒、测量 5 秒、3 轮中位数。RPS 按成功数除以含排空的实际时间，RSS 为进程树之和。短请求 TTFT 列表示收到完整响应；首内容时间仅适用于 SSE。机器同时存在开发及验证活动，样本用于查错，未控制系统噪声。

| 负载 | 组别 | 并发 | RPS | P95 首内容 ms | P95 总耗时 ms | 峰值 RSS MiB | CPU 秒/千次 |
|---|---|---:|---:|---:|---:|---:|---:|
| sse | baseline | 10 | 29.44 | 77.5 | 389.2 | 108.6 | 15.32 |
| sse | python | 10 | 29.90 | 77.3 | 387.3 | 109.1 | 15.14 |
| sse | passthrough | 10 | 28.18 | 77.6 | 399.1 | 124.4 | 18.23 |
| sse | baseline | 50 | 114.85 | 285.7 | 1349.4 | 121.0 | 16.37 |
| sse | python | 50 | 121.61 | 280.8 | 1558.9 | 121.2 | 16.17 |
| sse | passthrough | 50 | 124.37 | 235.3 | 1293.8 | 143.7 | 19.42 |
| sse | baseline | 100 | 90.08 | 559.4 | 5032.1 | 133.0 | 15.87 |
| sse | python | 100 | 101.38 | 549.3 | 4537.9 | 133.4 | 16.85 |
| sse | passthrough | 100 | 109.20 | 616.1 | 4143.5 | 164.7 | 20.22 |
| short | baseline | 10 | 95.18 | 232.2 | 232.2 | 110.8 | 10.79 |
| short | python | 10 | 87.14 | 329.4 | 329.4 | 111.1 | 10.62 |
| short | passthrough | 10 | 103.38 | 211.6 | 211.6 | 126.5 | 11.76 |
| short | baseline | 50 | 85.34 | 3193.7 | 3193.7 | 121.0 | 11.71 |
| short | python | 50 | 77.28 | 3491.5 | 3491.5 | 121.2 | 10.92 |
| short | passthrough | 50 | 86.37 | 3135.1 | 3135.1 | 139.9 | 11.79 |
| short | baseline | 100 | 67.75 | 5467.4 | 5467.5 | 133.2 | 12.39 |
| short | python | 100 | 82.03 | 5515.5 | 5515.5 | 133.3 | 12.56 |
| short | passthrough | 100 | 86.53 | 5498.3 | 5498.3 | 157.0 | 13.83 |

原始脱敏数据：[SSE](evidence/sse.json) · [短请求](evidence/short.json)。单轮运行时客户端读取了当时的脚本，过程中继续加固了测试代次、采样和控制面。若要用于版本比较，请在固定提交独占机器重跑。100 并发 SSE 透传峰值 RSS 高于原版且首内容 P95 更高。M1 仍需 Python 长连接线程，没有实现 Go 原生资源节省。

**复测优先级。** 54 个单元合计 11,998 次 SSE 和 14,604 次短请求，响应和路径校验均无错误。passed 只说明该单元的正确性检查通过。10 和 50 并发短响应下，改造后纯 Python 吞吐分别低于原版约 8.4% 和 9.4%，10 并发 P95 也明显升高，超过方案的建议回归预算。固定环境和提交后要重测并剖析，不能据此放行默认行为变更。SSE 两个 Python 组实测均无客户端连接复用，Go 入口有复用，下一轮必须增加 --no-keepalive 排除差异。标准测试有结果前不作原生性能判断。

## 复现

先在仓库上级创建干净基线目录。以下命令从仓库根目录分别执行，任一命令非零都应停止、看日志。需 Go、Python、Node，建议安装 psutil 采集完整线程和句柄计数。

~~~powershell
git archive --format=zip v2.6.1 -o ../base261.zip
Expand-Archive ../base261.zip ../base261
python tests/run_all.py --jobs 6
python -X utf8 -m unittest discover -s tests/hybrid -p "test_*.py" -v
python tests/hybrid/run_matrix.py --engines baseline,python,passthrough --baseline-dir ../base261 --seed 260 --out ../artifacts/matrix
python tests/hybrid/reconcile.py --strict --input ../artifacts/matrix
python tests/hybrid/bench.py --engines baseline,python,passthrough --baseline-dir ../base261 --warmup 1 --seconds 5 --repeat 3 --concurrency 10,50,100 --profile sse --out ../artifacts/sse
python tests/hybrid/bench.py --engines baseline,python,passthrough --baseline-dir ../base261 --warmup 1 --seconds 5 --repeat 3 --concurrency 10,50,100 --profile short --out ../artifacts/short
~~~

正式验收使用 --preset standard，去掉 --warmup 和 --seconds 覆盖，按 10,50,100,200,500 分档评估 short、sse、long、mixed，并增加 --no-keepalive 对照。200/500 属探索档，先检查设备容量。未运行 24 小时 soak。M2 需加入第四组 go 并验证真实 native 命中，严禁把 passthrough 数字当作原生结果。测试目录中的日志和账本只在临时工作区保存。
