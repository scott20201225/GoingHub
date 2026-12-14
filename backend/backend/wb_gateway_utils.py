"""Deployment and client utilities. See wb_proxy for runtime composition."""

import os
import sys
import wb_settings
import wb_time


def initialize(runtime):
    global app
    app = runtime
    # ---- 一键配置客户端（wb_agents）的可用性判定（issue #246）----
    # 这个功能写的是「网关进程所在机器」的客户端配置，所以只有在浏览器和网关
    # 同一台机器上打开看板时才成立。服务端 / Docker / OpenWrt 部署下看板都是
    # 远程打开的，改了也到不了用户自己的电脑，还会白白付出探测与常驻的开销。
    # 因此 wb_agents 改成懒加载：只有下面这道闸门放行、路由真的命中才 import。
    app._AGENTS_MODULE = None
    app._SERVER_DEPLOYMENT = None
    # 会把模型清单写进自身配置的客户端（wb_agents 里 OpenCode / DSH / Crush /
    # ZCode 的 apply 都读 ctx["models"]）：空清单会生成一个没有任何模型的
    # provider，所以空勾选要在入口拒绝。Claude Code / Codex 不读 models，空清单
    # 对它们无害，不拦。
    app.MODEL_EMBEDDING_CLIENTS = frozenset({"opencode", "dsh", "crush", "zcode"})
    app.CURRENT_REALM = os.environ.get("WB_PROXY_DEFAULT_REALM", "intl")
    # glm-5.3-flash was listed as cn-only, but the international exit serves it:
    # an official intl account posting to www.workbuddy.ai gets HTTP 200, and the
    # intl desktop client ships it in its own model list. Only deepseek-v4-pro
    # still answers "service info not found" there.
    # Models that exist on one side only. Everything else (deepseek-v4.1-flash,
    # hy3, glm-5.3 ...) is served by both exits, so it must not be treated as a
    # conflict.
    app.INTL_EXCLUSIVE_PREFIXES = ("gpt-", "gemini-")
    app.CN_EXCLUSIVE_PREFIXES = ("deepseek-v4-pro",)
    app.INTL_EXCLUSIVE = {
        "gpt-6-astra", "gpt-6.1-sol", "gpt-6-sol", "gpt-6-luna",
        "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna",
        "gemini-3.8-flash", "gemini-3.5-flash",
        "grok-4.7",
    }
    app.CN_EXCLUSIVE = {
        "deepseek-v4-pro", "glm-5.1", "glm-5v-turbo",
        "kimi-k3-1", "kimi-k2.7", "minimax-m3",
        "hy3-x", "hy4-preview-dev", "hy4-preview-x",
    }


def configure_timezone(enabled=None):
    """Apply the statistics-timezone switch to every formatted time.

    `enabled` defaults to the persisted setting, so this doubles as the startup
    call and as the panel's post-save hook. Flipping the switch re-bases day and
    hour buckets, so the day-key memo keyed off the host tz name (which never
    changes here, since wb_time does not call tzset) is dropped explicitly.
    """
    if enabled is None:
        enabled = wb_settings.stats_tz_beijing(app.ACCOUNTS_DIR)
    wb_time.set_enabled(enabled)
    app._row_day_memo_clear()
    return wb_time.enabled()


def server_deployment_form():
    """进程是否明显跑在服务端形态（容器 / OpenWrt）。

    只认环境标记；「看板是不是本机打开的」由 agents_client_allowed 按请求
    来源地址判断。结果缓存——进程活着期间答案不会变。
    """
    if app._SERVER_DEPLOYMENT is None:
        blocked = False
        try:
            if os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv"):
                blocked = True
            elif os.path.exists("/proc/1/cgroup"):
                with open("/proc/1/cgroup", encoding="utf-8", errors="replace") as fh:
                    cgroup = fh.read().lower()
                blocked = any(m in cgroup for m in ("docker", "containerd", "kubepods"))
        except Exception:
            blocked = False
        if not blocked:
            try:
                if os.path.exists("/etc/openwrt_release"):
                    blocked = True
                elif os.path.exists("/etc/os-release"):
                    with open("/etc/os-release", encoding="utf-8", errors="replace") as fh:
                        blocked = "id=openwrt" in fh.read().lower()
            except Exception:
                blocked = False
        app._SERVER_DEPLOYMENT = blocked
    return app._SERVER_DEPLOYMENT


