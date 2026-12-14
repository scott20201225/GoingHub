# v2.7.0-rc.1 候选版升级与回滚

适用于从 v2.6.1 升级的 Windows 便携版和 Docker 用户。RC1 支持先升级程序，继续使用 Python，之后再决定是否启用 Go。建议先在隔离环境用数据副本验证。只想跟随稳定版的用户可暂缓升级。

## 本版变化

- 统一启动器负责旧数据检查、备份和内核切换。Go 可接管监听、鉴权、调度、协议处理和用量结算，Python 继续提供管理面板与后台任务。
- 传统布局的概览新增实时负载、用量趋势和账号概况。刷新和翻页时保留账号全表排序。
- Go 和 Python 均将 CodeArts 明确的 81011 审核拒答记为 403，停止重试和换号，账号不进入冷却。流式响应已经开始时，客户端会收到错误事件。

## 升级前准备

1. 等待请求结束，记录运行内核、账号数、累计请求数、Token 和积分。记录原启动参数、端口及旧程序版本。Docker 用户还应保存 Compose 配置、环境文件、挂载位置和可恢复的旧镜像 ID 或摘要。
2. 停止旧实例，确认没有其他进程写入同一数据目录。完整备份旧程序及 `accounts/`、`usage/` 和使用中的 `subbridge-data/`，包括隐藏文件。将副本存放在安装目录和挂载卷之外，确认可读取并限制访问，备份含凭据。
3. 为解压、自动快照和 SQLite 转换预留空间。以下两种安装方式任选其一。等对应的 RC1 产物可用后再切换，稳定版面板的在线更新会跳过预发布版本。

## Windows 完整包

1. 从 [v2.7.0-rc.1 发布页](https://github.com/niyouqianma/workbuddy2api-hub/releases/tag/v2.7.0-rc.1) 选择 `workbuddy2api-hub-v2.7.0-rc.1.zip`。在下载目录运行以下 PowerShell 命令，与发布页的 `SHA256SUMS` 对应条目核对，一致后再解压。

   ```powershell
   Get-FileHash -Algorithm SHA256 .\workbuddy2api-hub-v2.7.0-rc.1.zip
   ```

2. 将包内 `wb-proxy` 解压到原目录的上一级，合并同名目录并替换程序文件。如果安装目录已改名，将包内文件夹的内容复制到实际安装目录。确认原 `accounts`、`usage` 与 `wb_proxy.py` 同级。遇到文件占用时，先确认旧进程已退出，再完整解压。
3. 运行 `start-wb-proxy.bat` 或原来使用的局域网、可见窗口脚本，保留原端口参数。也可使用 `start-go-panel.bat`。只启动一个入口，用原密码登录面板。

## Docker 保留原卷升级

在原 Compose 项目目录操作，沿用原项目名。以下假设服务和容器均名为 `wb-proxy`。在移除旧容器之前检查挂载。

```sh
docker inspect wb-proxy --format '{{json .Mounts}}'
docker inspect wb-proxy --format '{{.Image}}'
docker compose stop wb-proxy
```

确认 `/app/accounts`、`/app/usage` 和已使用的 `/app/subbridge-data` 对应原数据。保留已有匿名卷。如果数据只在容器可写层，先导出、核对并配置持久化挂载，再重建。不要执行 `docker compose down -v`。

完成停服备份后，将原服务的 `image` 行改为

```yaml
image: ghcr.io/niyouqianma/workbuddy2api-hub:v2.7.0-rc.1
```

如果原 Compose 使用 `WB_IMAGE` 插值，也可在项目的 `.env` 中设置 `WB_IMAGE=ghcr.io/niyouqianma/workbuddy2api-hub:v2.7.0-rc.1`。保留端口、密钥、用户权限和挂载。移除绕开默认启动器的 `command` 或 `entrypoint` 覆盖项，需要向导时留空 `WB_GATEWAY_ENGINE`。

```sh
docker compose config --images
docker compose pull wb-proxy
docker compose up -d --no-build wb-proxy
docker compose ps wb-proxy
```

逐条执行，先确认解析出的镜像含完整的 `v2.7.0-rc.1` 标签。拉取失败时停止升级，恢复原配置并启动原容器。启动后再次核对挂载，若面板呈现空白新安装，先停服检查项目名和卷路径。

## 首次登录与验收

未指定内核的旧安装通常先以 Python 启动。登录后核对向导中的数据和兼容性检查结果。新装、已选定内核或已有 Go 配置的实例可能跳过提示，可在「设置 → 网关内核」查看实际运行状态。

| 当前情况 | 操作 | 结果 |
| --- | --- | --- |
| 暂不迁移 | 选择「稍后再说」或「保留 Python，不再提醒」 | 继续使用 Python，之后可从设置重新打开向导 |
| 历史用量为 JSONL | 选择「转换并启用 Go」 | 备份、转换并核对历史用量，通过后启用 SQLite |
| 已有兼容的 SQLite 主账本 | 选择「启用 Go」 | 沿用 `usage/ledger.sqlite3` |

切换会暂停接收新请求并等待在途请求结束。期间可能短暂断线，请勿重复提交、强制退出或重建容器。自动备份位于 `accounts/.wb-data-backup/upgrade/`。完成后从原地址重新登录，检查版本、实际运行内核、账本状态以及升级前记录的四项统计。确认一致后再恢复流量。

## 回滚

**只退回 Python，保留新用量**。优先在「设置 → 网关内核」切回 Python，按提示等待切换或手动重启，再确认运行内核。已转换的账本继续使用 SQLite。若环境变量锁定内核，可将 `WB_GATEWAY_ENGINE=python` 传给启动器后重启，Docker 需在服务环境中设置并重建容器。撤销强制指定后才能恢复面板选择。

**退回 v2.6.1 程序和升级前数据**。先停服，另存 RC1 当前的完整数据和日志。恢复升级前快照会丢失快照之后的用量和配置变更，需要保留这些记录时优先只切换内核。

- Windows 在独立目录恢复备份的旧程序和配套数据，使用原启动脚本。手动覆盖安装不会自动还原旧文件。
- Docker 恢复原 Compose 配置和环境文件，将镜像固定到之前保存的版本或摘要，确认使用升级前数据副本对应的挂载，再执行 `docker compose up -d --no-build --pull never wb-proxy`。本地需保留旧镜像，避免重新拉取已变化的 `:latest`。

确认只有一个实例运行，重新登录并与升级前的记录核对。不要将旧账本直接覆盖到仍在写入的目录。

## 限制与异常处理

- Go 需要兼容的 SQLite 主账本。直接运行 `python -m wb_proxy` 或 Go 二进制会绕过统一向导。纯 Go 无面板模式不会运行 Python 后台任务。
- 发现账本损坏、未决结算、备份验证失败或统计不符时，暂停切换，保留日志和备份，检查磁盘、权限与账本状态。不要删除未决标记。进程中断后从原启动器重新检查，已发出的模型请求不会自动重放。
- RC1 尚未完成长时间稳定性验证。部分扩展协议仅经模拟上游验证，无法据此保证所有供应商、模型和 Python 扩展路径的行为一致。依赖这些功能时可继续使用 Python。
