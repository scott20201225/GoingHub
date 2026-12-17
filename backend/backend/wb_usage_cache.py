"""Persistent usage cache validation and publication. See wb_proxy for runtime composition."""

import collections
import copy
import hashlib
import json
import os
import threading
import time
import wb_ledger
import wb_pricing
import wb_usage_io


def initialize(runtime):
    global app
    app = runtime
    # ---------------------------------------------------------------------------
    # 聚合状态落盘（重启后免冷扫）
    #
    # 上面的几份增量聚合（_usage_alltime_snapshot / _usage_by_account_buckets /
    # _analytics_all_time / 时间序列 / 剩余用量）把状态放在模块级字典里，进程一
    # 重启就全丢：第一次刷新仍是全量扫一遍日志。日志每天涨一万多行，冷扫描成本
    # 跟着线性上升——路由器上 2.7 万行的一次冷启动要 6~8 秒，一个月后接近两分钟。
    # 这里把每份状态连同它们的位置信息写进数据目录，重启后第一次刷新只读文件尾
    # 部的新增字节。
    #
    # v4 起**一类状态一份文件**（usage-aggregate-cache-<kind>.json）：五份状态
    # 各有各的位置/指纹校验与写入节流，加载端按需解析——只跑 /usage 的进程不再
    # 为其余四份（真机上 remaining 一份就比其余加起来还大）付解析成本；写侧也只
    # 重写「有推进的那一类」。升级前的单文件（v3）只读兼容：某一类还没有自己的
    # 文件时从旧文件里取它那一节（旧文件不重写、也不删除，等各类都落过一次盘就
    # 自然被忽略）。
    #
    # 文件放在数据目录里是刻意的：它和日志同生命周期，跟着 sysupgrade 一起走，
    # 也和日志一起被搬走、清掉。读写失败（只读文件系统、磁盘满、权限不足）一律
    # 静默降级——checkpoint 只是加速，丢的是一次加速，绝不能影响服务本身。
    #
    # 加载校验复用 #189 已有的原语，不另造一套：offset 必须仍落在同一个文件的
    # 现有字节里（_log_offset_holds），offset 前的最后 64 字节必须与写下时一致
    # （_log_tail_signature），再加上价格/realm 指纹和 schema 版本。任何一项对不
    # 上就当没有缓存、走全量——宁可多扫一次，也不能给出错的数字。
    # ---------------------------------------------------------------------------

    # 数据目录下的文件名。usage/*.json 已被 .gitignore 覆盖。
    # 带 <kind> 的是 v4 布局（一类一份）；不带的是升级前的单文件，只读不写。
    app._USAGE_CACHE_NAME = "usage-aggregate-cache.json"
    app._USAGE_CACHE_KIND_NAME = "usage-aggregate-cache-%s.json"
    # 状态结构或折叠口径一变就 +1，旧文件整体作废。这是唯一挡在「旧结构喂进新
    # 代码」前面的东西，改动状态形状时别忘了它。
    # v2：写盘不再排序（v1 用 sort_keys 写，加载回来所有 dict 变字母序，响应
    # 与冷启动逐字节不同）。键顺序算状态结构的一部分，所以旧文件必须整体作废
    # ——否则那份字母序会一直粘在内存里，直到日志尾部被重写才会被清掉。
    # v3：状态多了按日分桶（窗口半的增量）与时间序列的日/小时桶。载荷形状变了，
    # 旧文件同样整体作废：升级后第一次刷新做一次全量折叠（一次性代价，之后
    # checkpoint 照旧）——这正是把窗口半也变成增量的入场费。
    # v4：一类状态一份文件（每份自带 schema 与 kind 标签），并且快照/analytics 的
    # 日桶里多了小时子表（整点窗口的小时层）、series 多了分钟环。载荷形状的变化由
    # 各类自己的校验器挡住：升级前的单文件（v3）只读兼容，作为各类还没有自己文件
    # 时的回退来源——能通过新校验器的段（by_account / series / remaining）照常
    # 采纳，通不过的（缺小时表的 snapshot / analytics）在升级后第一次刷新时做一次
    # 全量折叠，之后 checkpoint 照旧。
    # v5：snapshot / analytics 的 "pricing" 字段从「三张表的内容摘要」（["on", d1,
    # d2, d3] / ["off"]）换成「折叠行真正用到的价」记录（T15）。旧条目的字段形状
    # 对不上新判定，采纳端直接拒——升级后第一次刷新一次性重折（与 v3→v4 同处置），
    # 之后价表再变只按「用到的价」判废（无关模型的价变动不再重折）。
    app._USAGE_CACHE_SCHEMA = 5
    # 升级前唯一布局的版本号：v3 单文件。只出现在只读回退路径上。
    app._USAGE_CACHE_LEGACY_SCHEMA = 3
    # 五类状态的固定集合（文件名、kind 标签与写盘循环都用它）。
    app._USAGE_CACHE_KINDS = ("snapshot", "by_account", "analytics", "series",
                          "remaining")
    app._usage_cache_lock = threading.Lock()
    # 写盘串行锁：只被 _usage_cache_maybe_save() 拿一次、且永远是最外层（拿它
    # 之后才拿状态锁/节流锁），所以它不参与任何锁序环。
    app._usage_cache_write_lock = threading.Lock()
    # 进程启动后按「类」只读一次 checkpoint：读到就记下来，读不到也记 None——
    # 坏文件、只读文件系统都不该让每次刷新都去解析一遍。只解析调用方真正要的
    # 那一类，这正是拆文件的意义（只跑 /usage 的进程不解析 remaining）。
    # 升级前的单文件（v3）也只读一次，作为某一类还没有自己文件时的回退来源。
    app._usage_cache_kind_cache = {}
    app._USAGE_CACHE_LEGACY_UNREAD = object()
    app._usage_cache_legacy_data = app._USAGE_CACHE_LEGACY_UNREAD
    # 写盘节流状态，全部由 _usage_cache_lock 保护：
    #   progress[kind]     —— 本进程见过该类状态折叠到的最远 offset；
    #   checkpointed[kind] —— 该类状态上次「尝试」落盘时的 offset（失败也记，
    #                         只读文件系统上不能每次刷新都去试写一遍）；
    #   last_attempt       —— 上次尝试写盘的时刻，时间阈值与失败退避都靠它。
    # 按「类」记账而不是记一个总数：某类状态第一次折叠（或中途重扫）时 offset
    # 从 0 跳到文件尾，这一类要尽快落盘，而刚采用过 checkpoint 的类不能被别的
    # 类的推进带着白写一遍。v4 起写盘也按类分开：只重写「有推进的那一类」。
    app._usage_cache_progress = {}
    app._usage_cache_checkpointed = {}
    app._usage_cache_stats_written = {}
    app._usage_cache_last_attempt = time.time()
    # 补写（retry）状态：某一类这次被跳过（状态锁被占 / 状态不可序列化）时不能
    # 就这么算了 —— 实践中见过一类连续几天没落盘：现场只有 CPU 高，没有任何日志，
    # 重启后又从旧 offset 全量重折。登记一个延迟重试，成功就取消。
    # 退避：30s 起步、指数翻倍、封顶 15 分钟，成功立刻归零。
    app._USAGE_CACHE_RETRY_MIN_SECONDS = 30.0
    app._USAGE_CACHE_RETRY_MAX_SECONDS = 900.0
    app._USAGE_CACHE_SKIP_LOG_SECONDS = 300.0
    # 加载到的 checkpoint 落后当前日志超过这么多字节就告警：它就是「重启后第一批
    # 请求又慢了几分钟」的那个数。
    app._USAGE_CACHE_LAG_WARN_BYTES = 64 * 1024 * 1024
    app._usage_cache_retry_lock = threading.Lock()
    app._usage_cache_retry_due = {}
    app._usage_cache_retry_attempts = {}
    app._usage_cache_skip_logged = {}
    app._usage_cache_skip_counts = {}
    app._usage_cache_retry_thread = None
    app._usage_cache_retry_starting = False
    # 每一类上一次「收集不到」的真实原因，由 _usage_cache_collect_kind 自己写下：
    # 事后复探锁状态不准（它失败时本来就没拿到锁，等调用方来问时持有者可能已经
    # 放手），会把瞬时的锁竞争误判成「状态不可序列化」。
    app._USAGE_CACHE_BUSY = "state lock busy"
    app._USAGE_CACHE_UNSERIALISABLE = "state not serialisable (kind state has no checkpointable shape)"
    # 定价总开关关着时，折叠不会读取任何价格，state["pricing"] 必然为 None。
    # 这是操作者的显式选择，不是状态损坏；单独标记，避免 WARN 和无效补写。
    app._USAGE_CACHE_PRICING_OFF = "pricing disabled (cost estimation off)"
    app._usage_cache_collect_reason = {}
    app._usage_cache_digest_memo = collections.OrderedDict()
    app._usage_cache_digest_lock = threading.Lock()
    app._usage_cache_row_json_memo = collections.OrderedDict()
    # 折叠会就地累加/读取的字段集合直接从构造函数推导：上游往 _empty_stats() 或
    # _new_analytics_stat() 里加字段时这里自动跟着收——漏一个，放行的缓存就会在
    # 折叠半路抛 KeyError，那次刷新报出半份数字（折叠的错误路径只保留已折的
    # 部分）。
    app._USAGE_CACHE_SNAPSHOT_NUMBERS = tuple(
        k for k, v in app._empty_stats().items()
        if isinstance(v, (int, float)) and not isinstance(v, bool))
    app._USAGE_CACHE_SNAPSHOT_MAPS = ("cost_missing", "by_model", "by_model_realm", "by_model_acct")
    app._USAGE_CACHE_ANALYTICS_NUMBERS = tuple(app._new_analytics_stat().keys())
    app._USAGE_CACHE_BUCKET_NUMBERS = ("requests", "cost_cny") + app.USAGE_FIELDS
    # 时间序列桶的数字字段（_new_series_bucket 的键，含 at）。从构造函数推导，
    # 与上面两条同一个道理：上游加字段时校验自动跟着收。
    app._USAGE_CACHE_SERIES_NUMBERS = tuple(app._new_series_bucket(0).keys())
    # 分钟环落盘行的字段顺序：[分钟, 这 8 个数字]（at 由分钟推出，省下每桶 10
    # 字节；credit 在最后，与 _new_series_bucket 的键序一致）。
    app._SERIES_MINUTE_FIELDS = ("requests", "errors", "prompt_tokens",
                             "completion_tokens", "reasoning_tokens",
                             "cached_tokens", "total_tokens", "credit")


