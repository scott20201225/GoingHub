"""Redaction, log routing and buffered log storage. See wb_proxy for runtime composition."""

import atexit
import queue
import sys
import threading
import time
import wb_settings
import wb_time
import wb_upstream_pool
import wb_webtools


def initialize(runtime):
    global app
    app = runtime
    # 日志级别与模块的自动归类。调用点显式传了 level/tag 就用传的，没传才按内容猜。
    #
    # 级别：早先只认英文关键字，而本仓大量日志是中文——定价侧的「抓取失败，继续用
    # 上一版价格」「首次抓取异常」全被判成 INFO，看板上按 ERROR 筛选根本看不到它们。
    # 中文关键字补上后这些才落到正确的级别。英文侧同样收紧了几个明显的漏网（"fail"
    # 只认 "failed"，"fail:" 这种短标签一直没被认出来）。
    app._LOG_ERROR_HINTS = (
        "error", "exception", "failed", "fail:", "reject", "traceback", "errno", "fatal",
        "11-128", "11101", "11140",
        "失败", "异常", "错误", "拒绝", "不可用", "无效",
    )
    app._LOG_WARN_HINTS = (
        "warn", "warning", "retry", "timeout", "throttl",
        "重试", "超时", "告警", "警告", "降级", "限流",
    )
    # 模块：顺序即优先级，越靠前越先判定。新增的 pricing / egress / upstream /
    # update / usage / webtools 都是从原先那个大杂烩 "system" 里拆出来的——这些
    # 模块本来就在打日志，只是推断规则不认识它们的词，于是一律归到 system，事后
    # 想按模块看某一类问题时筛不出来。原有类别（chat/scheduler/tasks/accounts/
    # catalog/auth/settings）的相对顺序保持不变，避免改变既有日志的归类。
    app._LOG_TAG_HINTS = (
        ("chat", ("chat:", "chat head:", "chat done", "request error", "/v1/chat",
                  "/chat/completions", "responses")),
        ("scheduler", ("scheduler", "调度器")),
        ("tasks", ("task", "任务", "打卡", "签到", "猫猫", "travel", "growth")),
        ("accounts", ("account", "账号", "pool", "imported")),
        ("pricing", ("pricing", "定价", "取价", "价格", "price", "抓取")),
        ("egress", ("egress", "出口", "槽位", "proxy slot", "mihomo")),
        ("upstream", ("upstream", "上游")),
        ("webtools", ("webtool", "web tool", "本地网络工具")),
        ("catalog", ("model", "catalog", "模型")),
        ("auth", ("auth", "token", "oauth")),
        ("settings", ("settings", "设置")),
        ("update", ("更新", "release")),
        ("usage", ("usage", "用量")),
        ("agents", ("agents", "智能体")),
    )
    # 可选的 SQLite 落库（默认关闭）。None = 还没初始化（模块 import 期），启动时按
    # settings 建好，之后由面板开关驱动 wb_logstore.LogStore.configure()。关闭时它
    # 要么是 None、要么 enabled=False，整条日志路径与上游一字不差：只写内存环形
    # 缓冲，不建库、不落盘。
    app.LOG_STORE = None
    # ---------------------------------------------------------------------------
    # stderr 日志通道：请求线程只入队，真正的 stderr 写入交给唯一的后台线程。
    #
    # #489 处理的是「写 stderr 会抛异常」（启动终端被回收 → OSError）。还有一种形态它
    # 盖不住：stderr 接到「有人建、没人读」的管道时，写满约 64KB 后 write() 会**永久
    # 阻塞且不抛异常**，try/except 拦不住。而 send_response() 会先调 log_request()，
    # 于是所有不在 log_message 静默白名单里的端点一起停摆，/health /realm /panel/status
    # 却照常 200 —— 外部看起来「服务健在、只有面板坏了」，实际请求线程全停在 log()。
    #
    # Request threads only enqueue; a single daemon thread owns stderr. If that write ever
    # blocks, only the writer parks: requests keep flowing and the queue drops lines (with a
    # counter surfaced through the panel log buffer) instead of wedging every endpoint.
    # ---------------------------------------------------------------------------
    app._LOG_QUEUE_MAX = 2000
    app._LOG_QUEUE = queue.Queue(maxsize=app._LOG_QUEUE_MAX)
    app._LOG_WRITER = None
    app._LOG_WRITER_LOCK = threading.Lock()
    app._LOG_DROPPED = 0
    app._LOG_STREAM_CLOSED = False
    app._LOG_SHUTTING_DOWN = False
    app._LOG_ATEXIT_REGISTERED = False
    # 本地网路工具的多引擎轮换、冷却与失败分类写进看板日志（tag=webtools）
    wb_webtools.set_logger(app.log)
    wb_upstream_pool.set_tls_logger(app.log)


