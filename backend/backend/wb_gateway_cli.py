"""CLI arguments, startup probes and diagnostics. See wb_proxy for runtime composition."""

import argparse
import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
import wb_accounts
import wb_identity
import wb_pricing
import wb_settings


def initialize(runtime):
    global app
    app = runtime



def _parse_cli_args():
    ap = argparse.ArgumentParser(description="WorkBuddy (workbuddy.ai) -> OpenAI-compatible proxy")
    ap.add_argument("--info", help="path to the WorkBuddy *.info credential file")
    ap.add_argument("--host", default=os.environ.get("HOST") or "127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT") or "8788"))
    ap.add_argument("--lan", action="store_true",
                    help="listen on every interface so other devices on the LAN can "
                         "reach it (implies --host 0.0.0.0 and forces an api key)")
    ap.add_argument("--api-key", default=os.environ.get("API_KEY") or os.environ.get("WB_PROXY_KEY") or None,
                    help="require this bearer token on /v1/* (optional)")
    ap.add_argument("--system-prompt", default=app.DEFAULT_SYSTEM_PROMPT,
                    help="system message injected when the request has none (required upstream)")
    ap.add_argument("--user-agent", default=None,
                    help="override the upstream User-Agent (default: mirror the official "
                         "WorkBuddy AI client)")
    ap.add_argument("--usage-dir", default=None,
                    help="where to store usage.jsonl (default: ./usage)")
    ap.add_argument("--accounts-dir", default=os.environ.get("ACCOUNTS_DIR") or None,
                    help="where the per-account credential files live (default: ./accounts)")
    ap.add_argument("--import-desktop", action="store_true",
                    help="import the desktop app credential as an account, then exit")
    ap.add_argument("--panel-password", default=None,
                    help="set the web panel password on startup (default: admin)")
    ap.add_argument("--probe-only", action="store_true",
                    help="only check whether a proxy already listens on the port and "
                         "print what the launcher should say, then exit "
                         "(0 = one is running, 3 = the port is free)")
    ap.add_argument("--gateway-engine", choices=("python", "go"), default=None,
                    help="data-plane engine override: python (default) or go")
    ap.add_argument("--gateway-native-routes", default=None,
                    help="comma-separated Go native routes (chat,responses,messages)")
    args = ap.parse_args()
    return args


class _SilentListener(Exception):
    """A port that accepts TCP connections but never answers HTTP.

    A stuck instance holds the port exactly like a healthy one: the kernel
    completes the handshake (the listen backlog) but no thread ever writes a
    reply. Reading that timeout as "nothing here, the port is free" let the
    launcher start yet another copy on top of it, and on Windows -
    SO_REUSEADDR - both sockets then keep LISTENING while the kernel hands
    every new connection to the stuck one. The dashboard and the log viewer
    just hang.
    """


def _probe_health(host, port, timeout=2.0):
    """GET /health and return its JSON, or None when nothing answers HTTP.

    Raises _SilentListener when the port accepts the connection but says
    nothing (see above). Plain sockets, not urllib: a loopback probe must not
    be routed through a proxy set in the environment.
    """
    try:
        conn = socket.create_connection((host, port), timeout=timeout)
    except OSError:
        return None  # nothing listening - let the bind below decide
    raw = b""
    try:
        conn.settimeout(timeout)
        conn.sendall(("GET /health HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n"
                      "Connection: close\r\n\r\n" % port).encode("ascii"))
        while True:
            try:
                chunk = conn.recv(65536)
            except (socket.timeout, TimeoutError):
                if not raw:
                    raise app._SilentListener()
                break
            if not chunk:
                break
            raw += chunk
            if len(raw) > 1 << 20:
                break
    except app._SilentListener:
        raise
    except OSError:
        # The successful TCP connection proves something owns the port.
        return {"service": "an unknown TCP service"}
    finally:
        try:
            conn.close()
        except OSError:
            pass
    if not raw:
        raise app._SilentListener()  # accepted, then hung up without a word
    if b" 200 " not in raw.split(b"\r\n", 1)[0]:
        return {"service": "an unknown HTTP service"}
    body = raw.partition(b"\r\n\r\n")[2]
    try:
        result = json.loads(body.decode("utf-8"))
        return result if isinstance(result, dict) else {"service": "an unknown HTTP service"}
    except (UnicodeDecodeError, ValueError):
        return {"service": "an unknown HTTP service"}