def _usage_cache_enabled():
    """落盘总开关，默认开；WB_USAGE_CACHE=0 关。

    每次调用都读环境变量而不是在导入时定死：现场用它紧急关掉，测试用它在一
    个进程里来回切，而一次 os.environ.get 的开销在刷新路径上可以忽略。
    """
    if wb_ledger.store(app.USAGE_LOG):
        return False
    return os.environ.get("WB_USAGE_CACHE", "1").strip().lower() not in (
        "0", "false", "no", "off")


def _usage_cache_path():
    """升级前单文件（v3）的路径；只读回退与探针脚本用。

    每次调用重算，而不是在导入时算成常量：--usage-dir、测试和探针脚本都会
    在导入之后改 USAGE_DIR，常量会写到旧目录去。
    """
    return os.path.join(app.USAGE_DIR, app._USAGE_CACHE_NAME)


def _usage_cache_kind_path(kind):
    """某一类状态的 checkpoint 路径（v4 布局；同上，每次调用重算）。"""
    return os.path.join(app.USAGE_DIR, app._USAGE_CACHE_KIND_NAME % kind)


def _usage_cache_min_bytes():
    """写盘节流：折叠推进不足这么多字节就不写。默认 1MB。

    1MB 是「重启后最多回放多少」的上限——路由器上扫描约 0.5s/MB，回放 1MB
    等于冷启动成本多半秒；而日志每天涨 6MB 上下，正常流量下一天也未必触发
    一次。写小了是写放大（路由器 flash 写入慢且费寿命），写大了重启变慢。
    """
    try:
        return max(0, int(os.environ.get("WB_USAGE_CACHE_MIN_BYTES", 1024 * 1024)))
    except (TypeError, ValueError):
        return 1024 * 1024


def _usage_cache_min_seconds():
    """写盘节流：距上次尝试不足这么多秒就不写。默认 900s（15 分钟）。

    这条兜住「字节阈值还没到、但偏移已经推进了一点」的情况：不设它，一段
    短流量之后停下的日志要等到下次凑满 1MB 才会落盘。15 分钟让面板开着时
    一天最多约百次写盘（每次几十 KB），对 flash 友好；重启回放的上限则是
    min(1MB, 15 分钟流量)。
    """
    try:
        return max(0.0, float(os.environ.get("WB_USAGE_CACHE_MIN_SECONDS", 900)))
    except (TypeError, ValueError):
        return 900.0


def _usage_cache_retry_min_seconds():
    """补写最低退避秒数；测试用环境变量压到毫秒级。"""
    try:
        value = float(os.environ.get("WB_USAGE_CACHE_RETRY_MIN_SECONDS",
                                     app._USAGE_CACHE_RETRY_MIN_SECONDS))
    except (TypeError, ValueError):
        return app._USAGE_CACHE_RETRY_MIN_SECONDS
    # 兜住 0（「立刻重试」的直觉写法）：0 乘任何 2**n 都是 0，退化成补写循环
    # 的 0.5s 粒度，等于每 0.5 秒试写一次盘。
    return max(1.0, value)


def _usage_cache_schedule_retry(kind):
    """登记一次延迟补写：跳过的类必须有人接着写，否则永远停在旧 offset 上。

    只提前不延后：同一个类被反复跳过时取更早的那个 deadline，退避由
    attempts 计数决定（每次登记 +1，封顶 15 分钟）。
    """
    with app._usage_cache_retry_lock:
        attempts = app._usage_cache_retry_attempts.get(kind, 0)
        delay = min(app._usage_cache_retry_min_seconds() * (2 ** min(attempts, 5)),
                    app._USAGE_CACHE_RETRY_MAX_SECONDS)
        app._usage_cache_retry_attempts[kind] = attempts + 1
        due = time.time() + delay
        current = app._usage_cache_retry_due.get(kind)
        app._usage_cache_retry_due[kind] = due if current is None else min(current, due)
        need_thread = (app._usage_cache_retry_thread is None
                       and not app._usage_cache_retry_starting)
        if need_thread:
            app._usage_cache_retry_starting = True
    if need_thread:
        thread = threading.Thread(target=app._usage_cache_retry_loop,
                                  name="usage-cache-retry", daemon=True)
        # 先启动、成功才占位：反过来（先赋值再 start）在线程数打满 / 内存紧张
        # 时 start() 会抛，标志位留成「非 None 的死线程」，补写线程这辈子不会
        # 再启动，且一条日志都没有——正好复刻这次要消灭的「静默不落盘」。
        # start() 也必须在锁外：新线程的第一件事就是抢这把锁。
        try:
            thread.start()
        except Exception as exc:
            with app._usage_cache_retry_lock:
                app._usage_cache_retry_starting = False
            app.log("usage-cache retry thread failed to start: %s: %s"
                % (type(exc).__name__, exc), level="WARN", tag="usage")
            return
        with app._usage_cache_retry_lock:
            app._usage_cache_retry_thread = thread
            app._usage_cache_retry_starting = False


def _usage_cache_mark_reason(kind, reason):
    app._usage_cache_collect_reason[kind] = reason
    return None


def _usage_cache_clear_retry(kind):
    """该类已写成功：取消补写并清掉跳过计数/日志节流。"""
    with app._usage_cache_retry_lock:
        app._usage_cache_retry_due.pop(kind, None)
        app._usage_cache_retry_attempts.pop(kind, None)
        app._usage_cache_skip_logged.pop(kind, None)
        app._usage_cache_skip_counts.pop(kind, None)


def _usage_cache_note_skip(kind, why=None):
    """记一次跳过的写盘：留痕（节流）+ 登记补写。

    跳过本身是设计（不能在请求线程里阻塞等状态锁），但静默跳过会让一类
    连续几天不落盘而现场毫无线索，所以这里必须打日志。
    """
    now = time.time()
    with app._usage_cache_retry_lock:
        app._usage_cache_skip_counts[kind] = app._usage_cache_skip_counts.get(kind, 0) + 1
        # count 必须在节流判断外取：下面的「不可序列化到 3 次就停手」分支
        # 在 should_log 为 False 时同样要读它。
        count = app._usage_cache_skip_counts[kind]
        # 定价关闭时本来就没有可写的价记录：不占日志节流窗口，也不登记
        # 永远无法成功的补写。跳过计数仍然保留，便于现场确认确实发生过。
        if why and why.startswith(app._USAGE_CACHE_PRICING_OFF[:30]):
            return
        last = app._usage_cache_skip_logged.get(kind)
        should_log = last is None or (now - last) >= app._USAGE_CACHE_SKIP_LOG_SECONDS
        if should_log:
            app._usage_cache_skip_logged[kind] = now
    if should_log:
        # WARN 而不是默认的 INFO：这是「某类即将不落盘」的唯一信号，面板按
        # WARN 筛问题时要能看到它。
        app.log("usage aggregate cache write skipped (%s, %d time(s)): %s"
            % (kind, count, why or "reason unknown"), level="WARN", tag="usage")
    if why and why.startswith(app._USAGE_CACHE_UNSERIALISABLE[:30]) and count >= 3:
        # 形状不可序列化不是补写能治的（状态要等下一次折叠成功才有可写的
        # 形状）：再无限重试只是每 15 分钟白试一次 + 每 300s 一条 WARN。
        # 留痕到此为止，下一次真正折叠成功时会走 clear_retry 复位。
        return
    app._usage_cache_schedule_retry(kind)


def _usage_cache_requeue_if_needed(kind, wrote):
    """补写没写成时把名额还回去（写成了就什么都不做）。

    写盘节流闸门挡回去的那次没人在别处登记 → 必须归还，否则「跳过必补写」在
    推进量小的场景下不成立（最后一段日志永远不落盘）。跳过路径（note_skip）
    已经登记过，再登记一次会让退避和计数按 2 倍增长，所以先看有没有待办。
    """
    if wrote:
        return
    with app._usage_cache_retry_lock:
        already = kind in app._usage_cache_retry_due
    if not already:
        app._usage_cache_schedule_retry(kind)


def _usage_cache_retry_loop():
    """后台补写：到点就把跳过的类重新走一遍 _usage_cache_maybe_save。

    永远不抛异常：这是个加速件的看守，它自己挂掉不能影响服务。
    """
    while True:
        try:
            now = time.time()
            with app._usage_cache_retry_lock:
                due = [k for k, ts in app._usage_cache_retry_due.items() if ts <= now]
                wait = 60.0
                if app._usage_cache_retry_due:
                    wait = max(0.5, min(60.0,
                                       min(app._usage_cache_retry_due.values()) - now))
            if not due:
                time.sleep(wait)
                continue
            for kind in due:
                with app._usage_cache_retry_lock:
                    app._usage_cache_retry_due.pop(kind, None)
                try:
                    wrote = app._usage_cache_maybe_save(
                        kind, app._usage_cache_progress.get(kind, 0))
                except Exception as exc:
                    wrote = False
                    app.log("usage aggregate cache retry failed (%s): %s: %s"
                        % (kind, type(exc).__name__, exc),
                        level="WARN", tag="usage")
                app._usage_cache_requeue_if_needed(kind, wrote)
        except Exception as exc:
            # 这里是最后一道兜底：不留痕就等于把「补写名额」悄悄吃掉，和内层
            # 静默跳过是同一种事故形态（本次修复要消灭的正是它）。
            app.log("usage-cache retry loop hiccup: %s: %s"
                % (type(exc).__name__, exc), level="WARN", tag="usage")
            time.sleep(5)


def _usage_cache_forget():
    """忘掉本进程读过的 checkpoint（模拟一次重启；测试与探针用）。

    读记忆按「类」记账，所以要清的是一个集合；调用点不许持有任何状态锁，
    本函数自己取 _usage_cache_lock（与读取路径同一把）。
    """
    with app._usage_cache_lock:
        app._usage_cache_kind_cache.clear()
        app._usage_cache_legacy_data = app._USAGE_CACHE_LEGACY_UNREAD
    # 补写计划属于「本进程读过的状态」的一部分：不清掉会补写一份进程已经
    # 忘了的 checkpoint（测试/探针里表现为莫名其妙的迟到写入）。
    with app._usage_cache_retry_lock:
        app._usage_cache_retry_due.clear()
        app._usage_cache_retry_attempts.clear()
        app._usage_cache_skip_logged.clear()
        app._usage_cache_skip_counts.clear()