def agents_client_allowed(client_address):
    """这个来源地址能不能用一键配置：只认回环。

    非回环说明看板是远程打开的（手机、另一台电脑、容器端口映射），此时
    apply 改的是容器 / 服务器里的配置目录，需求不成立，直接按不可用处理。
    """
    if app.server_deployment_form():
        return False
    try:
        addr = str(client_address[0])
    except Exception:
        return False
    return addr in ("127.0.0.1", "::1", "::ffff:127.0.0.1")


def enrich_agent_models(models, specs):
    """把只有 id 的模型条目补上网关自己的目录规格。

    看板送过来的是一串模型 id，而 DSH / Crush 这类客户端要把规格写进自己的
    配置（上下文窗口、输出上限、思考档位）才会生成对应控件——只写 id 时它们
    只能吃自己的内置默认值，档位选择器根本不会出现。`specs` 是
    {"模型 id": 规格}；条目里显式带来的字段优先（空值不算显式）。
    """
    if not specs:
        return models
    out = []
    for item in models or []:
        spec = specs.get(str((item or {}).get("id")))
        if not spec:
            out.append(item)
            continue
        merged = dict(spec)
        merged.update({k: v for k, v in item.items() if v not in (None, "")})
        out.append(merged)
    return out


def launcher_hint(port):
    """Platform-appropriate launcher command for starting on another port."""
    if app.IS_WINDOWS:
        return "start-wb-proxy.bat %d" % port
    return "./start-wb-proxy.sh %d" % port


def port_owner_hint(port):
    """Command that lists the process holding a local TCP port."""
    if app.IS_WINDOWS:
        return "netstat -ano | findstr :%d" % port
    return "lsof -nP -iTCP:%d -sTCP:LISTEN" % port


def restart_hint():
    """Launcher that stops every running copy first."""
    return "restart-wb-proxy.bat" if app.IS_WINDOWS else "./restart-wb-proxy.sh"


def detect_model_realm(model_id):
    if not model_id:
        return app.CURRENT_REALM
    m = str(model_id).lower()
    intl_only = {
        "gpt-6-astra", "gpt-6.1-sol", "gpt-6-sol", "gpt-6-luna",
        "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna",
        "gemini-3.8-flash", "gemini-3.5-flash",
        "grok-4.7"
    }
    if m in intl_only or any(m.startswith(p) for p in ("gpt-", "gemini-")):
        return "intl"
    cn_only = {
        "deepseek-v4-pro", "minimax-m3", "minimax-m2.7", "minimax-m2.5",
        "glm-5.1", "glm-5.0-turbo", "glm-4.6v",
        "kimi-k3-1", "kimi-k2.7", "kimi-k2-thinking",
        "hy3-x", "hy4-preview-dev", "hy4-preview-x"
    }
    if m in cn_only or any(m.startswith(p) for p in ("minimax-", "deepseek-v4-pro")):
        return "cn"
    return app.CURRENT_REALM


def exclusive_realm(model_id):
    """"intl"/"cn" when only that exit serves the model, else ""."""
    if not model_id:
        return ""
    m = str(model_id).lower()
    if m in app.INTL_EXCLUSIVE or m.startswith(app.INTL_EXCLUSIVE_PREFIXES):
        return "intl"
    if m in app.CN_EXCLUSIVE or m.startswith(app.CN_EXCLUSIVE_PREFIXES):
        return "cn"
    return ""


def install_console_close_handler():
    """Release the port when the console window is closed by the user.
    Windows does not kill child processes when a console window closes, so
    the proxy (started by the .bat as a child of cmd.exe) would survive and
    keep the port bound - the next launch then wrongly reports "another
    proxy is already running".
    Closing the window raises CTRL_CLOSE_EVENT in every process attached to
    that console, which is exactly the signal we want. Registering a handler
    for it is event-driven, so unlike polling a parent pid there is no
    chance of a false positive. Harmless when started without a console.
    """
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        PHANDLER_ROUTINE = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
        CTRL_CLOSE_EVENT = 2
        CTRL_LOGOFF_EVENT = 5
        CTRL_SHUTDOWN_EVENT = 6
        def _handler(event):
            if event in (CTRL_CLOSE_EVENT, CTRL_LOGOFF_EVENT, CTRL_SHUTDOWN_EVENT):
                try:
                    sys.stdout.flush()
                except Exception:
                    pass
                try:
                    app.flush_log_channel(0.5)   # 已入队的行尽力落盘，卡住也不拖延退出
                except Exception:
                    pass
                os._exit(0)
            return False
        handler = PHANDLER_ROUTINE(_handler)   # keep the callback referenced
        if not ctypes.windll.kernel32.SetConsoleCtrlHandler(handler, True):
            return None
        return handler
    except Exception:
        return None