def _mask_phone(value):
    """整个值就是手机号时掩码成 138****1234；其余（含非字符串）原样返回。

    幂等：掩码结果不再是 11 位纯数字，重复调用不会二次掩码。
    """
    if not isinstance(value, str):
        return value
    s = value.strip()
    if not app._PHONE_EXACT.match(s):
        return value
    return "%s****%s" % (s[:3], s[-4:])


def _mask_text(text):
    """把一段文本中出现的手机号就地掩码（日志、服务端先拼好的摘要串）。

    容忍 3-4-4 分组间的常见分隔符（138-1234-5678 / 138 1234 5678 / 138.1234.5678 /
    138·1234·5678），输出统一为 138****5678，故幂等。
    """
    if not isinstance(text, str) or not app._PHONE_IN_TEXT.search(text):
        return text
    return app._PHONE_IN_TEXT.sub(lambda m: m.group(1) + "****" + m.group(3), text)


def _redact_account_names(obj):
    """递归脱敏账号名，**copy-on-write**：无命中时原对象原样返回（同一引用）。

    两条规则：
      * 键名恰为 "nickname" → 先 _mask_phone（值级，严格），不中再 _mask_text
        （覆盖「老王(13812345678)」这种昵称里嵌号码的形态）
      * 其余字符串值        → _mask_text —— 覆盖服务端**先拼成字符串再返回**的
        logs / msg 通道（昵称根本不在 nickname 键里），这是首轮方案漏掉的那一类

    绝不原地改：这些载荷里有的是直接返回共享 TTL 缓存对象（remaining_usage()、
    usage_snapshot() 都返回缓存本体），原地改会把掩码写进缓存、污染其他读者。
    """
    if isinstance(obj, dict):
        out = None
        for k, v in obj.items():
            if k == "nickname":
                nv = app._mask_phone(v)
                if nv is v:
                    nv = app._mask_text(v)
            elif isinstance(v, str) and k in app._IDENTITY_KEYS:
                # 标识符原样：改写 uid 会让面板拿到池子里不存在的 id（#581）。
                nv = v
            else:
                nv = app._redact_account_names(v)
            if nv is not v:
                if out is None:
                    out = dict(obj)
                out[k] = nv
        return obj if out is None else out
    if isinstance(obj, list):
        out = None
        for i, v in enumerate(obj):
            nv = app._redact_account_names(v)
            if nv is not v:
                if out is None:
                    out = list(obj)
                out[i] = nv
        return obj if out is None else out
    if isinstance(obj, str):
        return app._mask_text(obj)
    return obj


def _log_db_active():
    return app.LOG_STORE is not None and app.LOG_STORE.enabled