def _usage_cache_kind_entries(kind):
    """某一类状态的条目列表（读一次、按类记忆）；没有可用来源时返回 None。

    本类文件不存在或读不出时回退到升级前的单文件里对应的那一节：升级后的
    第一次刷新因此不必把整个日志重折一遍。本类文件一旦存在（schema 与 kind
    都对得上）就是唯一来源，旧文件不再参与该类——旧文件里那份可能更旧，也
    可能已经和日志对不上，位置校验各自负责。

    调用点可能在状态锁内（采用阶段），所以本函数会取 _usage_cache_lock；
    反向的锁序不存在——写盘路径取状态锁之前一定先放开本锁，见
    _usage_cache_maybe_save。
    """
    if not app._usage_cache_enabled():
        return None
    lag_message = None
    log_size = app._usage_log_key()[0]      # 锁外 stat，供 lag 告警使用
    with app._usage_cache_lock:
        if kind not in app._usage_cache_kind_cache:
            entries = app._usage_cache_read_kind(kind)
            if entries is None:
                entries = app._usage_cache_read_legacy_kind(kind)
            app._usage_cache_kind_cache[kind] = entries
            lag_message = (app._usage_cache_report_lag(kind, entries, log_size=log_size)
                           if entries else None)
        result = app._usage_cache_kind_cache[kind]
    # 日志（可能落 SQLite）放到锁外：本函数可能在状态锁内被调用，不能把
    # _usage_cache_lock 的临界区从内存操作拉长到 I/O。
    if lag_message:
        app.log(lag_message, level="WARN", tag="usage")
    return result


def _usage_cache_read_kind(kind):
    """读某一类的 checkpoint 文件并做顶层校验；任何一步不成立都返回 None。

    None 和「文件不存在」同义：调用方按没有缓存处理，绝不因此报错。
    调用方持有 _usage_cache_lock（解析在锁内做，与 v3 的单文件读取一致）。
    """
    try:
        with open(app._usage_cache_kind_path(kind), "rb") as fh:
            raw = fh.read()
    except OSError:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    # 先看类型再看值：JSON 的 true 在 Python 里等于 1，schema: true 不能算
    # 「版本 1」。
    if not app._usage_cache_int(data.get("schema")):
        return None
    if data["schema"] != app._USAGE_CACHE_SCHEMA:
        return None
    # kind 标签是双保险：文件被复制/改名成另一类的名字时，宁可当没有缓存。
    if data.get("kind") != kind:
        return None
    entries = data.get("entries")
    if not isinstance(entries, list):
        return None
    return entries


def _usage_cache_report_lag(kind, entries, log_size=None):
    """加载到的 checkpoint 落后当前日志很多时，留一条日志。

    offset 落后多少，重启后第一批请求就要重折多少字节——「早上/发版后面板
    特别卡、CPU 跑满」的那个数就是它。落后本身不报错（append-only 日志下
    永远合法），只是要看得见。每类每次进程只报一次（读取结果按类记忆）。
    """
    try:
        # 调用点可以在锁外先 stat 好再传进来：本函数可能被 _usage_cache_lock
        # 保护着调用，不该在临界区里再发一次 syscall。
        size = log_size if log_size is not None else app._usage_log_key()[0]
        farthest = 0
        found = False
        for entry in entries:
            # _usage_cache_int() 是形状判断（返回 bool，且把 True/False 排除在外），
            # 不是取值函数：拿它当 offset 用会把 True 当成 1，谎报落后整份日志。
            raw = entry.get("offset") if isinstance(entry, dict) else None
            if app._usage_cache_int(raw) and raw > farthest:
                farthest = raw
                found = True
        if not found:
            # 这类条目里根本没有 offset（形状不认识）：报一个「落后整个日志」
            # 只会误导人，宁可不说。
            return
        lag = size - farthest
        if lag < app._USAGE_CACHE_LAG_WARN_BYTES:
            return
        return "usage aggregate cache lag (%s): checkpoint %d, log %d -> %.1f MB " \
               "to fold on the next refresh" % (kind, farthest, size,
                                                lag / 1048576.0)
    except (OSError, TypeError, ValueError, KeyError):
        # 告警自身不成立（形状不认识/stat 失败）就算了，绝不能影响读取。
        return None


def _usage_cache_read_legacy_kind(kind):
    """升级前单文件（v3）里某一类的条目，或 None；文件只解析一次。

    调用方持有 _usage_cache_lock。条目列表是解析结果的一部分，采用路径从
    它里面 pop（取过即删），与 v3 时的用法一致。
    """
    if app._usage_cache_legacy_data is app._USAGE_CACHE_LEGACY_UNREAD:
        app._usage_cache_legacy_data = app._usage_cache_read_legacy_file()
    data = app._usage_cache_legacy_data
    if not isinstance(data, dict):
        return None
    entries = data.get(kind)
    if not isinstance(entries, list):
        return None
    return entries


def _usage_cache_read_legacy_file():
    """升级前的单文件（v3）解析结果，或 None。

    只做顶层校验（对象 + schema 恰好是 3）。不校验它的 kind 字段——v3 的
    文件本来就没有这个字段，各类小节就是顶层键。任何一步不成立都返回 None。
    """
    try:
        with open(app._usage_cache_path(), "rb") as fh:
            raw = fh.read()
    except OSError:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if not app._usage_cache_int(data.get("schema")):
        return None
    if data["schema"] != app._USAGE_CACHE_LEGACY_SCHEMA:
        return None
    return data


def _object_digest(obj):
    """一段 JSON 内容摘要，按对象身份记忆；算不出来返回 None。

    使用 512 槽位 LRU，避免 _row_cost 反复按 pid 算摘要把 timeline / doc 的大对象
    摘要从 8 槽位表里顶掉；长列表逐行按对象身份记忆紧凑 JSON，在不改变 SHA-1
    字节口径的前提下将增量追加时间线的计算降到只序列化新增行。
    """
    memo = app._usage_cache_digest_memo
    lock = getattr(app, "_usage_cache_digest_lock", None)
    key = id(obj)
    if lock is not None:
        with lock:
            hit = memo.get(key)
            if hit is not None and hit[0] is obj and (
                    not isinstance(obj, list) or len(hit) < 3 or hit[2] == len(obj)):
                if isinstance(memo, collections.OrderedDict):
                    memo.move_to_end(key)
                return hit[1]
    else:
        hit = memo.get(key)
        if hit is not None and hit[0] is obj:
            return hit[1]
    try:
        if isinstance(obj, list) and len(obj) > 32:
            row_memo = getattr(app, "_usage_cache_row_json_memo", None)
            h = hashlib.sha1(b"[")
            for idx, item in enumerate(obj):
                ikey = id(item)
                raw_item = None
                if lock is not None and row_memo is not None:
                    with lock:
                        rhit = row_memo.get(ikey)
                        if rhit is not None and rhit[0] is item:
                            if isinstance(row_memo, collections.OrderedDict):
                                row_memo.move_to_end(ikey)
                            raw_item = rhit[1]
                if raw_item is None:
                    raw_item = json.dumps(
                        item, sort_keys=True, ensure_ascii=False,
                        separators=(",", ":")).encode("utf-8")
                    if lock is not None and row_memo is not None:
                        with lock:
                            while len(row_memo) >= 4096:
                                row_memo.popitem(last=False)
                            row_memo[ikey] = (item, raw_item)
                if idx:
                    h.update(b",")
                h.update(raw_item)
            h.update(b"]")
            digest = h.hexdigest()
        else:
            payload = json.dumps(obj, sort_keys=True, ensure_ascii=False,
                                 separators=(",", ":")).encode("utf-8")
            digest = hashlib.sha1(payload).hexdigest()
    except Exception:
        return None
    val = (obj, digest, len(obj)) if isinstance(obj, list) else (obj, digest)
    if lock is not None:
        with lock:
            if isinstance(memo, collections.OrderedDict):
                while len(memo) >= 512:
                    memo.popitem(last=False)
                memo[key] = val
                memo.move_to_end(key)
            else:
                if len(memo) > 512:
                    memo.clear()
                memo[key] = val
    else:
        if len(memo) > 512:
            memo.clear()
        memo[key] = val
    return digest


def _realm_inputs_key(inputs):
    """realm 指纹本来就是值比较（不是身份），JSON 化后原样可比。"""
    if inputs is None:
        return None
    realm, accounts = inputs
    return [realm, [[uid, r] for uid, r in accounts]]


def _usage_cache_number(value):
    """折叠累加的数字。bool 是 int 的子类，必须挡掉。"""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _usage_cache_int(value):
    """严格整数：JSON 里写成 12345.0 的不算。"""
    return isinstance(value, int) and not isinstance(value, bool)


def _usage_cache_counts_ok(counts):
    """{str: 数字} 形状的计数表（cost_missing / models / realms）。"""
    if not isinstance(counts, dict):
        return False
    for key, value in counts.items():
        if not isinstance(key, str) or not app._usage_cache_number(value):
            return False
    return True


def _usage_cache_bucket_ok(bucket):
    """一个 by_model* 桶：折叠会就地累加这些键。"""
    if not isinstance(bucket, dict):
        return False
    for field in app._USAGE_CACHE_BUCKET_NUMBERS:
        if not app._usage_cache_number(bucket.get(field)):
            return False
    return app._usage_cache_counts_ok(bucket.get("accounts"))


def _usage_cache_snapshot_bucket_ok(snap):
    """一个窗口半快照桶的形状（all-time 半、日桶、小时桶共用）。

    少一个键，折叠或 _copy_usage_snapshot() 就会半路抛错，那次刷新报出半份
    数字——校验必须挡在采用之前。
    """
    if not isinstance(snap, dict):
        return False
    for field in app._USAGE_CACHE_SNAPSHOT_NUMBERS:
        if not app._usage_cache_number(snap.get(field)):
            return False
    for field in app._USAGE_CACHE_SNAPSHOT_MAPS:
        if not isinstance(snap.get(field), dict):
            return False
    if not app._usage_cache_counts_ok(snap["cost_missing"]):
        return False
    for _, bucket in snap["by_model"].items():
        if not app._usage_cache_bucket_ok(bucket):
            return False
    for _, realms in snap["by_model_realm"].items():
        if not isinstance(realms, dict):
            return False
        for _, bucket in realms.items():
            if not app._usage_cache_bucket_ok(bucket):
                return False
    for _, realms in snap["by_model_acct"].items():
        if not isinstance(realms, dict):
            return False
        for _, accts in realms.items():
            if not isinstance(accts, dict):
                return False
            for _, bucket in accts.items():
                if not app._usage_cache_bucket_ok(bucket):
                    return False
    return True


