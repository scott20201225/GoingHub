# M20.6 升级与回退指南

适用于从 v2.6.1 或 M20.5 迁移到本地开发版。账号、面板密码和系统设置仍在 accounts 目录。用量主账本为 usage/ledger.sqlite3，usage.sqlite3 和 logs.sqlite3 不能代替主账本。

## 首次升级

1. 停止旧实例，保留旧程序和原数据的完整副本。请勿将两个网关连接到同一份数据。准备足够空间存放快照、压缩包和转换后的账本。备份中含账号凭据，请限制目录权限。
2. Windows 完整包请解压到新目录。将原 accounts 和 usage 目录完整复制到 wb-proxy 下，使用订阅桥时也复制 subbridge-data。进入 wb-proxy 目录，双击 **start-go-panel.bat**。需要先检查兼容性时，在该目录打开 PowerShell 执行以下命令。

```powershell
.\python\python.exe -X utf8 wb_upgrade.py --check
```

3. 默认监听 127.0.0.1:8788。可执行 `.\start-go-panel.bat --port 8899` 更换端口。需要外部访问时先修改面板默认密码、配置 API Key，再使用 `--lan`。旧启动脚本和直接运行 Go 二进制不会经过本次统一启动器。
4. Docker 可在本版源码目录执行 `docker build -t wb-hub:m20.6-local .`，将原 Compose 的 image 字段替换为 `wb-hub:m20.6-local`，保留端口以及 /app/accounts、/app/usage 等卷。移除覆盖默认启动命令的 command 或 entrypoint，然后执行 `docker compose up -d --pull never`。本地包不改变已发布镜像。需要使用面板切换时，不设置 WB_GATEWAY_ENGINE。
5. 在设置的网关内核页确认当前程序、账本、升级检查和备份名。核对账号、历史 Token 和积分，再逐步恢复客户端连接。

## 升级检查与历史数据

- 启动器会在现有数据首次升级前创建并校验全量 ZIP，保存在 `accounts/.wb-data-backup/upgrade/`。同一代数据复用已校验的归档。成功恢复另一份备份后按恢复 ID 创建新归档。全新空目录在没有历史时不会创建空备份。需要日常备份时使用面板全量导出。
- 已有 SQLite 直接使用当前账本。检测到旧 JSONL 且没有同意转换时，先启动 Python 管理面板。通过现有迁移提示或用量存储设置启用 SQLite，再重启。已明确同意转换的配置按原选择处理。也可在停机后用 `wb_upgrade.py --convert` 明确同意转换并启动。旧文件移入各自目录的 .wb-data-backup/before-sqlite。
- 旧全量 ZIP 通过面板导入。按提示选择是否同步转换，确认后重启。恢复及转换在启动业务前完成。导入备份会替换数据，回退内核不需要导入备份。
- `--check` 仅检查现有配置和账本，不开服务、不转换、不生成密钥。返回 ready 表示现有配置通过，empty 表示尚未配置，legacy 表示需要处理旧账本。settings、auth、accounts、providers、media 和 policy 分别提示设置、鉴权、账号、第三方、媒体和策略问题。检查不调用真实上游，也不保证余额或凭据有效。
- 账号密钥列表优先，显式空列表保留撤销语义。其次使用旧版单密钥，未配置面板密钥时可使用 API_KEY、WB_PROXY_KEY 或 launcher_key。关闭鉴权的旧实例需明确选择 Python 或先启用鉴权。
- 默认模式下 Go 缺失、不可执行或架构不匹配时，在通过账本检查后回退 Python。明确指定 Go、配置非法、账本损坏、备份失败、端口占用或无法确认结算状态时不会强行接管。Go 已接收业务后的进程异常不会触发自动重放。请根据启动日志修复问题。若遇未决账单，先核对结算，切勿删除账本或重置未决标记。

## 切换内核

在统一启动器下，登录面板，在网关内核页确认回退到 Python。Go 停止接收新请求，排空在途请求，关闭管理子进程、账本和监听端口，再交给 Python。默认排空上限 30 秒。超时或出现未决结算时需要检查日志，可能需要手动重启。切换期间会短暂断开，刷新页面并重新登录。若只保存了选择，请按提示手动重启。切回 Go 需要再次重启。内核选择保存在 `accounts/.wb-data-backup/next-engine`，不覆盖现有用量。

容器可显式设置 `WB_GATEWAY_ENGINE=python` 或 `go` 并重建。环境变量优先，面板切换按钮会锁定。撤掉环境变量后重新使用保存的选择。Go 继续负责凭据续期，管理子进程在握手成功后按设置执行定时任务、积分和报价刷新。纯 Go 无面板模式不运行 Python 后台服务。

## 隔离验证

```sh
python -m unittest discover -s tests/hybrid -p "test_upgrade*.py" -v
python -m unittest discover -s tests/hybrid -p "test_managed_background.py" -v
python tests/hybrid/check_upgrade_261.py
python tests/hybrid/check_upgrade_panel.py
```

旧版备份测试需要本地 v2.6.1 Git 标签，浏览器测试需要 Playwright 和 Chrome。将当前 Go 可执行文件放在 bin/wb-gateway 或 bin/wb-gateway.exe。测试使用临时数据和模拟上游。压测数据请参考 M20.5 的原始报告，本版没有重新压测。
