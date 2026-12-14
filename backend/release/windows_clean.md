# Windows x64 整理版

这个可选的分发包保留原版网关、面板和更新清单。根目录仅包含：

- `WorkBuddy2API.exe` 启动程序，默认监听本机 8788。自定义端口可运行 `.\WorkBuddy2API.exe --port 8799`。
- `data/` 用户数据。全新启动后账号与配置在 `data/accounts/`，用量在 `data/usage/`。
- `internal/` 完整的原版程序、Python 运行时、Go 网关、更新清单及文档。不要单独启动里面的脚本。

## 从旧包迁移

1. 关闭旧服务，备份整个旧目录。将整理版解压到新目录，直接覆盖旧目录不会清除旧的散落文件。
2. 从旧版 `wb-proxy/` 把同一份安装的 `accounts/`、`usage/` 和已有的 `subbridge-data/`、`media/`、`catalog/` 完整复制到新目录的 `data/` 下。不要只复制 SQLite 主文件。旧数据使用自定义路径时请继续使用原来的路径配置。
3. 双击外层 EXE，使用原密码登录，核对账号、用量和内核。如需切换 Go，请按面板向导操作。确认前保留旧目录。切勿让两个实例共写同一份数据。

兼容旧数据直接放在 EXE 同级的布局。启动器不会自动搬移或合并数据。检测到多个位置存在数据目录时会停止，先备份各份再确认要使用哪一份。现有的环境变量和命令行参数优先。程序内更新沿用原版更新器，只更新内层程序。外层启动器如有变更需单独替换。

## 构建与校验

从 GitHub 发布页下载 `WorkBuddy2API-windows-x64-v<版本>.zip`，用同页的 `SHA256SUMS` 核对。面板在线更新仍使用标准包。

本地构建时，使用已核对来源的标准 ZIP 和对应 SHA256SUMS，从 `gateway/cmd/wb-portable` 构建启动器。输出路径须与标准 ZIP 分开。

```powershell
python -X utf8 release/windows_clean.py $source --sha256 $sha256 --out $clean
python -X utf8 release/check_windows_clean.py $source $clean
```

需要 Go 和 Python。第二条命令检查内层所有文件与原包逐字节一致，并在 Windows 验证中文路径、只读预检和数据目录冲突。