def _usage_cache_snapshot_ok(snap):
    """窗口半快照桶 + 它可能挂着的小时子表（见 _usage_hour_bucket）。

    小时子表的校验与时间序列那份（_usage_cache_series_bucket_ok）同一套：
    键是数字字符串（折叠侧从一开始就写 str(序号)，与 JSON 往返后的形状
    一致），子桶形状同快照桶且不再嵌表（表只挂在日桶上）。at 是格点，
    没有它求和侧就做不了格点校验，所以这里也要求它是数字。
    """
    if not app._usage_cache_snapshot_bucket_ok(snap):
        return False
    hours = snap.get("hours")
    if hours is None:
        return True
    if not isinstance(hours, dict):
        return False
    for hour, sub in hours.items():
        if not (isinstance(hour, str) and hour.isdigit()):
            return False
        if not isinstance(sub, dict) or "hours" in sub:
            return False
        if not app._usage_cache_number(sub.get("at")):
            return False
        if not app._usage_cache_snapshot_bucket_ok(sub):
            return False
    return True


def _usage_cache_stat_ok(stat):
    """一个 analytics 统计桶：折叠会就地累加它的每一个字段。"""
    if not isinstance(stat, dict):
        return False
    for field in app._USAGE_CACHE_ANALYTICS_NUMBERS:
        if not app._usage_cache_number(stat.get(field)):
            return False
    return True


def _usage_cache_model_stat_ok(stat):
    return app._usage_cache_stat_ok(stat) and all(
        app._usage_cache_number(stat.get(field)) for field in app._MODEL_CREDIT_SAMPLE_FIELDS)


def _usage_cache_models_ok(models):
    """analytics 的 {model: {requests, tokens, reasoning, cost_cny}} 表。"""
    if not isinstance(models, dict):
        return False
    for mid, stat in models.items():
        if not isinstance(mid, str) or not isinstance(stat, dict):
            return False
        for field in ("requests", "tokens", "reasoning", "cost_cny"):
            if not app._usage_cache_number(stat.get(field)):
                return False
    return True


def _usage_cache_analytics_window_ok(maps):
    """窗口形状的 analytics maps（日桶/小时桶）：同一批表，装的是 window 那一半。

    与 _usage_cache_analytics_ok 是两份形状，不能互相顶替：日桶只折窗口半，
    少 all_time/all_models 两个键，用 all-time 的校验器会把整份 analytics
    entry 拒掉（连它自己那份 all-time 也一起丢），窗口就退回整段扫描。
    """
    if not isinstance(maps, dict):
        return False
    if not app._usage_cache_stat_ok(maps.get("summary")):
        return False
    accts, models, keys = maps.get("accts"), maps.get("models"), maps.get("keys")
    if not isinstance(accts, dict) or not isinstance(models, dict) or not isinstance(keys, dict):
        return False
    for uid, entry in accts.items():
        if not isinstance(uid, str) or not isinstance(entry, dict):
            return False
        for field in ("nickname", "realm", "domain"):
            if not isinstance(entry.get(field), str):
                return False
        if not app._usage_cache_stat_ok(entry.get("window")):
            return False
        if not app._usage_cache_models_ok(entry.get("window_models")):
            return False
    for mid, entry in models.items():
        if not isinstance(mid, str) or not isinstance(entry, dict):
            return False
        if not isinstance(entry.get("model"), str):
            return False
        if not app._usage_cache_model_stat_ok(entry.get("window")):
            return False
    for kid, entry in keys.items():
        if not isinstance(kid, str) or not isinstance(entry, dict):
            return False
        if not isinstance(entry.get("key"), str):
            return False
        if not app._usage_cache_stat_ok(entry.get("window")):
            return False
        if not app._usage_cache_models_ok(entry.get("window_models")):
            return False
        if not app._usage_cache_counts_ok(entry.get("realms")):
            return False
        if not app._usage_cache_number(entry.get("last_at")):
            return False
    return True


def _usage_cache_analytics_hours_ok(hours):
    """analytics 日桶的小时子表：{小时键: 窗口形状 maps + at}。

    小时键是数字字符串（JSON 的对象键只能是字符串，折叠侧从一开始就用
    str(小时序号)），子桶就是一份窗口形状 maps 再带它自己的 at——形状与
    时间序列的小时子表同一个道理。
    """
    if not isinstance(hours, dict):
        return False
    for hour, sub in hours.items():
        if not (isinstance(hour, str) and hour.isdigit()):
            return False
        if not isinstance(sub, dict) or "hours" in sub:
            return False
        if not app._usage_cache_number(sub.get("at")):
            return False
        if not app._usage_cache_analytics_window_ok(sub):
            return False
    return True


def _usage_cache_analytics_day_ok(bucket):
    """analytics 的日桶：窗口形状 maps + at（本地午夜）+ 可选的 hours 子表。

    hours 缺席是合法状态，不是损坏：剪枝线（_prune_day_buckets 的 hours_keep
    一段）会把保留窗口之外的旧天的小时表摘掉，本地午夜落在不存在的小时里那天
    也会被摘掉；只折窗口半的日桶在「这天没有小时表」时照旧回答按日对齐的窗口，
    而整点窗口本来就由求和侧按 hours is None 退回整段扫描
    （_analytics_window_from_hours），所以采纳仍然正确。与
    _usage_cache_snapshot_ok / _usage_cache_series_bucket_ok 对 hours 的容忍
    同一套规矩。

    at 则必须留着：旧版本写下的日桶没有这个键（也就没有小时层），在这里被拒，
    升级后 analytics 整体重折一次、小时层立刻就有历史可借。只放任 hours 缺席，
    这次一次性代价就不会被剪枝线反复引燃——否则只要还在折新行，剪枝线天天把旧天
    的小时表摘掉，整份状态就天天被判废、每次进程启动都要付一次全量重折。
    """
    if not isinstance(bucket, dict):
        return False
    if not app._usage_cache_number(bucket.get("at")):
        return False
    hours = bucket.get("hours")
    if hours is not None and not app._usage_cache_analytics_hours_ok(hours):
        return False
    return app._usage_cache_analytics_window_ok(bucket)


def _usage_cache_analytics_ok(maps):
    """analytics all-time maps：summary/accts/models/keys 四张表。"""
    if not isinstance(maps, dict):
        return False
    if not app._usage_cache_stat_ok(maps.get("summary")):
        return False
    accts, models, keys = maps.get("accts"), maps.get("models"), maps.get("keys")
    if not isinstance(accts, dict) or not isinstance(models, dict) or not isinstance(keys, dict):
        return False
    for uid, entry in accts.items():
        if not isinstance(uid, str) or not isinstance(entry, dict):
            return False
        for field in ("nickname", "realm", "domain"):
            if not isinstance(entry.get(field), str):
                return False
        if not app._usage_cache_stat_ok(entry.get("all_time")):
            return False
        if not app._usage_cache_models_ok(entry.get("all_models")):
            return False
    for mid, entry in models.items():
        if not isinstance(mid, str) or not isinstance(entry, dict):
            return False
        if not isinstance(entry.get("model"), str):
            return False
        if not app._usage_cache_model_stat_ok(entry.get("all_time")):
            return False
    for kid, entry in keys.items():
        if not isinstance(kid, str) or not isinstance(entry, dict):
            return False
        if not isinstance(entry.get("key"), str):
            return False
        if not app._usage_cache_stat_ok(entry.get("all_time")):
            return False
        if not app._usage_cache_models_ok(entry.get("all_models")):
            return False
        if not app._usage_cache_counts_ok(entry.get("realms")):
            return False
        if not app._usage_cache_number(entry.get("last_at")):
            return False
    return True


def _usage_cache_buckets_ok(buckets):
    """by_account 的 {account: 桶}：折叠会就地累加每个桶。"""
    if not isinstance(buckets, dict):
        return False
    for key, bucket in buckets.items():
        if not isinstance(key, str) or not isinstance(bucket, dict):
            return False
        if not isinstance(bucket.get("account"), str):
            return False
        for field in ("requests", "prompt_tokens", "completion_tokens",
                      "reasoning_tokens", "cached_tokens", "total_tokens"):
            if not app._usage_cache_number(bucket.get(field)):
                return False
        if not app._usage_cache_counts_ok(bucket.get("models")):
            return False
    return True


def _usage_cache_remaining_ok(entry):
    """剩余用量折叠：事件表 + 每个 (账号, 模型) 的 at/cum 两个平行列表。

    cum 必须单调（回退=负增量=坏数据）且与 at 等长、base 不可能超过 cum[0]
    ——这些是加载后一切查询的前提，坏一条就会静默算出错数字，所以逐元素走
    一遍：一次重启付 1~3ms，换掉一次全量冷扫。
    `at` **不要求有序**：写入侧的 at 是请求完成时刻，多线程下会回退几毫秒
    （真机日志与路由器自己写出的 checkpoint 都踩过），旧版在这里整份拒绝、
    每次重启都退回冷扫。加载端改为由 _pair_repair 做一次稳定排序（配对不变、
    前缀和重算），所以有序性校验搬到了那里，形状检查留在这里。
    """
    if not isinstance(entry, dict):
        return False
    if not app._usage_cache_int(entry.get("offset")) or entry.get("offset") <= 0:
        return False
    if not isinstance(entry.get("tail"), str):
        return False
    key = entry.get("key")
    if not isinstance(key, list) or len(key) != 3 or not all(
            app._usage_cache_int(v) for v in key):
        return False
    file_pos = entry.get("file")
    if not isinstance(file_pos, dict) or not app._usage_cache_int(file_pos.get("offset")):
        return False
    if not isinstance(file_pos.get("tail"), str):
        return False
    file_key = file_pos.get("key")
    if not isinstance(file_key, list) or len(file_key) != 3 or not all(
            app._usage_cache_int(v) for v in file_key):
        return False
    events = entry.get("events")
    if not isinstance(events, list) or len(events) > app._REMAINING_MAX_EVENTS:
        return False
    for event in events:
        if not isinstance(event, dict):
            return False
        if not isinstance(event.get("account"), str) or not isinstance(event.get("model"), str):
            return False
        for field in ("at", "reset", "sample"):
            if not app._usage_cache_number(event.get(field)):
                return False
    usage = entry.get("usage")
    if not isinstance(usage, dict):
        return False
    for pair_key, pair in usage.items():
        if (not isinstance(pair_key, str) or "\x1f" not in pair_key
                or not isinstance(pair, dict)):
            return False
        at = pair.get("at")
        cum = pair.get("cum")
        if not isinstance(at, list) or not isinstance(cum, list) or len(at) != len(cum):
            return False
        if not app._usage_cache_int(pair.get("head")) or not app._usage_cache_int(pair.get("base")):
            return False
        if pair["head"] < 0 or pair["head"] > len(at) or pair["base"] < 0:
            return False
        for value in at:
            if not app._usage_cache_number(value):
                return False
        last_cum = None
        for value in cum:
            if not app._usage_cache_int(value):
                return False
            if last_cum is not None and value < last_cum:
                return False
            last_cum = value
        # base 是「保留区之前那段的累计和」，cum 从最早一行累计且含被裁前缀，
        # 所以 base 不可能超过 cum[0]。旧版压缩把 base 累加过（第二次起重复
        # 计入前缀），这样的条目必须整份拒绝——否则左端落在保留区之前的区间
        # 求和会算出负数（真机面板显示过 -1293.5M）。
        if cum and pair["base"] > cum[0]:
            return False
    return True


