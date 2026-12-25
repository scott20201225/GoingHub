"""Connectivity and account probes. See wb_proxy for runtime composition."""

import ipaddress
import socket
import time
import urllib.error
import urllib.request
import wb_accounts
import wb_go_outbound
import wb_identity


def initialize(runtime):
    global app
    app = runtime
    #: 「测试」默认用哪条模型：最便宜、任何区域都有的那条。
    app.TEST_MODEL_DEFAULT = "deepseek-v4.1-flash"
    #: 一键测试的并发度：每个探针都是一次真实的上游请求，别把池子打成压测。
    app.PROBE_CONCURRENCY = 4
    #: Clash / sing-box / Surge 等本地 DNS 代理的 fake-IP 段（IANA benchmarking）。
    #: 开启 fake-IP 后，域名会先解析到这里，再由本机 TUN / 透明代理按 SNI 转发到真实
    #: 目标——198.18.0.11 本身不是要连的目的地，而是代理的占位地址。Python 的
    #: ipaddress 把 198.18.0.0/15 算作 is_private，不单独放行的话，开了 Clash Verge
    #: 的用户一键测试永远报「解析到非公网地址」，而真实请求其实一切正常。
    app.FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")


def _is_public_addr(text):
    """是不是一个可以直连的公网地址（拒绝环回/私有/链路本地/保留段）。

    fake-IP 段例外：它只存在于本地 DNS 代理里，连接由代理按域名转发。
    """
    try:
        addr = ipaddress.ip_address(str(text).split("%")[0])
    except ValueError:
        return False
    if addr.version == 4 and addr in app.FAKE_IP_NETWORK:
        return True
    return not (addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_reserved or addr.is_multicast or addr.is_unspecified)


def probe_local_network(realm):
    """本机到该区域上游这条路通不通：DNS 解析 + TCP 握手。

    一键测试里最容易被误判的就是这一项：本机一断网，每个账号都会失败，用户看到的
    却是「账号全挂了」，然后越测越乱。先把这条路单独确认掉，再谈账号。

    目标是各区域写死的上游主机（不是用户给的 URL），并且只接受 https、拒绝解析到
    环回/私有段的结果——配置被改坏时宁可报错，也不去连一个不该连的地址。
    """
    url = str(wb_accounts.get_realm_config(realm).get("chat_upstream") or "")
    info = {"realm": realm, "url": url, "host": "", "ip": "", "ok": False,
            "dns_ms": None, "tcp_ms": None, "error": ""}
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        info["error"] = "上游地址必须是 https + 主机名：%s" % url
        return info
    host = parsed.hostname
    port = parsed.port or 443
    info["host"] = host
    t0 = time.time()
    try:
        addrinfos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except Exception as exc:
        info["error"] = "DNS 解析失败：%s" % app.exc_detail(exc)
        return info
    info["dns_ms"] = int((time.time() - t0) * 1000)
    for family, socktype, proto, _canon, sockaddr in addrinfos:
        if not app._is_public_addr(sockaddr[0]):
            info["error"] = "解析到非公网地址 %s，已拒绝连接" % sockaddr[0]
            return info
        info["ip"] = str(sockaddr[0])
        t1 = time.time()
        try:
            with socket.socket(family, socktype, proto) as sock:
                sock.settimeout(5)
                sock.connect(sockaddr)
        except Exception as exc:
            info["error"] = "TCP 连接失败：%s" % app.exc_detail(exc)
            return info
        info["tcp_ms"] = int((time.time() - t1) * 1000)
        info["ok"] = True
        return info
    info["error"] = "没有可用的解析结果"
    return info


