# 小浣熊每日积分领取工作器

## 范围

提供可测试的领取状态机、可选官方页面适配、面板手动领取入口和定时领取。仅在用户显式配置并开启后运行；默认 `daily_claim_browser=false`。

- `backend/wb_raccoon_claim_worker.py`：领取状态机与单账号锁。
- `backend/wb_raccoon_claim_browser.py`：可选 Playwright 官方页面适配。
- `backend/wb_raccoon_claim_service.py`：依赖注入的进程内服务，无 HTTP 端点。
- `backend/wb_raccoon_claim_live.py`：复用账号网页会话的单账号页面领取。
- `backend/wb_raccoon_claim_agent.py`：按账号串行执行并回读领取状态。
- `backend/wb_raccoon_claim_api.py`：面板异步任务与状态查询。

导入模块不会启动浏览器，也不会访问账号目录。浏览器测试使用本地假站点，不请求真实上游。

## 状态机

| 输入 | 行为 | 输出 |
| --- | --- | --- |
| 已领取或当天 `daily_grant` 已确认 | 不启动领取 | `already_claimed` |
| `claimable`，官方页面无需人工验证 | 页面准备、点击领取、状态回读 | `claimed` |
| 出现官方人机验证 | 停止并交给用户，不自动处理 | `action_required` / `human_required` |
| `1000204` | 已领取 | `already_claimed` |
| `1000205` 或结果未确认 | 只读核验，绝不重复提交 | `processing` / `unknown` |
| `1000203` / `1000207` | 重新准备一次，仍失败则停止 | `not_eligible` |
| 风控冷却 / 登录失效 | 不启动领取 | `cooldown` / `auth_required` |
| 同账号重复启动 | 拒绝并发 | `busy` |

只点击官方“领取积分”按钮，由页面自身执行 prepare、验证和提交。不包含自动滑块、打码、验证码参数转发或自动化特征隐藏。

## 启用条件

此功能需要用户自行准备：

1. Python Playwright；
2. 可执行的 Chromium；
3. 官方网页登录会话所需的账号凭据；
4. 图形环境（如使用有头浏览器）。

Docker、NAS、OpenWrt 和便携运行时不预装这些依赖，因此自动领取默认关闭。探测功能不受影响。

通过环境变量或启动参数指定实际部署路径：

- `WB_ACCOUNTS_DIR`：账号目录；
- `WB_RACCOON_CLAIM_PYTHON`：安装了 Playwright 的 Python 解释器；
- `WB_RACCOON_BROWSER`：Chromium 可执行文件。

以上路径不会硬编码到仓库。调度器沿用部署中的 `schedule.checkin` 时段；面板手动入口为 `POST /raccoon/accounts/daily-claim`，使用 `mode=status` 查询异步任务。

## 手动执行

在应用源码目录运行：

```bash
python -u backend/wb_raccoon_claim_live.py <uid> \
  --accounts-dir /path/to/accounts \
  --headed \
  --executable /path/to/chromium \
  --profile /path/to/browser-profile \
  --output /path/to/claim-result.json
```

仅用于自有账号。网页凭据不通过 HTTP 接口传递；不保存手机号或密码。验证码和结果未知时不重复提交。官方验证通过率不在本工作器的保证范围内。

## 运行测试

```bash
python tests/_test_raccoon_claim_worker.py
python tests/_test_raccoon_claim_agent.py
WB_TEST_BROWSER_EXECUTABLE=/path/to/chromium \
  python tests/_test_raccoon_claim_browser.py
```

浏览器测试仅访问测试启动的 `127.0.0.1` 假站点；缺少 Playwright 或 `WB_TEST_BROWSER_EXECUTABLE` 时跳过。生产接入使用跨平台 UID 文件锁，成功后回读领取状态和余额；失败必须保留失败结果，不得记为已到账。