def _usage_cache_day_key_ok(key):
    """日键必须是 "YYYY-MM-DD"：窗口与日桶的比较靠的就是这个形状。"""
    return (isinstance(key, str) and len(key) == 10 and key[4] == "-"
            and key[7] == "-")


def _usage_cache_days_ok(days, floor, bucket_ok):
    """按日分桶的表：{日键: 桶}，floor 是「对哪些天完整」的下界（日键或 None）。

    桶的形状由调用方给（snapshot / analytics / 时间序列各一套），日键与
    floor 的形状在这里统一校验：键不是日期的桶永远不会被窗口选中，但也说明
    这份状态不是我们写出来的，直接拒绝更干净。
    """
    if not isinstance(days, dict):
        return False
    if floor is not None and not app._usage_cache_day_key_ok(floor):
        return False
    for key, bucket in days.items():
        if not app._usage_cache_day_key_ok(key) or not bucket_ok(bucket):
            return False
    return True


def _usage_cache_series_bucket_ok(bucket):
    """时间序列桶：9 个数字；日桶还带 hours 子表（小时键是数字字符串）。

    小时键写成字符串是 JSON 往返决定的（JSON 的对象键只能是字符串），折叠
    侧因此从一开始就用 str(小时序号)，加载回来的状态与现折的状态形状一致。
    """
    if not isinstance(bucket, dict):
        return False
    for field in app._USAGE_CACHE_SERIES_NUMBERS:
        if not app._usage_cache_number(bucket.get(field)):
            return False
    hours = bucket.get("hours")
    if hours is None:
        return True
    if not isinstance(hours, dict):
        return False
    for hour, sub in hours.items():
        if not (isinstance(hour, str) and hour.isdigit()):
            return False
        if not isinstance(sub, dict) or "hours" in sub:
            return False
        for field in app._USAGE_CACHE_SERIES_NUMBERS:
            if not app._usage_cache_number(sub.get(field)):
                return False
    return True


def _usage_cache_series_minutes_ok(rows):
    """分钟环的落盘形状：[分钟, 8 个数字] 的严格升序列表。

    None 是合法的（旧版 checkpoint 没有分钟环这个键）：采用端把它当「环只
    从采用点之后才完整」处理（见 _usage_cache_adopt_series），所以这里放行
    而不是拒整份。行首必须是真整数（JSON 里 12345.0 不算）、严格递增——
    递增同时钉住「没有重复分钟」；其余 8 个必须是折叠累加出来的数字。
    """
    if rows is None:
        return True
    if not isinstance(rows, list):
        return False
    last = None
    for row in rows:
        if not isinstance(row, list) or len(row) != 1 + len(app._SERIES_MINUTE_FIELDS):
            return False
        minute = row[0]
        if not app._usage_cache_int(minute):
            return False
        if last is not None and minute <= last:
            return False
        last = minute
        for value in row[1:]:
            if not app._usage_cache_number(value):
                return False
    return True


def _usage_cache_minutes_state(rows):
    """落盘行 -> 折叠时的字典桶（键是 epoch 分钟整数）。

    还原出的桶与冷折出来的逐字段同类型（int 的字段来自 JSON 的整数写法，
    credit 是浮点），所以「采用后再切片」与「冷折后切片」的输出逐字节一致。
    """
    out = {}
    for row in rows or []:
        key = int(row[0])
        bucket = app._new_series_bucket(key * 60)
        for index, field in enumerate(app._SERIES_MINUTE_FIELDS, start=1):
            bucket[field] = row[index]
        out[key] = bucket
    return out


def _usage_cache_credits_ok(credits):
    """credit 缓冲：{at, iso, model, account, credit, total_tokens} 的列表。"""
    if not isinstance(credits, list):
        return False
    for item in credits:
        if not isinstance(item, dict):
            return False
        for field in ("at", "credit", "total_tokens"):
            if not app._usage_cache_number(item.get(field)):
                return False
        for field in ("iso", "model", "account"):
            if not isinstance(item.get(field), str):
                return False
    return True


def _usage_cache_hits_ok(hits, overflow):
    """闭窗口边沿账的落盘形状：[整秒 epoch] 列表 + 严格 bool 溢出标记。

    旧版 checkpoint 没有这两个键（entry.get 给 None）→ 拒：升级后第一次刷新
    重折一次（与 v3→v4「缺小时表的 snapshot/analytics 被拒、一次性重折」
    同一套处置）。账是「直到某刻没有行落在整秒上」的证明，缺了它闭窗口只能
    退回扫描（正确但慢），宁可重折一次把它补全。
    """
    if not isinstance(hits, list) or not isinstance(overflow, bool):
        return False
    for value in hits:
        if not app._usage_cache_int(value):
            return False
    return True


def _usage_cache_take(kind, realm=None):
    """从 checkpoint 里取出一份状态（取过即删），没有合适的返回 None。

    snapshot/analytics 按 realm 匹配（JSON 的 null 表示不限 realm），
    by_account / remaining 只有一份。逐份取用：同一份不会被第二次采用，也就
    不存在「先取走、校验失败、下个 realm 又拿到一份脏状态」的路径。

    只解析、只取用调用方要的那一类文件：其余四类连文件都不打开。
    """
    entries = app._usage_cache_kind_entries(kind)
    if not isinstance(entries, list):
        return None
    # 取走这一步也要在锁里：两个 realm 的首次刷新可能同时到这里，一个
    # 边遍历边 pop、另一个也在 pop，遍历就会跳过条目。跳过的后果只是这次
    # 不采用（安全方向），但少一次竞争就少一个要解释的路径。
    with app._usage_cache_lock:
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            if kind not in ("by_account", "remaining"):
                # realm 字段必须显式存在且类型正确：realm=None 的折叠（全部
                # realm）和某个具体 realm 的折叠是两份不同的状态，缺字段的
                # 条目一旦被 None 匹配走，就会把「只折了一个 realm」的数字
                # 当成「全部 realm」报出去。
                entry_realm = entry.get("realm")
                if "realm" not in entry or not (entry_realm is None
                                                or isinstance(entry_realm, str)):
                    continue
                if entry_realm != realm:
                    continue
            entries.pop(index)
            return entry
    return None


def _usage_cache_position_ok(entry, log_key):
    """校验一份状态的 (offset, key, tail)；不合格返回 None。

    复用 #189 的两个原语而不是另造一套：offset 必须仍落在同一个文件的现有
    字节里（dev/ino 相同、当前 size >= offset），并且 offset 前的最后 64 字节
    与写下时一致——文件被替换、截短、copytruncate 后重写都会被这两条挡住。
    """
    offset = entry.get("offset")
    key = entry.get("key")
    tail_hex = entry.get("tail")
    if not app._usage_cache_int(offset) or offset <= 0:
        return None
    if not isinstance(key, list) or len(key) != 3 or not all(
            app._usage_cache_int(v) for v in key):
        return None
    if not isinstance(tail_hex, str):
        return None
    try:
        tail = bytes.fromhex(tail_hex)
    except ValueError:
        return None
    if not app._log_offset_holds(tuple(key), log_key, offset):
        return None
    if app._log_tail_signature(offset) != tail:
        return None
    return offset, tail


def _usage_cache_fingerprints_ok(entry, pricing_used_ok, realm_key):
    """「用到的价」与 realm 指纹必须和当前进程读到的一致。

    价格一侧由调用方用 _pricing_used_unchanged(entry["pricing"], pricing)
    判好（记录形状不符、价表读不出来、总开关翻转都在那里返回 False），这里
    只把它和 realm 一侧一起收口。任一侧取不到（None）都算不一致：取不到就
    意味着「折叠当时读了什么」已经无法确认，缓存不能当有效用。
    """
    if not pricing_used_ok or realm_key is None:
        return False
    return entry.get("realm_inputs") == realm_key


def _usage_cache_note_adopted(kind, offset):
    """采用成功后的节流初始化：刚加载的 offset 不算「有新字节要写」。

    不初始化的话，重启后第一次刷新会把「offset 从 0 涨到文件尾」当成一次大
    推进，白白重写一份内容相同的文件。
    """
    with app._usage_cache_lock:
        if offset > app._usage_cache_progress.get(kind, 0):
            app._usage_cache_progress[kind] = offset
        if offset > app._usage_cache_checkpointed.get(kind, 0):
            app._usage_cache_checkpointed[kind] = offset
        app._usage_cache_last_attempt = time.time()