def probe_account(account, model=None, timeout=30, _trial_retried=False):
    """给一个账号发一条最小请求，返回一行结果；成功即清掉它的本地惩罚。

    单个「测试」与「一键测试」共用这一份：两边各写一套的话，早晚一边忘了清计数、
    另一边忘了认本机断网——而这两件事正是「明明测了能用，它还熔断」的全部来源。
    """
    logical_model = model or app.TEST_MODEL_DEFAULT
    upstream_model = app.intl_model_alias(logical_model, account.realm)
    row = {"uid": account.uid, "nickname": account.nickname or account.uid[:8],
           "realm": account.realm, "model": logical_model, "ok": False, "elapsed_ms": 0,
           "status": None, "reply": "", "error": "", "network": False}
    chat_url = account.chat_base_url() + app.CHAT_PATH
    test_body = {"model": upstream_model, "messages": [{"role": "user", "content": "hi"}],
                 "stream": False}
    probe_body = app.build_upstream_body(test_body)
    cli_identity = account.is_cli_identity()
    vscode_identity = account.product == wb_identity.PRODUCT_VSCODE
    if cli_identity:
        probe_body = {k: v for k, v in probe_body.items()
                      if k not in wb_identity.CLI_BODY_DROP_FIELDS}
        probe_body["cache_retention"] = wb_identity.CLI_CACHE_RETENTION
    body = app.encode_upstream_body(probe_body)
    if cli_identity or vscode_identity:
        body = wb_identity.gzip_body(body)
    # 与 open_upstream 同一条出站形态：VSCode 身分的 model 请求带 X-Model-ID；
    # CLI / VSCode 官方主 chat 都默认 gzip。
    probe_headers = account.headers(purpose="chat", model=upstream_model)
    if cli_identity or vscode_identity:
        probe_headers["Content-Encoding"] = wb_identity.REQUEST_CONTENT_ENCODING
    req = urllib.request.Request(chat_url, data=body, method="POST",
                                 headers=probe_headers)
    req.wb_exact_headers = list(probe_headers.items())
    t0 = time.time()
    try:
        with wb_go_outbound.urlopen(
                req, kind="probe", timeout=timeout, proxy=account.proxy,
                fallback=lambda: wb_accounts.urlopen(req, timeout=timeout, proxy=account.proxy)) as resp:
            chat_obj = app.aggregate_stream(resp, upstream_model, None)
            row["elapsed_ms"] = int((time.time() - t0) * 1000)
            choices = chat_obj.get("choices") or []
            msg = (choices[0].get("message") or {}) if choices else {}
            reply = (msg.get("content") or msg.get("reasoning_content") or "OK").strip()
            row["reply"] = reply[:77] + "..." if len(reply) > 80 else reply
            # A served request, so it takes the semantic success path. That clears
            # the account-level streak/breaker/degrade counters: a green panel test
            # used to leave soft_streak standing, and the next 429 resumed the
            # ladder from it. Only the tested model's cooldown is dropped here -
            # sibling models keep theirs, and a 402 balance park keeps its own lift
            # path (revive_balance_cooldown on a credits refresh).
            account.note_success(model=upstream_model)
            row["ok"] = True
            return row
    except urllib.error.HTTPError as exc:
        row["elapsed_ms"] = int((time.time() - t0) * 1000)
        try:
            detail = app.read_http_error(exc, 400).decode("utf-8", "replace")
        except Exception:
            detail = str(exc)
        if app.looks_like_local_network(exc):
            row["network"] = True
            row["error"] = "本机网络不可用：%s" % app.exc_detail(exc)
            account.note_error(row["error"], cooldown=0)
            return row
        # The label keeps its 80-char cut; `detail` rides along untouched so the
        # panel can show the whole upstream body on hover.
        row["status"] = exc.code
        # Keep the 401's WWW-Authenticate in the label: APISIX says
        # error="invalid_token" there and serves an HTML body, so a body-only
        # label reads like a proxy page and leaves the account parked in the
        # pool while every dispatch bounces (#435's exemption is not meant to
        # cover a gateway that names the credential as bad).
        row["error"] = wb_accounts.http_error_message(exc, detail, 150)
        if (exc.code == 429 and not _trial_retried
                and account.realm == "intl"
                and app.rate_limit_is_trial_not_activated(detail)):
            act = wb_accounts.activate_intl_trial(account)
            if act.get("activated"):
                app.log("account test: %s trial activated on 429/14017 "
                    "(country=%s trial_claimed=%s), retrying probe"
                    % (account.uid[:8], act.get("country") or "-",
                       bool(act.get("trial_claimed"))), tag="accounts")
                retried = probe_account(account, model=model, timeout=timeout,
                                        _trial_retried=True)
                retried["trialActivated"] = True
                return retried
        if exc.code == 429 and app.rate_limit_is_credit_exhausted(detail):
            account.note_balance_cooled(
                "HTTP 429 (credits exhausted)", detail=detail)
            row["balanceProtected"] = True
            row["fails"] = int(account.fails)
            return row
        if exc.code == 429:
            effective_model = upstream_model or logical_model
            reset_at = app.parse_rate_limit_reset(detail)
            if reset_at is None:
                reset_at = app.parse_retry_after(getattr(exc, "headers", None))
            is_cap = app.rate_limit_is_cap(detail)
            wait = max(1.0, reset_at - time.time()) if reset_at else 60.0
            account.note_error(
                wb_accounts.http_error_message(exc, detail, 80),
                model=effective_model, until=reset_at, cooldown=wait, detail=detail,
            )
            if is_cap or reset_at:
                cap_at = time.time() if is_cap else 0.0
                if is_cap:
                    account.model_cap_marks[effective_model] = cap_at
                app.schedule_window_probe(account, effective_model, reset_at, cap=is_cap,
                                          cap_at=cap_at)
                if reset_at:
                    app.note_limit_event(account, effective_model, reset_at)
                    if is_cap:
                        try:
                            if account.note_model_cap(effective_model, reset_at):
                                app._save_account_caps(account, effective_model, reset_at)
                        except Exception as cap_exc:
                            app.log("account %s: model cap not persisted: %s"
                                % (account.uid[:8], cap_exc))
                row["modelCapped"] = bool(is_cap)
                if reset_at:
                    row["resetAt"] = reset_at
            row["fails"] = int(account.fails)
            return row
        if exc.code == 403 and app.restriction_is_account_level(detail):
            # 测试也认账号级封禁：命中即持久禁用，只有操作者手动启用才解除。
            # 一并记连坐事件：一键测试正好是发现「整池被清扫」的入口。
            account.note_restricted(detail=detail)
            app._persist_restriction(account)
            app.note_account_restriction(account.realm, account.uid)
            row["restricted"] = True
            row["accountBanned"] = True
            row["fails"] = int(account.fails)
            return row
        account.note_error(wb_accounts.http_error_message(exc, detail, 80),
                           cooldown=60, detail=detail)
        row["fails"] = int(account.fails)
        return row
    except Exception as exc:
        row["elapsed_ms"] = int((time.time() - t0) * 1000)
        if wb_accounts.is_tls_verify_error(exc):
            row["error"] = wb_accounts.tls_verify_hint(exc)
            return row
        if app.looks_like_local_network(exc):
            # 断网时上游一个字节都没收到：只报「本机网络不可用」，不给账号记冷却，
            # 否则网络一恢复，池子里全是刚才这轮测试留下的冷却账号。
            row["network"] = True
            row["error"] = "本机网络不可用：%s" % app.exc_detail(exc)
            account.note_error(row["error"], cooldown=0)
            return row
        row["error"] = "%s: %s" % (type(exc).__name__, exc)
        # 测试是诊断动作：失败要看得见（last_error），但不停用账号——真有问题，
        # 真实流量会照常记账；测试顺手把账号关掉才是「越测越乱」。
        account.note_error(str(exc)[:80], cooldown=0)
        row["fails"] = int(account.fails)
        return row
