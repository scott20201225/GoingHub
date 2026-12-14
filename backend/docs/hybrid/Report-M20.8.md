# M20.8 升级指南

适用于从 v2.6.1 迁移到 Go 分支的用户。本地包沿用 2.6.1 内部版本号，不会自动出现在稳定版更新列表中。首次跨版本升级前，建议额外保存旧程序和完整数据副本。升级期间只允许一个实例写入同一份数据。

## Windows 原地覆盖

1. 在旧面板关闭网关，等待进程退出。保留原目录。
2. 打开完整 ZIP，找到里面的 wb-proxy 文件夹。把它解压到**旧 wb-proxy 的上一级**，选择合并同名文件夹并替换程序文件。检查原有 accounts 和 usage 仍与 wb_proxy.py 同级。不要删除旧目录，也不要解压成 wb-proxy/wb-proxy。若安装目录已改名，请将包内 wb-proxy 的内容覆盖到实际程序目录。
3. 继续使用原来的 start-wb-proxy.bat、局域网版或对应的可见窗口脚本。保留原端口参数。也可运行 start-go-panel.bat。登录原面板并核对数据。

完整包不含用户的 accounts、usage、subbridge-data 或 updates。手动覆盖会替换同名程序文件，不能自动恢复被覆盖的旧程序和本地代码修改。解压提示文件被占用时请先停止旧进程，重新完整解压后再启动。

## 面板在线更新

便携版在设置中检查更新，发现更高的稳定版本后点击“安装更新”。更新器下载 ZIP 及 SHA256SUMS，核对 SHA-256 和清单，备份程序，停服后生成并验证账号、用量和订阅桥快照，再安装并检查实际运行版本。安装或启动失败时尝试恢复程序文件。数据备份保存在 accounts/.wb-data-backup/upgrade/ 下，含凭据，切勿公开。请预留下载包、解压目录、程序及数据备份所需空间。

首次从 v2.6.1 在线安装由旧版更新器执行，仍遵循旧版备份和重启逻辑。新启动脚本会在转换前创建并验证数据备份。更新源需要提供更高版本的正式兼容包和校验文件。预发布、同版本或未发布的本地包请用 Windows 原地覆盖。Docker 请按下节更新镜像。

## Docker 保留原卷

在原 Compose 项目目录操作。保留原项目名、端口、密钥、挂载和已有订阅桥卷。先检查 `docker inspect wb-proxy --format '{{json .Mounts}}'`，确认 /app/accounts、/app/usage 和使用中的 /app/subbridge-data 指向原数据。不要清除卷或改成空目录。使用旧 Compose 时可直接把 image 改为已发布的目标镜像；本版 Compose 也支持用 .env 的 WB_IMAGE 指定。未发布时 latest 不会自动包含本地修改。

使用已发布镜像时运行

```sh
docker compose pull wb-proxy
docker compose up -d wb-proxy
```

如使用本次源码包，在解压后的源码目录构建

```sh
docker build -t wb-hub:m20.8-local .
```

然后回到原 Compose 项目，把服务的 image 设为 wb-hub:m20.8-local，执行 `docker compose up -d --pull never wb-proxy`。沿用镜像默认命令，移除覆盖默认启动器的 command 或 entrypoint。需要向导时勿强制设置 WB_GATEWAY_ENGINE。大数据量转换时请勿重建容器。

## 登录与回退

首次加载旧版数据时先运行 Python。选择“转换并启用 Go”或“启用 Go”后会先等待在途请求结束，再次备份、按需转换并核对数据。切换时短暂断线属正常现象。恢复后重新登录，核对内核、账号、请求、Token 和积分。选择稍后或保留 Python 后，可以从设置的网关内核页重新打开向导。已启用 Go、明确选定内核及新装实例跳过首次提示。

如只需退回 Python，请在网关内核页切换，继续使用当前账本。程序回退不会自动覆盖更新后的数据。若升级未通过校验，保存错误信息和所有备份，先检查磁盘、目录权限及账本状态。参阅 [M20.7 向导说明](Report-M20.7.md)。