def _usage_cache_adopt_snapshot(r, state, log_key, pricing, realm):
    """把 checkpoint 里对应 realm 的 snapshot 折叠装进 state；成功返回 True。

    调用方持有 _usage_snap_state_lock，并且只在 state 全新时调用：采用只把
    offset/tail 往前挪，折叠逻辑一行不动。

    闭窗口的边沿账（hits/hits_overflow）是这一份的必填项：旧版 checkpoint
    没有这两个键，会被拒 → 升级后第一次刷新重折一次（一次性代价，与
    v3→v4 缺小时表时的处置一致）。
    """
    entry = app._usage_cache_take("snapshot", r)
    if entry is None:
        return False
    position = app._usage_cache_position_ok(entry, log_key)
    if position is None:
        return False
    if entry.get("stats_key") != app._pricing_stats_key(pricing):
        with app._usage_cache_lock:
            app._usage_cache_stats_written[("snapshot", r)] = entry.get("stats_key") or ""
        return False
    if not app._usage_cache_fingerprints_ok(
            entry, app._pricing_used_unchanged(entry.get("pricing"), pricing),
            app._realm_inputs_key(realm)):
        return False
    snap = entry.get("snap")
    if not app._usage_cache_snapshot_ok(snap):
        return False
    days = entry.get("days")
    floor = entry.get("days_floor")
    if not app._usage_cache_days_ok(days, floor, app._usage_cache_snapshot_ok):
        return False
    hours_floor = entry.get("hours_floor_at")
    if hours_floor is not None and not app._usage_cache_number(hours_floor):
        return False
    hits = entry.get("hits")
    overflow = entry.get("hits_overflow")
    if not app._usage_cache_hits_ok(hits, overflow):
        return False
    if entry.get("pruned_stamp") != app._pruned_stamp_token():
        return False
    offset, tail = position
    state.update({"snap": snap, "offset": offset, "tail": tail,
                  "days": days, "days_floor": floor,
                  "hours_floor_at": app._hours_floor_on_adopt(days, hours_floor),
                  "hits": list(hits), "hits_overflow": overflow,
                  "pruned_stamp": wb_usage_io.pruned_stamp(app.USAGE_LOG),
                  "pruned_loaded": True,
                  # 「用到的价」记录跟着状态一起装进来：后续增量折叠继续往
                  # 这份记录里加，下一次判废拿它比对当前价表。
                  "pricing": app._copy_pricing_record(entry.get("pricing"))})
    app._usage_cache_note_adopted("snapshot", offset)
    return True


def _usage_cache_adopt_by_account(state, log_key):
    """by_account 折叠的采用；这一份没有价格/realm 指纹（折叠不读它们）。"""
    entry = app._usage_cache_take("by_account")
    if entry is None:
        return False
    position = app._usage_cache_position_ok(entry, log_key)
    if position is None:
        return False
    buckets = entry.get("buckets")
    if not app._usage_cache_buckets_ok(buckets):
        return False
    if entry.get("pruned_stamp") != app._pruned_stamp_token():
        return False
    offset, tail = position
    state.update({"buckets": buckets, "offset": offset, "tail": tail,
                  "pruned_stamp": wb_usage_io.pruned_stamp(app.USAGE_LOG),
                  "pruned_loaded": True})
    app._usage_cache_note_adopted("by_account", offset)
    return True


def _usage_cache_adopt_remaining(state, log_key):
    """剩余用量折叠的采用；同样没有价格/realm 指纹（折叠不读它们）。

    事件日志的位置在这里单独校验：它很小，位置对不上就整份放弃——冷读一遍
    两个文件比「先采用一半、再发现对不上」简单得多。
    每个 pair 还要过一遍 _pair_repair：旧版写出的缓冲按日志顺序排列，`at`
    可能回退几毫秒，这里统一整理成按 `at` 稳定排序的规范形态（有序的文件
    上它就是一次 O(n) 的核对）。整理不了的（负增量=坏数据）整份放弃。
    """
    entry = app._usage_cache_take("remaining")
    if entry is None or not app._usage_cache_remaining_ok(entry):
        return False
    position = app._usage_cache_position_ok(entry, log_key)
    if position is None:
        return False
    try:
        file_state = {"offset": entry["file"]["offset"],
                      "key": tuple(entry["file"]["key"]),
                      "tail": bytes.fromhex(entry["file"]["tail"])}
    except ValueError:
        return False
    if not app._log_resume_ok(file_state, app._usage_log_key(app.LIMIT_EVENTS_FILE),
                          app.LIMIT_EVENTS_FILE):
        return False
    offset, tail = position
    usage = {}
    for pair_key, pair in entry["usage"].items():
        uid, _, model = pair_key.partition("\x1f")
        buf = {"at": list(pair["at"]), "cum": list(pair["cum"]),
               "head": pair["head"], "base": pair["base"]}
        if not app._pair_repair(buf):
            return False
        usage[(uid, model)] = buf
    state["log"] = {"offset": offset, "key": tuple(entry["key"]), "tail": tail}
    state["file"] = file_state
    state["usage"] = usage
    state["events"] = [dict(event) for event in entry["events"]]
    state["keys"] = {(event["account"], event["model"], float(event["reset"]))
                     for event in state["events"]}
    app._usage_cache_note_adopted("remaining", offset)
    return True


def _usage_cache_adopt_analytics(realm, state, log_key, pricing, realm_inputs):
    """analytics all-time 折叠的采用；闭窗口的边沿账是必填项（见 snapshot 版）。"""
    entry = app._usage_cache_take("analytics", realm)
    if entry is None:
        return False
    position = app._usage_cache_position_ok(entry, log_key)
    if position is None:
        return False
    if entry.get("stats_key") != app._pricing_stats_key(pricing):
        with app._usage_cache_lock:
            app._usage_cache_stats_written[("analytics", realm)] = entry.get("stats_key") or ""
        return False
    if not app._usage_cache_fingerprints_ok(
            entry, app._pricing_used_unchanged(entry.get("pricing"), pricing),
            app._realm_inputs_key(realm_inputs)):
        return False
    maps = entry.get("maps")
    if not app._usage_cache_analytics_ok(maps):
        return False
    days = entry.get("days")
    floor = entry.get("days_floor")
    if not app._usage_cache_days_ok(days, floor, app._usage_cache_analytics_day_ok):
        return False
    max_at = entry.get("max_at")
    if not app._usage_cache_number(max_at):
        return False
    hits = entry.get("hits")
    overflow = entry.get("hits_overflow")
    if not app._usage_cache_hits_ok(hits, overflow):
        return False
    if entry.get("pruned_stamp") != app._pruned_stamp_token():
        return False
    offset, tail = position
    state.update({"maps": maps, "offset": offset, "tail": tail,
                  "days": days, "days_floor": floor, "max_at": max_at,
                  "hits": list(hits), "hits_overflow": overflow,
                  "pruned_stamp": wb_usage_io.pruned_stamp(app.USAGE_LOG),
                  "pruned_loaded": True,
                  "pricing": app._copy_pricing_record(entry.get("pricing"))})
    app._usage_cache_note_adopted("analytics", offset)
    return True


def _usage_cache_adopt_series(r, state, log_key, realm_inputs):
    """时间序列状态的采用；这一份只有 realm 指纹（折叠不算价）。"""
    entry = app._usage_cache_take("series", r)
    if entry is None or entry.get("history_days", 0) != state.get("history_days", 0):
        return False
    position = app._usage_cache_position_ok(entry, log_key)
    if position is None:
        return False
    realm_key = app._realm_inputs_key(realm_inputs)
    if realm_key is None or entry.get("realm_inputs") != realm_key:
        return False
    days = entry.get("days")
    floor = entry.get("days_floor")
    if not app._usage_cache_days_ok(days, floor, app._usage_cache_series_bucket_ok):
        return False
    max_at = entry.get("max_at")
    if not app._usage_cache_number(max_at):
        return False
    credits = entry.get("credits")
    if not app._usage_cache_credits_ok(credits):
        return False
    minutes = entry.get("minutes")
    if not app._usage_cache_series_minutes_ok(minutes):
        return False
    minutes_from = entry.get("minutes_from")
    if minutes_from is not None and not app._usage_cache_number(minutes_from):
        return False
    hits = entry.get("hits")
    overflow = entry.get("hits_overflow")
    if not app._usage_cache_hits_ok(hits, overflow):
        return False
    if entry.get("pruned_stamp") != app._pruned_stamp_token():
        return False
    if minutes is None:
        # 旧版 checkpoint（没有分钟环这个键）：这一份状态是能用的（日/小时桶
        # 与 credits 都在），只是分钟环要从采用点之后才开始折。把完整线记成
        # 采用时的 max_at——前缀里所有行的 at 都 <= 它，所以起点晚于它的窗口
        # 只碰得到之后折进来的行，环对它们是完整的；早于它的窗口一律退回
        # 整段扫描（见 _series_slice_minutes）。
        minutes = []
        minutes_from = max_at
    offset, tail = position
    state.update({"days": days, "days_floor": floor, "max_at": max_at,
                  "credits": credits, "offset": offset, "tail": tail,
                  "minutes": app._usage_cache_minutes_state(minutes),
                  "minutes_from": minutes_from,
                  "hits": list(hits), "hits_overflow": overflow,
                  "pruned_stamp": wb_usage_io.pruned_stamp(app.USAGE_LOG),
                  "pruned_loaded": True})
    app._usage_cache_note_adopted("series", offset)
    return True


def _usage_cache_days_copy(days, copy_bucket):
    """日桶表的深拷贝（序列化在锁外做，桶必须和活状态脱钩）。"""
    return {key: copy_bucket(bucket) for key, bucket in (days or {}).items()}


def _copy_series_day(bucket):
    """一个时间序列日桶的深拷贝（含 hours 子表）。"""
    copy = dict(bucket)
    copy["hours"] = {h: dict(sub) for h, sub in (bucket.get("hours") or {}).items()}
    return copy


def _copy_snapshot_day(bucket):
    """一个窗口半日桶的深拷贝（含 hours 子表，见 _usage_hour_bucket）。"""
    copy = app._copy_usage_snapshot(bucket)
    hours = bucket.get("hours")
    if hours is not None:
        copy["hours"] = {h: app._copy_usage_snapshot(sub)
                         for h, sub in hours.items()}
    return copy


def _usage_cache_minutes_copy(minutes):
    """分钟环的落盘形态：按分钟升序的 [分钟, 8 个数字] 行。

    形状与内存里的字典桶不同（键换成行首的整数、字段名省掉），这是刻意的
    体积预算：环最多 361 个桶（6 小时），字典形状每个桶 ~150 字节、满环要
    50KB 级，位置数组把每个桶压到 40~50 字节（本机真实数据实测 52）。形状
    差异只存在于落盘/加载这一层：加载端（_usage_cache_minutes_state）还原
    成与冷折完全一样的字典桶，切片与输出的字节不受影响。排序写出而不是按
    插入顺序，是为了让文件内容与折叠顺序无关（冷折与「采用后再折」写出的
    这份字节一致）。状态里没有环（不该发生，但落盘不靠断言）时写 null：
    加载端按「环不完整」处理。
    """
    if minutes is None:
        return None
    rows = []
    for key in sorted(minutes or {}):
        bucket = minutes[key]
        rows.append([int(key)] + [bucket.get(field)
                                  for field in app._SERIES_MINUTE_FIELDS])
    return rows