def add_log_entry(msg, level=None, tag=None):
    ts = wb_time.strftime("%Y-%m-%d %H:%M:%S")
    t_short = wb_time.strftime("%H:%M:%S")
    msg_str = str(msg).rstrip()
    if not level:
        lower = msg_str.lower()
        if any(k in lower for k in app._LOG_ERROR_HINTS):
            level = "ERROR"
        elif any(k in lower for k in app._LOG_WARN_HINTS):
            level = "WARN"
        else:
            level = "INFO"
    if not tag:
        lower = msg_str.lower()
        for candidate, hints in app._LOG_TAG_HINTS:
            if any(k in lower for k in hints):
                tag = candidate
                break
        else:
            tag = "system"
    # 掩码必须发生在 level/tag 推断**之后**：推断用的是原始串（见上），若先掩码，
    # 含手机号的日志行其分类会被改变，属行为回归。buffer 里只存掩码后的文本。
    safe_msg = app._mask_text(msg_str)
    with app._LOG_LOCK:
        app._LOG_COUNTER += 1
        entry = {
            "id": app._LOG_COUNTER,
            "ts": ts,
            "time": t_short,
            "level": level,
            "tag": tag,
            "msg": safe_msg,
        }
        app.LOG_BUFFER.append(entry)
    # 落库在锁外：append 只是入队，但没必要把持锁时间拉长到调用 queue.put。
    if app._log_db_active():
        app.LOG_STORE.append(entry)
    return entry


def _log_writer_loop():
    """唯一的 stderr 写者：阻塞也只阻塞它自己（daemon，随进程退出）。"""
    while True:
        line = app._LOG_QUEUE.get()
        try:
            if line is None:
                return
            if app._LOG_STREAM_CLOSED:
                continue
            stream = sys.stderr
            if stream is None:
                # pythonw / 无控制台时并不总是可写对象，别再逐行试
                app._LOG_STREAM_CLOSED = True
                continue
            try:
                stream.write(line)
                stream.flush()
            except Exception:
                # 读端消失 / 终端被回收：放弃控制台通道，buffer 与日志库照常
                app._LOG_STREAM_CLOSED = True
        finally:
            app._LOG_QUEUE.task_done()


def _ensure_log_writer():
    writer = app._LOG_WRITER
    if writer is not None and writer.is_alive():
        return writer
    with app._LOG_WRITER_LOCK:
        if app._LOG_WRITER is None or not app._LOG_WRITER.is_alive():
            worker = threading.Thread(target=app._log_writer_loop, name="log-writer",
                                      daemon=True)
            worker.start()
            app._LOG_WRITER = worker
            if not app._LOG_ATEXIT_REGISTERED:
                # 解释器退出前先让写线程收手。daemon 线程在 finalize 阶段还攥着
                # stderr 的缓冲锁时，CPython 会以 `_enter_buffered_busy` 直接中止
                # 进程 —— 套件里表现为「测试全 OK、退出码非零」，短命的 CLI 进程
                # （例如 console_tail）也会踩到。实测：不加这一层，60 行日志后立刻
                # 退出连续 6/6 次中止；加上后 10/10 干净退出。
                atexit.register(app._stop_log_writer)
                app._LOG_ATEXIT_REGISTERED = True
    return app._LOG_WRITER


def _stop_log_writer(timeout=0.5):
    """atexit：尽力写完已入队的行，再让写线程自己退出（不让它拖住 finalize）。"""
    app.flush_log_channel(timeout)
    app._LOG_SHUTTING_DOWN = True
    writer = app._LOG_WRITER
    if writer is None or not writer.is_alive():
        return
    try:
        app._LOG_QUEUE.put_nowait(None)          # 叫醒它：写线程见到 None 就返回
    except queue.Full:
        pass                                 # 队列满＝它正卡在写里，join 会超时
    try:
        writer.join(max(0.05, float(timeout)))
    except Exception:
        pass


def flush_log_channel(timeout=0.5):
    """退出前尽力把已入队的行写完；写卡住时最多等 timeout 秒，绝不为日志拖延退出。

    判据用 `unfinished_tasks`（入队 +1、写完 -1）而不是 `empty()`：写线程 `get()`
    取下最后一行后队列就已经空了，但它可能还在 `write()` 里 —— 退出时漏掉那一行
    的正是这个窗口。卡住的管道同样只让这里等到 timeout。
    """
    try:
        deadline = time.time() + max(0.0, float(timeout))
    except (TypeError, ValueError):
        return
    while time.time() < deadline:
        if app._LOG_STREAM_CLOSED or not app._LOG_QUEUE.unfinished_tasks:
            return
        time.sleep(0.01)