def _probe_running_instance(args):
    # Refuse to start a second copy. On Windows SO_REUSEADDR lets two sockets
    # bind the same port, which silently splits incoming connections between
    # them - confusing and hard to diagnose.
    host = args.host if args.host != "0.0.0.0" else "127.0.0.1"
    try:
        existing = app._probe_health(host, args.port)
    except app._SilentListener:
        print()
        print(f"  [ERROR] port {args.port} accepts connections but answers nothing:")
        print("          a stuck wb-proxy (or another silent program) is holding it.")
        print("          wb-proxy itself did NOT start - a second copy would only")
        print("          split the port and leave every request hanging.")
        print()
        print("  Fix: stop whatever holds the port, then start again.")
        print("          %s   (shows the PID)" % app.port_owner_hint(args.port))
        print("          %s   (restart the proxy)"
              % app.restart_hint())
        print()
        raise SystemExit(1)
    if isinstance(existing, dict):
        # Autonomous Go reports its engine and panel instead of the Python
        # account pool. A generic HTTP 200 or the migration page is not enough.
        go = (existing.get("engine") == "go" and existing.get("autonomous") is True
              and existing.get("ok") is True and isinstance(existing.get("panel"), bool))
        foreign = existing.get("service") or ("accounts" not in existing and not go)
        if foreign:
            who = existing.get("service") or "an unknown HTTP service"
            print()
            print(f"  [ERROR] port {args.port} is already taken by another program: {who}")
            print("          wb-proxy itself is NOT running - nothing was started.")
            print()
            print("  Fix: start wb-proxy on a different port, e.g.")
            print("          %s" % app.launcher_hint(args.port + 1))
            print(f"          python3 wb_proxy.py --port {args.port + 1}")
            print()
            print("  Check who owns the port:  %s" % app.port_owner_hint(args.port))
            print()
            raise SystemExit(1)
        print()
        print(f"  [已有一个反代在 {args.port} 端口运行，无需重复启动]")
        if not go:
            print(f"  账号: {existing.get('uid', '?')} @ {existing.get('domain', '?')}")
        print(f"  看板: http://127.0.0.1:{args.port}/")
        print()
        print("  如果要重启: 先把原来那个窗口关掉（或结束 python 进程），再运行本程序。")
        print()
        # Return True so main() stops here. A bare return gives None, which
        # main() reads as "no running copy" and it would carry on to bind the
        # port that is already taken.
        return True
    return False


def _report_first_run(args):
    if args.info:
        account = app.POOL.import_desktop_credential(args.info, source="file")
        app.log("imported account %s from %s" % (account.uid[:8], args.info))
    first_run = not app.POOL.accounts
    if first_run:
        # Never adopt the desktop client's login silently: just report what is
        # available and let the user import it from the dashboard.
        detected = app.desktop_credential_scan()
        usable = [d for d in detected if d.get("valid")]
        if usable:
            app.log("no accounts yet - detected %d desktop credential(s), NOT importing" % len(usable))
            for d in usable:
                app.log("  available: %s  %s  %s" % (
                    (d.get("uid") or "?")[:8], d.get("nickname") or "(no name)",
                    d.get("realmName") or d.get("realm")))
            app.log("open the dashboard and click [Scan desktop app] to import")
        else:
            app.log("no accounts yet - no desktop credentials found on this machine")
    if first_run and not app.POOL.accounts:
        # Do NOT exit here: the dashboard has to stay reachable so a new
        # account can be added through the browser login flow.
        app.log("still no accounts - starting anyway so you can log in via the dashboard")
    if args.import_desktop:
        for account in app.POOL.accounts:
            # 控制台也是「显示」：真机核验时会直接看这条输出。
            # 用文本级掩码而非值级，覆盖「老王(13812345678)」这类昵称内嵌号码的形态，
            # 与 log() 的 stderr 出口、_redact_account_names 的 nickname 规则保持一致。
            print("  %s  %s  %s" % (account.uid[:8], app._mask_text(account.nickname), account.domain))
        return


def _lan_key_hint(api_key_generated):
    """Describe where to find the active key without putting it in console logs."""
    if not app.auth_required():
        return "API key authentication is disabled."
    # A panel override or a revoked key set can supersede even a freshly
    # generated launcher key. Use the request path's decision before directing
    # users to a credential that may no longer work.
    key = app.API_KEY or ""
    if not key or app.configured_keys() or not key.isascii() or not app.identify_key(key):
        return "Manage API keys in the dashboard."
    if wb_settings.load(app.ACCOUNTS_DIR).get("launcher_key") == key:
        return "Read launcher_key locally in %s." % wb_settings.settings_path(app.ACCOUNTS_DIR)
    if api_key_generated:
        return "The temporary key was not saved. Repair settings.json and restart."
    return "Use the key supplied via --api-key, API_KEY or WB_PROXY_KEY."