def _usage_cache_snapshot_entry(realm, state):
    """一份 snapshot 状态的 JSON 形态；不适合落盘时返回 None。

    只写「折叠成功过」的状态：错误路径会把 offset 归零，这里直接跳过——
    offset 为 0 的缓存没有任何加速作用，写进去只会让加载端白校验一遍。
    """
    offset = state.get("offset") or 0
    tail = state.get("tail")
    if offset <= 0 or not isinstance(tail, bytes) or state.get("snap") is None:
        return None
    # 「用到的价」记录（T15；见「用到的价」状态指纹一节）：形状不合格就不写。
    # 记录为 None（总开关关着 / 价表读不出来）时也跳过——那份折叠没读任何价，
    # 落盘没有任何加速作用（采纳端只认「记录也是 None」这一种一致）。
    record = state.get("pricing")
    if not app._pricing_record_ok(record):
        return None
    realm_inputs = state.get("realm")
    realm_key = app._realm_inputs_key(realm_inputs)
    if realm_key is None:
        return None
    if not app._realm_fold_reproducible(realm_inputs[1]):
        # 这次折叠的归属冷进程复现不了（见 _realm_fold_reproducible）：写下去
        # 会被按新归属当成有效。宁可这次不写，等池就绪/重载后再写。
        return None
    entry = {"realm": realm, "offset": offset,
            "key": list(state["key"] or (0, 0, 0)), "tail": tail.hex(),
            # 记录的深拷贝在锁内做，序列化在锁外做（同下面几份深拷贝）。
            "pricing": app._copy_pricing_record(record), "realm_inputs": realm_key,
            "stats_key": state.get("stats_key"),
            # 深拷贝在锁内做，序列化在锁外做（见 _usage_cache_collect）。
            "snap": app._copy_usage_snapshot(state["snap"]),
            # 按日分桶的窗口半：与 all-time 半同一次扫描折出来的，位置也
            # 跟着同一条 offset/tail 校验，不另设一套。日桶里还挂着小时
            # 子表（T9 的小时层），深拷贝必须跟着一起做。
            "days": app._usage_cache_days_copy(state.get("days"),
                                           app._copy_snapshot_day),
            "days_floor": state.get("days_floor"),
            # 小时层的剪枝线（见 _hours_cover）：缺了它重启后的小时层要么
            # 不折（None 直接挡住 _usage_hour_bucket），要么服务了被剪过的
            # 天——两者都不对，所以它和日桶一起落盘。
            "hours_floor_at": state.get("hours_floor_at"),
            # 闭窗口的边沿账（见 _closed_window_hit_record）：直到某刻没有行
            # 落在整秒上的证明。旧版 checkpoint 没有这两个键，采用端因此
            # 拒整份、升级后一次性重折。
            "hits": list(state["hits"]),
            "hits_overflow": bool(state["hits_overflow"])}
    pruned_token = app._pruned_stamp_token()
    if pruned_token is not None:
        entry["pruned_stamp"] = pruned_token
    return entry


def _usage_cache_by_account_entry(state):
    """by_account 折叠的 JSON 形态；同上，只写折叠成功过的。"""
    offset = state.get("offset") or 0
    tail = state.get("tail")
    buckets = state.get("buckets")
    if offset <= 0 or not isinstance(tail, bytes) or not isinstance(buckets, dict):
        return None
    entry = {"offset": offset, "key": list(state["key"] or (0, 0, 0)),
            "tail": tail.hex(),
            # 深拷贝：序列化在锁外做，桶里的 models 必须和活状态脱钩。
            "buckets": {k: dict(v, models=dict(v.get("models") or {}))
                        for k, v in buckets.items()}}
    pruned_token = app._pruned_stamp_token()
    if pruned_token is not None:
        entry["pruned_stamp"] = pruned_token
    return entry


def _usage_cache_remaining_entry(state):
    """剩余用量折叠的 JSON 形态；同上，只写折叠成功过的。

    两份位置都要带上：usage.jsonl 的（加载端靠 _usage_cache_position_ok
    校验）和事件日志的（很小，加载端整份比对）。缓冲以 "uid\\x1fmodel" 为
    键——JSON 的对象键只能是字符串。
    """
    log = state.get("log") or {}
    file_slot = state.get("file") or {}
    events = state.get("events")
    usage = state.get("usage")
    offset = log.get("offset") or 0
    tail = log.get("tail")
    if offset <= 0 or not isinstance(tail, bytes):
        return None
    if not isinstance(events, list) or not isinstance(usage, dict):
        return None
    buffers = {}
    for (uid, model), pair in usage.items():
        if not isinstance(pair, dict):
            return None
        buffers["%s\x1f%s" % (uid, model)] = {
            "at": list(pair.get("at") or ()),
            "cum": list(pair.get("cum") or ()),
            "head": int(pair.get("head") or 0),
            "base": int(pair.get("base") or 0),
        }
    return {"offset": offset, "key": list(log.get("key") or (0, 0, 0)),
            "tail": tail.hex(),
            "file": {"offset": int(file_slot.get("offset") or 0),
                     "key": list(file_slot.get("key") or (0, 0, 0)),
                     "tail": (file_slot.get("tail") or b"").hex()},
            "events": [dict(event) for event in events],
            "usage": buffers}


def _usage_cache_analytics_entry(realm, state):
    """analytics all-time 折叠的 JSON 形态；同上。"""
    offset = state.get("offset") or 0
    tail = state.get("tail")
    if offset <= 0 or not isinstance(tail, bytes):
        return None
    record = state.get("pricing")
    if not app._pricing_record_ok(record):
        return None          # 同 snapshot：「用到的价」记录不合格就不写
    realm_inputs = state.get("realm")
    realm_key = app._realm_inputs_key(realm_inputs)
    if realm_key is None:
        return None
    if not app._realm_fold_reproducible(realm_inputs[1]):
        return None          # 同 snapshot：这次折叠的归属冷进程复现不了
    entry = {"realm": realm, "offset": offset,
            "key": list(state["key"] or (0, 0, 0)), "tail": tail.hex(),
            "pricing": app._copy_pricing_record(record), "realm_inputs": realm_key,
            "stats_key": state.get("stats_key"),
            "maps": app._copy_analytics_all_time(state["maps"]),
            "days": app._usage_cache_days_copy(state.get("days"),
                                           app._copy_analytics_window_maps),
            "days_floor": state.get("days_floor"),
            # 折过的最大 at：小时层靠它判断 until 有没有切掉桶里的行。
            "max_at": state.get("max_at") or 0,
            # 闭窗口的边沿账（见 _closed_window_hit_record）：旧版 checkpoint
            # 没有这两个键，采用端因此拒整份、升级后一次性重折。
            "hits": list(state["hits"]),
            "hits_overflow": bool(state["hits_overflow"])}
    pruned_token = app._pruned_stamp_token()
    if pruned_token is not None:
        entry["pruned_stamp"] = pruned_token
    return entry


def _usage_cache_series_entry(realm, state):
    """时间序列状态的 JSON 形态；同上，只写折叠成功过的。

    这一份最大（日桶 + 24 小时子桶 × 保留天数），所以深拷贝只拷桶本身，
    credit 缓冲是 dict 列表、直接浅拷外层。分钟环再压一层：落盘用位置数组
    而不是字典桶（见 _usage_cache_minutes_copy），满环 361 个桶也就 10KB
    量级（本机实测每桶 52 字节），字典形状会平白多出几十 KB。
    """
    offset = state.get("offset") or 0
    tail = state.get("tail")
    if offset <= 0 or not isinstance(tail, bytes):
        return None
    realm_key = app._realm_inputs_key(state.get("realm"))
    if realm_key is None:
        return None
    entry = {"realm": realm, "offset": offset,
            "key": list(state["key"] or (0, 0, 0)), "tail": tail.hex(),
            "realm_inputs": realm_key,
            "days": app._usage_cache_days_copy(state.get("days"), app._copy_series_day),
            "history_days": state.get("history_days", 0),
            "days_floor": state.get("days_floor"),
            "max_at": state.get("max_at") or 0,
            "credits": [dict(item) for item in (state.get("credits") or [])],
            "minutes": app._usage_cache_minutes_copy(state.get("minutes")),
            "minutes_from": state.get("minutes_from"),
            # 闭窗口的边沿账（见 _closed_window_hit_record）：旧版 checkpoint
            # 没有这两个键，采用端因此拒整份、升级后一次性重折。
            "hits": list(state["hits"]),
            "hits_overflow": bool(state["hits_overflow"])}
    pruned_token = app._pruned_stamp_token()
    if pruned_token is not None:
        entry["pruned_stamp"] = pruned_token
    return entry


class _lock_if_free(object):
    """Hold `lock` if it is free right now; `as` gives whether it was taken."""

    def __init__(self, lock):
        self.lock = lock
        self.held = False

    def __enter__(self):
        self.held = self.lock.acquire(blocking=False)
        return self.held

    def __exit__(self, *exc):
        if self.held:
            self.lock.release()
        return False


