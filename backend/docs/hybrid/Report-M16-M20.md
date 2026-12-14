# M16–M20 深度 Go 开发版

本地开发构建，基于 1aa9fb6。默认入口保留 Python 经典模式。使用全新目录解压，禁止两个实例指向同一份账号和账本。升级前停止旧进程并完整备份账号、配置、用量目录。回退时使用匹配旧版的备份，另行保留升级后产生的记录。

## 两种启动方式

1. 常规模式沿用原启动脚本。要试用深度 Go，在同一 PowerShell 中设置 `$env:WB_GATEWAY_DEEP="1"`，启动 `python -X utf8 wb_proxy.py`，在管理面板选择 Go 原生并检查运行状态。Windows 便携版可用 `.\python\python.exe` 代替 python。切回经典模式后可移除环境变量。
2. 常驻模式适合测试管理服务重启。先用常规入口初始化 settings.json 和 usage/ledger.sqlite3，完成 SQLite 转换后关闭常规实例。在应用根目录用独立的测试数据运行以下命令。

```powershell
python -X utf8 wb_gateway_resident.py --host 127.0.0.1 --port 8899 --accounts-dir ./accounts --usage-dir ./usage
```

常驻入口固定 Go 原生。切换内核需停止常驻入口并用常规入口重启。管理进程重启期间不应用备份。若有待恢复备份，先停止整个常驻实例，再以相同目录启动一次 wb_proxy.py 完成恢复并确认结果。

## 功能与边界

- M16 在内核面板选择出口、模型及授权密钥，确认后自检 Chat、流式 Chat、Responses、Messages。可能消耗积分，未启用的能力会跳过。账号探测支持指定账号。Windows 和 Linux 以外的平台进行经典入口自检需另装 psutil，缺失时会拒绝发送。Responses 续接按密钥隔离，仅在进程内短期保留，重启后需要重传上下文。
- M17 常驻监管器将管理进程和 Go 公共端口分离。策略快照到期后最多延用 300 秒，期间校验本地配置、凭证、权限和有效期。管理不可用时不能依赖配置变更即时生效或凭证续期。Go 发起续期调度，Python 持锁写账号。监管器本身仍依赖 Python。
- M18 SQLite 记录预留、结算、冷却和视频任务恢复状态。预留使用估算，不能保证最终实际消耗严格低于剩余预算。遇到未决账单先核对再恢复。
- M19 经典协议、HTTP、管理和统计拆为独立 Python 模块。内核面板、监控和自检资源位于 web/，升级时需一并更新。
- M20 隔离国际版账号在开发过程中调用 deepseek-v4.1-flash，四次 HTTP 200 且均回复 43，依次为 63、55、55、58 Token。SQLite 已结算 4 笔，记录积分为 0。此结果来自模块拆分和最终打包之前，不能证明上游实际扣费为零。

## 离线验收

先编译本机 Go 二进制到 bin/wb-gateway.exe（Unix 去掉扩展名）。在仓库根目录执行回归，测试使用隔离环境和模拟上游。

```powershell
python -X utf8 tests/run_all.py --jobs 6
python -X utf8 -m unittest discover -s tests/hybrid -p 'test_*.py' -v
python -X utf8 tests/hybrid/faults.py -v
cd tools/wb-gateway
go vet ./...
go test -race -count=1 ./...
```

验收检查管理与 Go 进程分别重启、密钥撤销、排队后重校验、跨日额度、断流和重复结算。Windows 跳过 POSIX 信号专用测试。Linux、macOS 仅交叉编译，Docker 未实跑。未进行压力测试，无性能收益结论。