def _log_startup_summary(args, api_key_generated):
    rep = app.current_account()
    texts, medias = app._ensure_pools()
    text_total = len(texts.accounts()) if texts else 0
    media_total = len(medias.accounts()) if medias else 0
    text_ready = texts.count_ready() if texts else 0
    media_ready = medias.count_ready() if medias else 0
    app.log("accounts   : %d total (文本号池 %d/%d, 媒体号池 %d/%d)"
        % (len(app.POOL.accounts), text_ready, text_total,
           media_ready, media_total))
    for account in app.POOL.accounts:
        app.log("  - %s  %s  %s  %s" % (account.uid[:8], account.nickname or "(no name)",
                                    account.domain, wb_accounts._human_delta(
                                        (account.expires_at or 0) - time.time()) or "?"))
    app.log("store      : %s" % app.ACCOUNTS_DIR)
    app.log(f"credential : {rep.path if rep else chr(45)}")
    if os.path.exists(app.PRODUCT_CONFIG_CACHE):
        app.log(f"catalog    : {app.PRODUCT_CONFIG_CACHE}")
    else:
        app.log("catalog    : app cache not found - will use the model API instead")
    app.log(f"account    : {rep.uid if rep else chr(45)} @ {rep.domain if rep else chr(45)}")
    app.log(f"issuer     : {wb_accounts.jwt_issuer(rep.access_token) if rep else chr(45)}")
    app.log("realm      : %s (%s)" % (
        app.CURRENT_REALM,
        "www.workbuddy.ai" if app.CURRENT_REALM == "intl"
        else urllib.parse.urlsplit(wb_identity.CN_CHAT_BASE).netloc))
    if wb_identity.CN_CHAT_BASE != wb_identity.CN_CHAT_BASE_DEFAULT:
        app.log("cn upstream: %s (WB_CN_CHAT_UPSTREAM)" % wb_identity.CN_CHAT_BASE)
    elif wb_identity.CN_CHAT_BASE_IGNORED:
        app.log("cn upstream: ignored WB_CN_CHAT_UPSTREAM=%r (not an http(s) URL), using %s" % (
            wb_identity.CN_CHAT_BASE_IGNORED, wb_identity.CN_CHAT_BASE_DEFAULT))
    app.log("user-agent : %s" % wb_accounts.USER_AGENT)
    if args.host == "0.0.0.0":
        ips = app.local_ip_addresses() or ["<this-pc-ip>"]
        print()
        print("  " + "=" * 62)
        print("  LAN MODE - reachable from other devices")
        print()
        for ip in ips:
            print("    API       : http://%s:%s/v1" % (ip, args.port))
            print("    Dashboard : http://%s:%s/" % (ip, args.port))
        print()
        print("    " + _lan_key_hint(api_key_generated))
        print()
        if app.IS_WINDOWS:
            print("    If nothing can connect, allow python through the")
            print("    firewall: run allow-firewall.bat once as administrator.")
        elif sys.platform == "darwin":
            print("    If other devices cannot connect, allow incoming")
            print("    connections for Python (macOS asks automatically the")
            print("    first time it listens; on macOS 15+ also allow Local")
            print("    Network access for your terminal). Helper script:")
            print("    ./allow-firewall.command")
        else:
            print("    If other devices cannot connect, open the port in")
            print("    your firewall (ufw / firewalld) for the LAN subnet.")
        print("  " + "=" * 62)
        print()
        sys.stdout.flush()
    if not app.POOL.accounts:
        print()
        print("  " + "=" * 62)
        print("  NO ACCOUNTS YET")
        print()
        print("  Open the dashboard and click [Login new account]:")
        print("      http://127.0.0.1:%s/" % args.port)
        print()
        print("  The browser flow adds the account automatically.")
        print("  This window must stay open.")
        print("  " + "=" * 62)
        print()
        sys.stdout.flush()


def _usage_warmup_enabled():
    """Whether background startup cache warmup is enabled (default on)."""
    return os.environ.get("WB_USAGE_WARMUP", "1").strip().lower() not in (
        "0", "false", "no", "off")


def _run_usage_warmup():
    """Prewarm pricing tables, recent index/cache, and summary stats asynchronously."""
    def _recent_max_rows():
        try:
            return wb_settings.usage_config(app.ACCOUNTS_DIR)["recent_max_rows"]
        except Exception:
            return None

    steps = (
        wb_pricing.load_policies,
        wb_pricing.load_timeline,
        lambda: app.fetch_models("intl"),
        lambda: app._recent_cached_entry(
            (20, app.CURRENT_REALM, 1, None, None, None, None, _recent_max_rows())),
        lambda: app._recent_cached_entry(
            (12, "all", 1, None, None, None, None, _recent_max_rows())),
        lambda: app.usage_snapshot(realm=app.CURRENT_REALM),
        lambda: app.perf_stats(realm=app.CURRENT_REALM),
        lambda: app.usage_timeseries(realm=app.CURRENT_REALM, range="today"),
    )
    for fn in steps:
        try:
            fn()
        except Exception:
            pass


def _start_usage_warmup():
    """Spawn a daemon thread to prewarm panel usage caches after socket bind."""
    if not app._usage_warmup_enabled():
        return None
    thread = threading.Thread(target=app._run_usage_warmup, name="usage-warmup", daemon=True)
    try:
        thread.start()
        return thread
    except Exception:
        return None