def _usage_cache_collect_kind(kind):
    """逐把取一类状态，做锁外可序列化的深拷贝；返回 (entries, offset) 或 None。

    每次只取一类：写盘路径按类分别调用，只重写「有推进的那一类」。状态各自
    加锁、各自拷贝，各类之间不强求同一个瞬间：加载端对每份分别校验 offset/
    tail/指纹，一份新一份旧也各自成立。锁是逐把拿、随即放开的，不存在嵌套
    ——写盘路径不能制造「snapshot -> analytics」这样的锁序边。

    entries 为空（状态都归零/不可复现）时返回 None：没得写就不写，等下一次
    折叠成功再落盘。offset 是该类各 realm 状态里的最远位置。

    状态锁只做非阻塞尝试：拿不到（别的线程正在这把锁里全量重折）同样返回
    None，这一类留到下次再写。全量重折会在锁里扫完整个日志（GB 级日志要几十
    分钟），而调用方持着 _usage_cache_write_lock、往往还持着自己视图的缓存锁
    （如 _byacct_lock）——阻塞等待会把别的视图一起拖死（面板 by-account 524）。
    """
    if kind == "snapshot":
        entries = []
        done = 0
        pricing_off = False
        pricing_disabled = not wb_pricing.pricing_enabled()
        with app._lock_if_free(app._usage_snap_state_lock) as held:
            if not held:
                return app._usage_cache_mark_reason(kind, app._USAGE_CACHE_BUSY)
            for realm, state in app._usage_snap_state.items():
                # 总开关关着时这份折叠没有价记录，写出去也不会被采纳端采用。
                # 只跳过确实因开关关闭而缺少 pricing 的状态；价表读取失败等
                # 其他原因仍按不可序列化上报。
                if pricing_disabled and state.get("pricing") is None:
                    pricing_off = True
                    continue
                entry = app._usage_cache_snapshot_entry(realm, state)
                if entry is not None:
                    entries.append(entry)
                    done = max(done, state["offset"])
        if entries:
            return entries, done
        return app._usage_cache_mark_reason(
            kind, app._USAGE_CACHE_PRICING_OFF if pricing_off
            else app._USAGE_CACHE_UNSERIALISABLE)
    if kind == "by_account":
        with app._lock_if_free(app._byacct_state_lock) as held:
            if not held:
                return app._usage_cache_mark_reason(kind, app._USAGE_CACHE_BUSY)
            entry = app._usage_cache_by_account_entry(app._byacct_state)
            if entry is None:
                return app._usage_cache_mark_reason(kind, app._USAGE_CACHE_UNSERIALISABLE)
            return [entry], app._byacct_state["offset"]
    if kind == "analytics":
        entries = []
        done = 0
        pricing_off = False
        pricing_disabled = not wb_pricing.pricing_enabled()
        with app._lock_if_free(app._analytics_state_lock) as held:
            if not held:
                return app._usage_cache_mark_reason(kind, app._USAGE_CACHE_BUSY)
            for realm, state in app._analytics_state.items():
                if pricing_disabled and state.get("pricing") is None:
                    pricing_off = True
                    continue
                entry = app._usage_cache_analytics_entry(realm, state)
                if entry is not None:
                    entries.append(entry)
                    done = max(done, state["offset"])
        if entries:
            return entries, done
        return app._usage_cache_mark_reason(
            kind, app._USAGE_CACHE_PRICING_OFF if pricing_off
            else app._USAGE_CACHE_UNSERIALISABLE)
    if kind == "series":
        entries = []
        done = 0
        with app._lock_if_free(app._series_state_lock) as held:
            if not held:
                return app._usage_cache_mark_reason(kind, app._USAGE_CACHE_BUSY)
            for realm, state in app._series_state.items():
                entry = app._usage_cache_series_entry(realm, state)
                if entry is not None:
                    entries.append(entry)
                    done = max(done, state["offset"])
        return (entries, done) if entries else app._usage_cache_mark_reason(
            kind, app._USAGE_CACHE_UNSERIALISABLE)
    if kind == "remaining":
        with app._lock_if_free(app._remaining_state_lock) as held:
            if not held:
                return app._usage_cache_mark_reason(kind, app._USAGE_CACHE_BUSY)
            entry = app._usage_cache_remaining_entry(app._remaining_state)
            if entry is None:
                return app._usage_cache_mark_reason(kind, app._USAGE_CACHE_UNSERIALISABLE)
            return [entry], entry["offset"]
    return None


def _usage_cache_write_kind(kind, entries):
    """原子写一类状态的 checkpoint：同目录临时文件 + os.replace。

    直接在目标文件上写，崩在中间会留下半份 JSON；加载端虽然能识别（解析失败
    按没有缓存处理），但一份完整的旧文件更省事。不 fsync：这是一份加速件，
    掉电后写坏或丢掉的，加载端一律当没有缓存，不值得为它多刷一次盘。

    不排序键：checkpoint 里 dict 的键顺序就是折叠时的插入顺序（先出现的先
    排），加载回来必须与冷启动逐字节一致——响应的 JSON 字节里键序是可见的，
    而冷启动折叠出的顺序正是这份插入顺序。排序只留给 _object_digest() 那种
    「只要内容一样就算一样」的指纹。

    盘上「本进程还没碰过」的 realm 条目原样保留：一类里按 realm 分条目，
    写盘只重写活跃 realm 的那些；不保留的话，重启后先折的 realm 触发一次写盘
    就会把别的 realm 的旧条目整份清掉，那些 realm 下次请求只能重折（真机
    实测：重启后先请求 realm=all 再请求 realm=intl，intl 重折 15s）。保留的
    条目仍要过加载端的逐条校验，位置/指纹对不上照样被拒——宁可多扫一次。
    """
    if kind in ("snapshot", "analytics", "series"):
        live_realms = {entry.get("realm") for entry in entries}
        with app._usage_cache_lock:
            old = app._usage_cache_read_kind(kind) or []
        keep = [e for e in old
                if isinstance(e, dict) and e.get("realm") not in live_realms]
        if keep:
            entries = list(entries) + keep
    payload = {"schema": app._USAGE_CACHE_SCHEMA, "kind": kind,
               "written_at": time.time(), "entries": entries}
    path = app._usage_cache_kind_path(kind)
    # 临时文件名带 pid：蓝绿切换时新旧槽位共享同一个 usage 目录、且会同时
    # 存活约 300 秒，固定名（path + ".tmp"）会让两个进程互相截断临时文件。
    tmp = "%s.%d.tmp" % (path, os.getpid())
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _usage_cache_signature_pending(kind):
    """同 offset 下统计口径是否已变化；首次没有旧签名时不强制写盘。"""
    if kind not in ("snapshot", "analytics"):
        return False
    states, lock = ((app._usage_snap_state, app._usage_snap_state_lock)
                    if kind == "snapshot" else (app._analytics_state, app._analytics_state_lock))
    with app._lock_if_free(lock) as held:
        if not held:
            return False
        with app._usage_cache_lock:
            for realm, state in states.items():
                signature = state.get("stats_key")
                if (signature and (kind, realm) in app._usage_cache_stats_written
                        and app._usage_cache_stats_written[(kind, realm)] != signature):
                    return True
    return False


def _usage_cache_maybe_save(kind, offset):
    """一次折叠成功后，按节流阈值决定要不要把「有推进的类」落盘。

    调用点必须在状态锁之外：这里要逐把取状态，在状态锁里再取别的状态锁
    会构成锁序环（snapshot -> analytics 与反向同时存在）。任何异常都吞掉——
    落盘失败只损失一次加速，不能影响这次刷新。

    写盘按类分开（v4）：没推进的类连文件都不重写——旧布局里一份文件装五类，
    任何一类推进都要整份重写；现在单视图进程只重写自己那一类的几十 KB。

    写哪几类：字节阈值到点的类（progress - checkpointed >= min_bytes）里，写
    调用方那一类（它刚折完，状态最新）和真正推进过的类；计时器到点而没有任何
    类到字节阈值时，写所有推进过的类。字节阈值设成 0（测试/探针的强制写）时
    「到点」对所有折过的类都成立，过滤器把没推进过的那些留在原地——旧布局里
    它们的内容与盘上逐字节相同，重写只是写放大。
    """
    if not app._usage_cache_enabled():
        return False
    wrote = False
    signature_pending = app._usage_cache_signature_pending(kind)
    try:
        # 串行化整段写盘：两个请求线程可能同时判定「该写」。临时文件名虽然已
        # 按 pid 区分（见 _usage_cache_write_kind），但同进程的两个写者仍会撞
        # 同一个临时文件，所以写盘整体串行。等锁的一方在锁里会重新判定一遍，
        # 第一个写者已经把 checkpointed 推上去，于是它多半直接返回。
        with app._usage_cache_write_lock:
            now = time.time()
            with app._usage_cache_lock:
                if offset > app._usage_cache_progress.get(kind, 0):
                    app._usage_cache_progress[kind] = offset
                min_bytes = app._usage_cache_min_bytes()
                min_seconds = app._usage_cache_min_seconds()
                due_kinds = [k for k in app._usage_cache_progress
                             if app._usage_cache_progress.get(k, 0)
                             - app._usage_cache_checkpointed.get(k, 0) >= min_bytes]
                # 计时器分支只在**确有推进**时才允许触发：进度没动时写出的
                # 是一份与上次逐字节相同的 checkpoint，纯写放大——面板开着
                # 就每 900s 白写一份 120KB（复现见套件 [7]）。空闲重写对
                # 「重启后免冷扫」没有任何贡献，只有日志增长才值得落盘。
                advanced = [k for k in app._usage_cache_progress
                            if app._usage_cache_progress.get(k, 0)
                            > app._usage_cache_checkpointed.get(k, 0)]
                if signature_pending and kind not in due_kinds:
                    due_kinds.append(kind)
                if not due_kinds and (not advanced
                                      or (now - app._usage_cache_last_attempt)
                                      < min_seconds):
                    return False
                # 记「尝试」而不是「成功」：只读文件系统上失败会一直成立，
                # 不退避的话每次刷新都去试写一遍。
                app._usage_cache_last_attempt = now
                write_kinds = [k for k in due_kinds
                               if k == kind or k in advanced] or advanced
            # 某一类收集不出东西（状态归零/归属不可复现）就跳过它：其余类照常
            # 落盘，互不牵连——这是拆文件的意义所在。
            for advanced_kind in write_kinds:
                try:
                    collected = app._usage_cache_collect_kind(advanced_kind)
                    if collected is None:
                        # 收集不到就跳过（锁被占 / 状态不可序列化）是设计，但
                        # 必须留痕并登记补写：静默跳过会让某一类连续几天不落盘
                        # ———现场只有 CPU 高，重启后又从旧 offset 全量重折。
                        # 两种原因要能分开：锁被占补写能自愈，「状态不可序列化」
                        # 补写永远治不好，排障方向完全不同。
                        app._usage_cache_note_skip(
                            advanced_kind,
                            app._usage_cache_collect_reason.get(advanced_kind)
                            or app._USAGE_CACHE_BUSY)
                        continue
                    entries, done = collected
                    app._usage_cache_write_kind(advanced_kind, entries)
                except Exception as exc:
                    app.log("usage aggregate cache write failed (%s): %s: %s"
                        % (advanced_kind, type(exc).__name__, exc),
                        level="WARN", tag="usage")
                    app._usage_cache_note_skip(
                        advanced_kind, why=type(exc).__name__ + ": " + str(exc))
                    continue
                if advanced_kind in ("snapshot", "analytics"):
                    with app._usage_cache_lock:
                        for entry in entries:
                            signature = entry.get("stats_key")
                            if signature:
                                app._usage_cache_stats_written[
                                    (advanced_kind, entry.get("realm"))] = signature
                app._usage_cache_clear_retry(advanced_kind)
                wrote = True
                with app._usage_cache_lock:
                    if done > app._usage_cache_checkpointed.get(advanced_kind, 0):
                        app._usage_cache_checkpointed[advanced_kind] = done
    except Exception as exc:
        app.log("usage aggregate cache write failed: %s: %s"
            % (type(exc).__name__, exc), level="WARN", tag="usage")
    return wrote