def log(msg, level=None, tag=None):
    # 控制台 stderr 与看板 buffer 同源脱敏。写入交给后台线程（见 _log_writer_loop）：
    # 队列满只丢行并计数，绝不在请求线程里阻塞，也绝不让日志通道打死请求。
    if app._LOG_SHUTTING_DOWN:
        # 退出途中写线程已收手：只进 buffer / 日志库，不再往队列里放
        app.add_log_entry(msg, level=level, tag=tag)
        return
    app._ensure_log_writer()
    line = f"[wb-proxy] {wb_time.strftime('%H:%M:%S')} {app._mask_text(str(msg))}\n"
    try:
        app._LOG_QUEUE.put_nowait(line)
    except queue.Full:
        app._LOG_DROPPED += 1
        if app._LOG_DROPPED == 1 or app._LOG_DROPPED % 1000 == 0:
            # 只进 buffer / 日志库，不再走 stderr：那条路已经堵住了
            app.add_log_entry("stderr log channel is blocked; %d line(s) dropped so far"
                          % app._LOG_DROPPED, level="WARN", tag="system")
    except Exception:
        pass
    app.add_log_entry(msg, level=level, tag=tag)


def get_logs(limit=200, level="", tag="", search="", since_id=0):
    # 落库开启时以数据库为准：它是完整历史（受保留上限约束），而内存环形缓冲
    # 只留最新 2000 条，拿它回答会看不到刚过去的窗口。查询失败或超时就退回内存，
    # 面板宁可少看历史，也不能因为日志库出问题而整页空白。
    if app._log_db_active():
        try:
            stored = app.LOG_STORE.query(limit=limit, level=level, tag=tag,
                                     search=search, since_id=since_id)
        except Exception:
            stored = None
        if stored is not None:
            return stored
    with app._LOG_LOCK:
        items = list(app.LOG_BUFFER)
    if since_id > 0:
        items = [x for x in items if x["id"] > since_id]
    if level:
        items = [x for x in items if x["level"] == level.upper()]
    if tag:
        items = [x for x in items if x["tag"].lower() == tag.lower()]
    if search:
        s = search.lower()
        items = [x for x in items if s in x["msg"].lower() or s in x["tag"].lower()]
    total = len(items)
    if limit and limit > 0 and since_id == 0:
        items = items[-limit:]
    max_id = items[-1]["id"] if items else since_id
    return {"total": total, "logs": items, "max_id": max_id}


def clear_logs():
    with app._LOG_LOCK:
        app.LOG_BUFFER.clear()
    if app._log_db_active():
        try:
            app.LOG_STORE.clear()
        except Exception:
            pass


def apply_log_db_settings():
    """Read the panel's log-database settings into the live store.

    Called once at startup (after USAGE_DIR is settled) and again on every
    settings save, so flipping the switch or editing a cap takes effect at once
    without a restart. Also pulls the id counter up to whatever the database
    already holds, so ids stay monotonic across a restart and the panel's
    `since_id` incremental fetch keeps working.
    """
    if app.LOG_STORE is None:
        return False
    app.LOG_STORE.configure(
        wb_settings.log_db_enabled(app.ACCOUNTS_DIR),
        max_rows=wb_settings.log_db_max_rows(app.ACCOUNTS_DIR),
        max_days=wb_settings.log_db_max_days(app.ACCOUNTS_DIR),
        max_bytes=wb_settings.log_db_max_bytes(app.ACCOUNTS_DIR),
    )
    if app.LOG_STORE.enabled:
        try:
            highest = app.LOG_STORE.max_id()
        except Exception:
            highest = 0
        with app._LOG_LOCK:
            if highest > app._LOG_COUNTER:
                app._LOG_COUNTER = highest
    return app.LOG_STORE.enabled
