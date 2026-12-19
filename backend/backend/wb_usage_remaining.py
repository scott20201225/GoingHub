"""Remaining quota estimates and observation windows. See wb_proxy for runtime composition."""

import bisect
import json
import os
import threading
import time
import wb_accounts
import wb_catalog
import wb_ledger
import wb_settings
import wb_time


def initialize(runtime):
    global app
    app = runtime
    # ---------------------------------------------------------------------------
    # Remaining usage estimate
    #
    # 上游给「账号 × 模型」的免费额度是一个 24 小时窗口：窗口被用满时 429（code
    # 6004）会带上重置墙钟（intl「usage will reset at …」/ cn「将在 … 重置」），
    # 到点计数归零、额度回满。实测（2026-10-10 的 34k 行日志）：重置时刻过后几秒
    # 就又开始整额消耗（f793acc1 在 00:50:16 重置，00:50:26 起正常出流），所以
    # 「窗口起点 = 重置时刻」；把 429 那一刻往前 24h 的用量加总，跨账号得到高度
    # 一致的数字（deepseek-v4.1-flash 7 个样本 179.7M~201.0M，hy4-preview-f 两个
    # intl 样本 20.5M/22.1M），也就是该模型窗口预算的估计值——这个数字上游不给，
    # 只能在账号真的撞线时反推。
    #
    # 数据有两个来源，合并去重（键 = 账号 + 模型 + 重置时刻）：
    #   - usage/limit-events.jsonl：撞线发生的那一刻由请求路径记下（note_limit_
    #     event），带账号、模型、重置时刻与样本。**必须实时记**：一次请求的重试
    #     循环可能接连撞好几个账号，但只有最后那个账号会留下一条带账号归属的
    #     429 用量行，其余账号的撞线只在 syslog 里出现过；
    #   - usage.jsonl 里带账号的 429 行：本功能上线前就存在的历史由它补出预算，
    #     新部署时也能兜住事件文件写失败的场合。
    # 样本 = 重置前 24h 内该账号在该模型上的成功用量（429 行自身不算用量）；
    # 查询时按区域聚合（先按账号平均、再跨账号平均）得预算，再对每个账号算
    # 「自窗口起点以来的用量」：剩余 = 预算 − 已用。
    # 还在冷却（重置时刻在未来）的组合窗口已用满，剩余记 0；没有撞线记录（或记录
    # 已过期、锚不住当前窗口）的组合没有已知的重置时刻，按最近 24h 用量保守估计
    # （窗口起点必然落在最近 24h 内，所以这是剩余量的下界），并在载荷里标 estimated
    # 供面板区分。
    #
    # 分段记账：撞线后，那个窗口的记账在撞线处截断（撞线时刻之后的行不再计入——
    # 上游已经拒收，残留的行不算这个窗口的消耗）；恢复时刻起新窗口重新记账，旧
    # 窗口的用量不得计进新窗口的已用。窗口起点优先取链上上一个重置时刻（两个重置
    # 时刻相隔不到 24h 时才是同一个窗口链），否则取重置时刻 − 24h——实测窗口锚定
    # 比「固定 24h 链」复杂（有 48h+ 的空档），所以只用上游给的重置时刻这一个事实。
    # 载荷里每行带 segments（每段 start/end/used，截断段标 capped），面板按
    # 「上段 + 本段」呈现；预算样本同样按段截断（链式撞线时样本从上一个重置时刻
    # 起算，旧窗口的用量不进新窗口的样本）。
    #
    # 锚点来源除事件日志外还有凭证档的 model_caps（持久化，见 wb_accounts）：本次
    # 进程没撞过线（日志丢失/被裁）但磁盘上有记录时，冷却、窗口起点与截断点照它算。
    #
    # 按需过滤：昨天或今天没消耗过的模型不参与剩余用量计算（判定见
    # _remaining_activity_floor；撞线锚点本身算消耗证据，冷却中的组合不因旧行被裁
    # 掉就消失）。预算样本不因过滤而丢弃——它要撞线才学得到，载荷里标 active=False
    # 让面板把它标成「未参与」而不是整条消失（否则每次跨零点面板都抖）。
    # 按模型的总剩余 = 可用组的剩余之和：跨账号按 (区域, 模型) 汇总，冷却/已满的
    # 组记 0（不参与减法、不把别的组拉低），没有预算的组计入 unknown 不计数。
    #
    # 按天持久化 + 近 3 天加权（estimate-daily.json）：样本按撞线当天的本地日期
    # 分桶，估算是最近 3 天的加权平均（今天 6 / 昨天 3 / 前天 1，就近高权重，只在
    # 有样本的天之间归一；某组合 3 天内没有样本就没有预算）。今天用内存里的事件
    # 现算；更早的天在跨天时归档进文件、之后直接读——「调昨天的数据不重新计算」。
    # 归档发生在构建载荷时发现本地日期变了（或重启后第一次构建）的那一刻：把刚
    # 过去的那天算成 {预算, 分段} 合并进文件（该天已在文件里就不覆盖，幂等）。
    # 文件里每天的预算是当天样本「先按账号平均、再跨账号平均」的 {avg,min,max,n}；
    # 分段是每个 (账号, 模型) 的 pre（当天截断前用量）/ post（当天截断后用量），
    # 满足 pre + post == 当天该组合的用量（用户要的「今日截断前 / 截断后」两个数，
    # 调昨天的数据不用再算）。保留：预算留最近 3 天（与估算窗口一致），分段只留
    # 最近 2 天（用户要求「仅保留到第二天」，多留一天防跨天边界）。
    # 归档的计算在状态锁内做（要读事件表与用量缓冲），文件写盘在锁外（与
    # checkpoint 同款理由：写盘在状态锁里会构成锁序环）。
    #
    # 查询侧不做重复计算：
    #   - 每个 (账号, 模型) 的用量缓冲是**时间戳 + 累计和**两个列表，窗口
    #     求和是两次二分 + 一次相减（O(log n)），不是每次查询把上万行重新加一遍；
    #     每行只留时间戳与累计值（旧的 deque-of-tuple 是 tuple + 两个装箱数字），
    #     弱设备上省下的是实实在在的内存与遍历；
    #   - 载荷挂一个短 TTL（WB_REMAINING_TTL，默认 15 秒）——面板每 5 秒轮询一次，
    #     而数字只在用量或撞线发生时变，逐次重建是纯浪费。TTL 内直接返回上次算好的
    #     载荷，连日志尾部都不再扫；面板带 If-None-Match 轮询时命中 304，连那点
    #     JSON 也不再重传（校验符派生自缓存条目的构建时刻，与其它统计接口同款）。
    # ---------------------------------------------------------------------------
    app.LIMIT_WINDOW_SECONDS = 24 * 3600
    app.LIMIT_EVENTS_FILE = os.path.join(app.USAGE_DIR, "limit-events.jsonl")
    # 按天持久化的估算数据（每天的预算口径 + 每个组合的截断前后分段）。与事件
    # 日志一样必须跟随 --usage-dir：常量在 import 时按默认目录算过，漏掉它真机上
    # 会一直写 ENOENT（2026-10-10 实测 limit-events.jsonl 踩过同一个坑）。
    app.ESTIMATE_DAILY_FILE = os.path.join(app.USAGE_DIR, "estimate-daily.json")
    app._ESTIMATE_SCHEMA = 1
    # recent 的行偏移索引（页 = 日志尾部的第 N 页）。同样必须跟随 --usage-dir：
    # 常量在 import 时按默认目录算过，漏掉它换目录后索引会写到旧目录去。
    app.RECENT_INDEX_FILE = os.path.join(app.USAGE_DIR, "usage-recent-index.json")
    # 估算窗口的权重：今天 6 / 昨天 3 / 前天 1，就近高；只在有样本的天之间归一
    # （某天没样本就跳过）。
    app._ESTIMATE_WEIGHTS = (6, 3, 1)
    # 保留：预算留最近这么多天（与估算窗口一致，多留无用——估算读不到）；分段
    # 只留最近 _ESTIMATE_SEGMENT_DAYS 天（用户要求「仅保留到第二天」，多留一天
    # 防跨天边界），更早的天删掉 segments 字段、预算保留到窗口外一天才整条删。
    app._ESTIMATE_KEEP_DAYS = len(app._ESTIMATE_WEIGHTS)
    app._ESTIMATE_SEGMENT_DAYS = 2
    # 缓冲多留 2h：查询侧的窗口起点最远只能到 now-24h，留出余量避免边界丢行。
    app._REMAINING_KEEP_SECONDS = 26 * 3600
    # 事件只留最近这么多条：预算估计吃的是近期样本，几十条足够，封顶防日志异常
    # 时无界增长（每条只记数字与 uid/model，一千条不到 200KB）。文件本身不裁剪，
    # 冷启动全读一遍也就几十毫秒。
    app._REMAINING_MAX_EVENTS = 1000
    # 载荷缓存时长（秒）。比面板的 5 秒轮询长、远短于其它统计接口的 900 秒统计 TTL：
    # 数字最多滞后这么久，但一轮重建能服务好几轮轮询。
    app._REMAINING_TTL = float(os.environ.get("WB_REMAINING_TTL", 15))
    app._remaining_state = {
        "events": [],          # 事件列表，src 标来源（file / log）
        "keys": set(),         # (账号, 模型, 重置时刻) 去重
        "usage": {},           # (uid, model) -> _pair_buffer() 的 {at,cum,head,base}
        "log": {"offset": 0, "key": None, "tail": b""},      # usage.jsonl 的续读位
        "file": {"offset": 0, "key": None, "tail": b""},     # limit-events.jsonl 的
        # 内存字段（不进 checkpoint，schema 不动）：事件表当前覆盖到哪个本地日，
        # 跨天归档的触发依据。重启后为空 -> 第一次构建按「刚过去的那天」试归档
        # 一次（幂等；数据不在就跳过），再置为今天。
        "day": "",
    }
    app._remaining_state_lock = threading.Lock()
    # 载荷缓存（与上面的折叠状态分开两把锁：重建要持状态锁做扫描，命中缓存不该等它）。
    app._remaining_cache = {"at": 0.0, "built_at": 0.0, "data": None}
    app._remaining_cache_lock = threading.Lock()
    # estimate-daily.json 的解析缓存：单键元组一次赋值（(路径, mtime_ns, size),
    # days），读侧不加锁也不会看到半份缓存；写盘路径主动换掉它，外部改动靠 stat
    # 变化发现。路径也在戳里：--usage-dir 换目录后不会被旧目录的戳骗过去。
    app._estimate_daily_cache = {"entry": ((None, None, None), {})}
    # 文件读-改-写串行锁：只在 _estimate_daily_sync() 里拿一次，且永远在状态锁
    # 之外（归档计算在状态锁内、写盘在锁外，同 checkpoint 的理由）。
    app._estimate_daily_lock = threading.Lock()
    # ---------------------------------------------------------------------------
    # 剩余用量优先调度（开关默认关，见 wb_settings.remaining_priority_enabled）
    #
    # 「快达到估计限额的 (账号, 模型) 先被交出」：估计剩余占预算的比例越小权重
    # 越高，分派侧（AccountPool._pick_remaining_first）只对权重 > 1 的组合做平滑
    # 加权轮询。分档而不是线性：面板上说得清（剩不到 30% 开始加权、5% 以内最重），
    # 测试里也钉得住确切数字。权重表由请求路径每请求推给池——数据方向与
    # apply_daily_* 一致，池不反向依赖本模块。
    # ---------------------------------------------------------------------------
    app._REMAINING_PRIORITY_BANDS = ((0.05, 4), (0.15, 3), (0.30, 2))
    app._free_models_cache = {"at": 0.0, "data": None}
    app._FREE_MODELS_TTL = 60.0


def _pair_buffer(state, key):
    """The (at, cum) buffers of one (account, model), created on demand.

    Two parallel lists instead of a deque of (at, tokens) tuples: window sums
    then cost two bisections plus one subtraction over `cum`, and appends stay
    O(1). Only the timestamps and the running sum are kept - a row's token
    count is never read again once it is folded into `cum`, so a third list
    would be pure memory. No new stdlib import either: the packaged runtime's
    trim contract (portable_runtime.REQUIRED_FILES) already vouches for
    bisect, while `array` is not in it (builtin on Windows, a shared extension
    elsewhere) - see tests/_test_release_assets.py.
    `head` is the first live index, `base` the token sum of everything trimmed
    away so far - `cum` keeps counting from the very first row ever buffered,
    so a range whose left edge falls on the first live entry has to subtract
    `base` instead of a predecessor.
    """
    buf = state["usage"].get(key)
    if buf is None:
        buf = state["usage"][key] = {"at": [], "cum": [], "head": 0, "base": 0}
    return buf


def _pair_append(buf, at, tokens):
    """Append one (at, tokens) sample, keeping the buffer sorted by `at`.

    The rows arrive in log order, but `at` is the request *completion* clock:
    two request threads finishing milliseconds apart can append out of order
    (the real log has a pair 4.96ms apart; the router's own checkpoint one
    0.47ms). `_range_sum` bisects these lists, so a single inversion would
    make the window sums skip or double-count whole stretches - the sorted
    insert (O(n) memmove on a pair that holds tens to hundreds of samples)
    is what keeps the bisection premise true. The common in-order append
    stays O(1) exactly as before.
    """
    # coerce: a log row is free text, and these buffers only ever hold numbers
    tokens = int(tokens)
    at = float(at)
    ats = buf["at"]
    if not ats or at >= ats[-1]:
        ats.append(at)
        buf["cum"].append((buf["cum"][-1] if buf["cum"] else 0) + tokens)
        return
    cum = buf["cum"]
    head = buf["head"]
    index = bisect.bisect_right(ats, at)
    if index < head:
        # The sample belongs before the dead prefix: compact it away first
        # (same absolute-base rule as _pair_trim), because the freshly folded
        # row is live by definition and must not land behind `head`.
        buf["base"] = cum[head - 1]
        del ats[:head]
        del cum[:head]
        buf["head"] = 0
        index = bisect.bisect_right(ats, at)
    ats.insert(index, at)
    # cum holds absolute prefix sums; every entry after the insert point
    # moves up by this sample's tokens.
    cum.insert(index, (cum[index - 1] if index else buf["base"]) + tokens)
    for i in range(index + 1, len(cum)):
        cum[i] += tokens


def _pair_repair(buf):
    """Canonicalize a (possibly out-of-order) pair buffer; False = unrepairable.

    A checkpoint written before this fix carries the buffers in log order,
    where `at` can regress by milliseconds (the router's own 674KB file does
    exactly that and was rejected whole). The loading side no longer demands
    an ordered list: this function stable-sorts the live region by `at` and
    rebuilds cum/head/base, so every (at, amount) pairing survives and each
    window sum equals the value recomputed on the sorted sequence. The dead
    prefix is physically dropped here (base keeps the absolute rule of
    _pair_trim's compaction), which leaves the state with exactly the live
    entries a cold fold would have. A negative amount (cum going backwards)
    is corrupt data: False makes the caller reject the entry and fall back
    to the cold fold.
    """
    at = buf["at"]
    cum = buf["cum"]
    head = buf["head"]
    if len(at) != len(cum) or not 0 <= head <= len(at):
        return False
    if head >= len(at):
        return False
    origin = cum[head - 1] if head else buf["base"]
    pairs = []
    prev = origin
    for i in range(head, len(cum)):
        amount = cum[i] - prev
        if amount < 0:
            return False
        pairs.append((at[i], amount))
        prev = cum[i]
    pairs.sort(key=lambda item: item[0])
    rebuilt_at = []
    rebuilt_cum = []
    total = origin
    for value, amount in pairs:
        rebuilt_at.append(value)
        total += amount
        rebuilt_cum.append(total)
    buf["at"] = rebuilt_at
    buf["cum"] = rebuilt_cum
    buf["head"] = 0
    buf["base"] = origin
    return True


def _pair_trim(buf, cutoff):
    """Drop entries older than `cutoff` (batched: the lists are compacted only
    when the dead prefix is big enough to pay for the memmove)."""
    at = buf["at"]
    while buf["head"] < len(at) and at[buf["head"]] < cutoff:
        buf["head"] += 1
    if buf["head"] > 512 and buf["head"] * 2 > len(at):
        # base 是「被裁掉前缀的累计和」的**绝对值**，不是增量：cum 从最早的一行
        # 累计、切片不重置，所以 cum[head-1] 已经把之前裁掉的都算进去了。写成
        # += 会让第二次压缩起把前缀重复计入，之后任何左端落在保留区之前的
        # 区间求和都会变成负数（真机上「上段」显示过 -1293.5M）。
        buf["base"] = buf["cum"][buf["head"] - 1]
        del at[:buf["head"]]
        del buf["cum"][:buf["head"]]
        buf["head"] = 0


def _range_sum(buf, lo, hi):
    """Tokens of one (account, model) with lo <= at <= hi. O(log n)."""
    if buf is None or buf["head"] >= len(buf["at"]):
        return 0
    at = buf["at"]
    j = bisect.bisect_left(at, lo, buf["head"])
    k = bisect.bisect_right(at, hi, buf["head"])
    if k <= j:
        return 0
    # cum 自最早的缓冲行累计；左端落到第一个存活条目时（j 在列表头），
    # 前面的累计值已被裁掉，只能拿 base 补回那段前缀。
    low = buf["cum"][j - 1] if j > 0 else buf["base"]
    return buf["cum"][k - 1] - low


def _range_sum_open(buf, lo, hi):
    """Tokens of one (account, model) with lo <= at < hi. O(log n).

    与 _range_sum 只差右端：日界用左闭右开（恰好落在午夜那一刻的行属于后一
    天），归档的当天用量与分段都按这个口径算，pre + post 的不变式在整秒边界
    上也不会多算一行。
    """
    if buf is None or buf["head"] >= len(buf["at"]):
        return 0
    at = buf["at"]
    j = bisect.bisect_left(at, lo, buf["head"])
    k = bisect.bisect_left(at, hi, buf["head"])
    if k <= j:
        return 0
    low = buf["cum"][j - 1] if j > 0 else buf["base"]
    return buf["cum"][k - 1] - low


def _merge_event(state, event, source):
    """Add one cap event, deduplicated by (account, model, reset).

    The first source to record a given cap wins: the request path's event is
    written the moment the 429 is handled, the log-derived one only appears
    when a scan reaches that row.
    """
    uid = str(event.get("account") or "")
    model = str(event.get("model") or "")
    try:
        reset = float(event.get("reset") or 0)
    except (TypeError, ValueError):
        return
    if not uid or not model or reset <= 0:
        return
    key = (uid, model, reset)
    if key in state["keys"]:
        return
    state["keys"].add(key)
    state["events"].append({
        "at": float(event.get("at") or 0), "reset": reset, "account": uid,
        "model": model, "realm": str(event.get("realm") or ""),
        "sample": int(event.get("sample") or 0), "src": source,
    })
    if len(state["events"]) > app._REMAINING_MAX_EVENTS:
        # 从头部丢弃时同步清去重键：丢掉的键将来重新出现（重放日志）会再被
        # 收进来，不会因为键还留着而被静默跳过。
        dropped = state["events"][: len(state["events"]) - app._REMAINING_MAX_EVENTS]
        del state["events"][: len(dropped)]
        for old in dropped:
            state["keys"].discard((old["account"], old["model"], old["reset"]))


def _drop_events(state, source):
    """Forget the events one source contributed (its file was rewritten)."""
    kept = [event for event in state["events"] if event["src"] != source]
    for event in state["events"]:
        if event["src"] == source:
            state["keys"].discard((event["account"], event["model"], event["reset"]))
    state["events"] = kept


def _window_sample(usage, uid, model, reset_at, at, start=None):
    """Usage of (uid, model) inside the window ending at `reset_at`.

    `start` 覆盖默认的窗口起点（重置时刻 − 24h）：链式撞线（上一个重置时刻
    落在 24h 之内）时窗口从上一个重置时刻起算，旧窗口的用量不进这个样本。
    """
    lo = reset_at - app.LIMIT_WINDOW_SECONDS if start is None else start
    return app._range_sum(usage.get((uid, model)), lo, at)


def _cap_anchor(entries, at, reset):
    """把一个撞线锚点（撞线时刻 at + 恢复时刻 reset）并进 entries。

    entries 以 reset 为键去重：同一个重置时刻从事件日志与凭证档各来一份时
    只算一个锚点；at 取两者中较晚的（这个窗口最后被观测到还在消耗的时刻，
    截断点宁晚勿早——截早了会漏掉真实计过量的行）。
    """
    try:
        at = float(at or 0)
        reset = float(reset or 0)
    except (TypeError, ValueError):
        return
    if reset <= 0:
        return
    old = entries.get(reset)
    if old is None or at > old["at"]:
        entries[reset] = {"at": at, "reset": reset}


def _cap_anchors(events, uid, model):
    """(账号, 模型) 的锚点表，来自事件日志里该组合的全部事件。"""
    entries = {}
    for event in events:
        if event["account"] == uid and event["model"] == model:
            app._cap_anchor(entries, event["at"], event["reset"])
    return entries


def _cap_window_start(entries, reset):
    """窗口起点：链上上一个重置时刻（落在 24h 内时），否则重置时刻 − 24h。

    上游的窗口锚定比「固定 24h 链」复杂（实测同组合的重置时刻有 48h+ 的空
    档），所以只用上游给的重置时刻这一个事实：上一个重置时刻落在 24h 窗口
    之内时它就是本窗口的起点（链式撞线，旧窗口的用量不得计进新窗口）；之
    外时窗口不超过 24h，起点取重置时刻 − 24h。
    """
    prev = 0.0
    for other in entries:
        if other < reset and other > prev:
            prev = other
    return max(prev, reset - app.LIMIT_WINDOW_SECONDS)


def _remaining_activity_floor(now):
    """「昨日 00:00」：本地时区里 now 所在日的前一天零点。

    参与剩余用量计算的判定下界（昨天或今天有消耗才算在用）。取整天边界而
    不是 now − 24h，因为需求写的是「昨日或当日」；同一天里这个下界不变，
    面板因此不会在轮询之间来回抖动。
    """
    return wb_time.midnight(now) - app.LIMIT_WINDOW_SECONDS


def _save_account_caps(account, model, reset_at):
    """把一个 6004 的恢复时刻写进凭证档（best-effort）。

    写盘失败只影响「重启后是否记得」，不影响本次请求——真正的停用由内存里的
    模型冷却负责，重启后的补挂交给 AccountPool.restore_model_caps()。
    """
    try:
        account.save(os.path.dirname(account.path) if account.path else app.ACCOUNTS_DIR)
    except Exception as exc:
        app.log("account %s: model cap write failed: %s" % (account.uid[:8], exc))


def note_limit_event(account, model, reset_at):
    """Record a model-scoped upstream cap as it happens (429 / code 6004).

    Called from the request path the moment the 429 is classified: the sample
    is computed against the usage fold refreshed right here, because the rows
    that led to the cap are already in the log but may not have been scanned
    yet. Everything is best-effort - a failure to record must never break the
    request that is already failing.
    """
    try:
        uid = getattr(account, "uid", "") or ""
        if not uid or not model or not reset_at:
            return
        at = time.time()
        with app._remaining_state_lock:
            app._remaining_refresh(app._remaining_state)
            anchors = app._cap_anchors(app._remaining_state["events"], uid, model)
            # 凭证档里的最近一次撞线（note_model_cap 还没记这次）也能锚住窗口
            # 起点：日志里没有上一个重置时刻时它是唯一的分段依据。
            cap = (getattr(account, "model_caps", None) or {}).get(model)
            if isinstance(cap, dict):
                app._cap_anchor(anchors, cap.get("at"), cap.get("reset"))
            sample = app._window_sample(app._remaining_state["usage"], uid, model,
                                    reset_at, at,
                                    app._cap_window_start(anchors, reset_at))
        event = {
            "at": at, "account": uid, "model": model,
            "realm": getattr(account, "realm", "") or "",
            "reset": float(reset_at), "sample": sample,
        }
        try:
            os.makedirs(app.USAGE_DIR, exist_ok=True)
            with wb_ledger.data_file(app.LIMIT_EVENTS_FILE, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(event, ensure_ascii=False) + "\n")
        except Exception as exc:
            app.log("limit event not persisted: %s" % exc)
        with app._remaining_state_lock:
            app._merge_event(app._remaining_state, event, "file")
    except Exception as exc:
        app.log("limit event not recorded: %s" % exc)


def _fold_remaining(row, state):
    """Fold one usage.jsonl row into the remaining-usage state.

    The row order is the log's append order, so the trim below can use each
    row's own `at` as "now": rows only ever get newer, and a row older than
    the retention window can never be needed again.
    """
    uid = row.get("account")
    model = row.get("model")
    if not uid or not model:
        return
    at = row.get("at") or 0
    if not at:
        return
    key = (uid, model)
    if row.get("status") == 429:
        reset = app.parse_rate_limit_reset(str(row.get("message") or ""))
        if reset is None:
            return
        # 样本按段截断：链式撞线时从上一个重置时刻起算（旧窗口的用量不进
        # 新窗口的样本），没撞过线时就是默认的重置时刻 − 24h。
        anchors = app._cap_anchors(state["events"], uid, model)
        app._merge_event(state, {
            "at": at, "reset": reset, "account": uid, "model": model,
            "realm": row.get("realm") or "",
            "sample": app._window_sample(state["usage"], uid, model, reset, at,
                                     app._cap_window_start(anchors, reset)),
        }, "log")
        return
    if row.get("error") or row.get("usage_missing"):
        return
    if app.row_outcome(row) == "client_aborted":
        return
    buf = app._pair_buffer(state, key)
    app._pair_append(buf, at, row.get("total_tokens") or 0)
    app._pair_trim(buf, at - app._REMAINING_KEEP_SECONDS)


def _remaining_refresh(state):
    """Fold both files' new rows into `state`; caller holds the state lock.

    Same pass rules as the other folds: an unreadable or rewritten file resets
    the contributions it fed instead of publishing a half-folded one. The
    usage log is folded first so the event journal's samples (computed against
    it at cap time) and the log-derived events describe the same buffers.

    A brand-new process asks the checkpoint first: the cold scan is the only
    cost here that grows with the log (a few MB a day), so restarting should
    not pay it again. Missing or stale -> fold from zero, as before.
    """
    if state["log"].get("key") is None:
        app._usage_cache_adopt_remaining(state, app._usage_log_key())
    for source, path in (("log", app.USAGE_LOG), ("file", app.LIMIT_EVENTS_FILE)):
        slot = state[source]
        log_key = app._usage_log_key(path)
        if not app._log_resume_ok(slot, log_key, path):
            # 文件被换掉/截短：这个来源的贡献全部作废，从零重折。
            # 只有「续读失败」才是线索（copytruncate 式轮转、或有人在服务
            # 运行时改/换过日志）；冷启动时 slot["key"] 本来就是 None，那不是
            # 事故，报了只会把真正的信号淹掉。
            folded_before = (slot.get("key") not in (None, (0, 0, 0))
                             and (slot.get("offset") or 0) > 0)
            if folded_before:
                app.log("remaining usage fold reset (%s, %s): log replaced or truncated, "
                    "folding from zero" % (source, path), level="WARN", tag="usage")
            state[source] = {"offset": 0, "key": log_key, "tail": b""}
            if source == "log":
                state["usage"].clear()
            app._drop_events(state, source)
        fold = (lambda row: app._fold_remaining(row, state)) if source == "log" \
            else (lambda row: app._merge_event(state, row, "file"))
        offset, error = app._scan_usage_from(state[source]["offset"], fold, path=path,
                                         skip_pruned=True)
        if error is None:
            state[source]["offset"] = offset
            state[source]["tail"] = app._log_tail_signature(offset, path)
        else:
            app.log("remaining usage fold failed (%s): %s" % (source, error))
            state[source] = {"offset": 0, "key": log_key, "tail": b""}
            if source == "log":
                state["usage"].clear()
            app._drop_events(state, source)


def _budget_means(per_account):
    """{账号: [样本]} -> {avg, min, max, n}：先按账号平均、再跨账号平均。

    一个账号反复撞线只算一个样本（它自己样本的均值），所以跨账号平均称的是
    账号而不是事件；min/max/n 都是账号均值的极值与个数（沿用既有口径）。
    """
    means = [int(round(sum(v) / float(len(v)))) for v in per_account.values()]
    return {"avg": int(round(sum(means) / float(len(means)))),
            "min": min(means), "max": max(means), "n": len(means)}


def _estimate_budget_entry_ok(entry):
    """归档文件里一天的口径：{avg,min,max,n} 都是数字且 n > 0 才算数。

    文件在数据目录里、可能被手改或半写坏：任何一项不合形状就跳过这一天，
    估算退化成「那天没样本」，绝不因此让载荷构建报错。
    """
    if not isinstance(entry, dict):
        return False
    if not app._usage_cache_int(entry.get("n")) or entry["n"] <= 0:
        return False
    return all(app._usage_cache_number(entry.get(field))
               for field in ("avg", "min", "max"))


def _estimate_day_keys(now):
    """估算窗口的日键，就近在前：[今天, 昨天, 前天]。"""
    return [app._local_day_key(app._local_midnight(now, days_back=back))
            for back in range(app._ESTIMATE_KEEP_DAYS)]


def _estimate_daily_stamp():
    """estimate-daily.json 的 (路径, mtime_ns, size)；文件不在时后两项为 None。

    路径也在戳里：--usage-dir 换目录后，不会被旧目录的戳骗过去（两个目录里
    恰好有 mtime/大小相同的文件几乎不可能，但也没必要赌）。
    """
    try:
        st = wb_ledger.stat(app.ESTIMATE_DAILY_FILE)
        return (app.ESTIMATE_DAILY_FILE, st.st_mtime_ns, st.st_size)
    except OSError:
        return (app.ESTIMATE_DAILY_FILE, None, None)


def _estimate_daily_read():
    """estimate-daily.json 的 days 表；坏文件/读不到按空表处理。

    按戳记忆解析结果：写盘路径主动刷新缓存，外部改动（手改、另一个进程）靠
    stat 变化发现。这是估算的加速件，任何一步不成立都只是回到「没有归档」
    （今天现算、更早的天跳过），绝不能因此报错。
    """
    stamp = app._estimate_daily_stamp()
    cached_stamp, cached_days = app._estimate_daily_cache["entry"]
    if cached_stamp == stamp:
        return cached_days
    days = {}
    if stamp[1] is not None:
        try:
            with wb_ledger.data_file(app.ESTIMATE_DAILY_FILE, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError, UnicodeDecodeError):
            data = None
        if isinstance(data, dict) and data.get("schema") == app._ESTIMATE_SCHEMA \
                and isinstance(data.get("days"), dict):
            days = {day: record for day, record in data["days"].items()
                    if app._usage_cache_day_key_ok(day) and isinstance(record, dict)}
    app._estimate_daily_cache["entry"] = (stamp, days)
    return days


def _estimate_daily_write(days):
    """原子写 estimate-daily.json（同目录 .tmp + os.replace，同 checkpoint）。"""
    os.makedirs(app.USAGE_DIR, exist_ok=True)
    tmp = app.ESTIMATE_DAILY_FILE + ".tmp"
    text = json.dumps({"schema": app._ESTIMATE_SCHEMA, "days": days},
                      ensure_ascii=False, separators=(",", ":"))
    try:
        with wb_ledger.rewrite(app.ESTIMATE_DAILY_FILE, tmp, newline="\n") as fh:
            fh.write(text)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _estimate_daily_view(daily, archived):
    """文件表 + 本次归档的内存视图：该天已在文件里就用文件里的（幂等口径）。

    本次构建的估算直接读这份视图，跨天那一轮的载荷不用等下一轮才看到昨天；
    已被持久化下来的那天不会被这次重算的值盖掉（「调昨天的数据不重新计算」）。
    """
    if not archived:
        return daily
    view = dict(daily)
    for day, record in archived.items():
        view.setdefault(day, record)
    return view


def _estimate_daily_sync(archived, now):
    """把归档记录合并进文件、按保留策略裁剪；内容不变就不写盘。

    幂等：该天已在文件里就不覆盖（重启/重复构建不会写第二遍、也不会用重算的
    值盖掉持久化下来的值）。保留：只留估算窗口内的最近 3 天，更早的天整条
    删掉；分段只留最近 2 天（用户要求「仅保留到第二天」，多留一天防跨天
    边界），更早的天删掉 segments 字段、预算保留到 3 天。

    写盘在状态锁外做（与 checkpoint 同款理由：写盘在状态锁里会构成锁序环），
    用写锁串行、原子替换；失败只记日志——这是估算的加速件，不影响请求。
    """
    with app._estimate_daily_lock:
        days = dict(app._estimate_daily_read())
        changed = False
        for day, record in (archived or {}).items():
            if day not in days:
                days[day] = record
                changed = True
        keep = app._estimate_day_keys(now)
        segment_days = set(keep[:app._ESTIMATE_SEGMENT_DAYS])
        pruned = {}
        for day, record in days.items():
            if day not in keep:
                changed = True
                continue
            if day not in segment_days and record.get("segments"):
                record = dict(record)
                record.pop("segments", None)
                changed = True
            pruned[day] = record
        if changed:
            try:
                app._estimate_daily_write(pruned)
            except Exception as exc:
                app.log("estimate daily write failed: %s" % exc)
        # 缓存换成刚算好的表（含本次归档与裁剪）：写失败也不重试——这份表就是
        # 「本进程认为文件里有什么」，与 checkpoint 的「记尝试不记成功」同款。
        app._estimate_daily_cache["entry"] = (app._estimate_daily_stamp(), pruned)


def _remaining_archive_due(state, now, realm_of):
    """跨天（或重启后第一次构建）时归档刚过去的那天。

    调用方持有状态锁（归档要读事件表与用量缓冲）。返回 {日键: 记录}，没跨天
    或没有可归档的数据返回 None。state["day"] 是内存字段、不进 checkpoint：
    重启后为空，第一次构建按「刚过去的那天」试一次——幂等，数据不在就跳过，
    再置为今天（无论归档成没成）。
    """
    today = app._local_day_key(now)
    stale = state.get("day") or ""
    if stale == today:
        return None
    state["day"] = today
    if not stale or stale >= today:
        # 重启后为空（或时钟回拨、stale 落在未来）：按「刚过去的那天」= 昨天。
        stale = app._local_day_key(app._local_midnight(now, days_back=1))
    if stale == today:
        return None
    record = app._remaining_archive_day(state, stale, realm_of)
    return {stale: record} if record else None


def _remaining_archive_day(state, day, realm_of):
    """一天的量归档：当天样本的预算口径 + 每个组合的截断前后分段。

    budgets：撞线时刻 event["at"] 落在那天的样本，先按账号平均、再跨账号
    平均（沿用查询侧口径）。segments：那天每个 (uid, model) 的 pre/post。
    两样都空（数据不在缓冲里 / 当天没有样本）返回 None——调用方跳过不写。
    """
    start = app._day_key_start(day)
    end = start + 86400
    events = [event for event in state["events"]
              if app._local_day_key(event["at"]) == day]
    samples = {}
    for event in events:
        if event["sample"] <= 0:
            continue
        realm = event["realm"] or realm_of.get(event["account"], "")
        samples.setdefault((realm, event["model"]), {}) \
               .setdefault(event["account"], []).append(event["sample"])
    budgets = {"%s\x1f%s" % key: app._budget_means(per_account)
               for key, per_account in samples.items()}
    segments = app._remaining_archive_segments(state, events, start, end)
    if not budgets and not segments:
        return None
    return {"budgets": budgets, "segments": segments}


def _remaining_archive_segments(state, events, start, end):
    """那天每个 (uid, model) 的截断前 / 截断后用量。

    post = 恢复时刻落在当天的窗口在当天内的用量之和（从恢复时刻到「下一个
    撞线时刻或当天结束」）；pre = 当天该组合总用量 − post（不变式：pre + post
    == 当天该组合的用量，用缓冲的区间求和算）。两个都是 0 的组合不写。
    """
    caps = {}
    for event in events:
        caps.setdefault((event["account"], event["model"]), []).append(
            (event["at"], event["reset"]))
    segments = {}
    for (uid, model), buf in state["usage"].items():
        total = app._range_sum_open(buf, start, end)
        pair_caps = caps.get((uid, model)) or ()
        post = 0
        for _at, reset in pair_caps:
            if not start <= reset < end:
                continue
            nxt = end
            for other_at, _other_reset in pair_caps:
                if reset < other_at < nxt:
                    nxt = other_at
            post += app._range_sum_open(buf, reset, min(nxt, end))
        if total <= 0 and post <= 0:
            continue
        segments["%s\x1f%s" % (uid, model)] = {"pre": total - post, "post": post}
    return segments


def _remaining_budgets(events, realm_of, now, daily):
    """(realm, model) -> 近 3 天加权的窗口预算估计。

    样本按撞线当天的本地日期分桶，取最近 3 天（今天/昨天/前天）：今天用内存
    里的事件现算，更早的天直接读 estimate-daily.json 里归档好的当天口径（不
    再重算——这就是持久化的意义）。权重就近高（今天 6 / 昨天 3 / 前天 1，见
    _ESTIMATE_WEIGHTS），只在有样本的天之间归一，某天没样本就跳过。只有撞过
    6004 的窗口才有样本（天然成立），某组合 3 天内没有样本就没有预算。

    载荷里保留 avg/min/max/n（min/max 取各天账号均值的极值，n 为各天账号数
    之和），并新增 days 列出各天构成（{day, w, avg, n}）供面板/排查用。
    """
    keys = app._estimate_day_keys(now)
    per_day = {}
    samples = {}
    for event in events:
        if event["sample"] <= 0 or app._local_day_key(event["at"]) != keys[0]:
            continue
        realm = event["realm"] or realm_of.get(event["account"], "")
        samples.setdefault((realm, event["model"]), {}) \
               .setdefault(event["account"], []).append(event["sample"])
    for key, per_account in samples.items():
        per_day.setdefault(key, {})[keys[0]] = app._budget_means(per_account)
    # 昨天/前天：直接读归档文件里当天的口径（avg/min/max/n 都是现成的）。
    for day in keys[1:]:
        record = (daily or {}).get(day) or {}
        for pair_key, entry in (record.get("budgets") or {}).items():
            if not app._estimate_budget_entry_ok(entry):
                continue
            realm, _, model = pair_key.partition("\x1f")
            if not model:
                continue
            per_day.setdefault((realm, model), {})[day] = entry
    budgets = {}
    for key, days in per_day.items():
        rows = []
        for index, day in enumerate(keys):
            entry = days.get(day)
            if not entry or entry.get("n", 0) <= 0:
                continue
            rows.append({"day": day, "w": app._ESTIMATE_WEIGHTS[index],
                         "avg": int(round(entry["avg"])), "n": int(entry["n"])})
        if not rows:
            continue
        weight = sum(row["w"] for row in rows)
        budgets[key] = {
            "avg": int(round(sum(row["w"] * row["avg"] for row in rows)
                             / float(weight))),
            "min": min(int(round(days[row["day"]]["min"])) for row in rows),
            "max": max(int(round(days[row["day"]]["max"])) for row in rows),
            "n": sum(row["n"] for row in rows),
            "days": rows,
        }
    return budgets


def _remaining_sample_rows(events, realm, model):
    """Per-window raw samples for one (realm, model), oldest first."""
    rows = []
    for event in events or []:
        if event.get("realm") != realm or event.get("model") != model:
            continue
        at = float(event.get("at") or 0)
        reset = float(event.get("reset") or 0)
        rows.append({
            "account": str(event.get("account") or ""),
            "at": at,
            "at_iso": wb_time.iso_seconds(at) if at else "",
            "reset": reset,
            "reset_iso": wb_time.iso_seconds(reset) if reset else "",
            "sample": int(event.get("sample") or 0),
        })
    rows.sort(key=lambda row: (row["at"], row["account"]))
    return rows


def _remaining_payload(now=None, accounts=None):
    """Per-account remaining usage against the estimated per-model budget.

    Refreshes the fold and builds the payload in one pass under the state
    lock: nothing is copied out (the buffers stay put and are read through
    their cumulative sums), so a rebuild costs what the new rows cost plus
    O(pairs * log n), not a re-sum of every buffered row.

    Every enabled account is reported for every model that has a budget in its
    realm, plus every model it actually used inside the retention window - an
    account at 0 usage is the honest "full budget" answer, not noise. A pair
    still cooling on a spent window reports remaining 0 and the reset clock
    that hands the quota back.

    Models nobody burned since yesterday 00:00 do not take part at all
    (activity is judged per realm + model, see _remaining_activity_floor);
    their budget samples stay in the payload marked inactive so the panel can
    say "not counted" instead of dropping a budget it would take another cap
    to relearn.

    跨天归档：本地日期与 state["day"] 不同（或重启后为空）时，在状态锁内把
    刚过去的那天算成 {预算, 分段}，本次构建的估算立刻把它并进视图；文件写盘
    在锁外（见 _estimate_daily_sync）。
    """
    now = time.time() if now is None else now
    if accounts is None:
        texts, _ = app._ensure_pools()
        accounts = texts.accounts() if texts else []
    accounts = [a for a in accounts
                if getattr(a, "enabled", True) and getattr(a, "uid", "")]
    with app._remaining_state_lock:
        state = app._remaining_state
        app._remaining_refresh(state)
        realm_of = {a.uid: (getattr(a, "realm", "") or "") for a in accounts}
        archived = app._remaining_archive_due(state, now, realm_of)
        daily = app._estimate_daily_view(app._estimate_daily_read(), archived)
        payload = app._remaining_payload_locked(state, now, accounts, realm_of, daily)
        offset = state["log"].get("offset") or 0
    # 归档与 checkpoint 的写盘都在锁外做（见 checkpoint 一节）：写盘要逐把读
    # 各份状态，在状态锁里再取别的状态锁会构成锁序环。折叠失败的那次 offset
    # 已归零，落盘函数会跳过。
    app._estimate_daily_sync(archived, now)
    app._usage_cache_maybe_save("remaining", offset)
    return payload


def _remaining_payload_locked(state, now, accounts, realm_of, daily):
    """The payload itself; caller holds the state lock and has refreshed."""
    budgets = app._remaining_budgets(state["events"], realm_of, now, daily)
    # strftime/localtime is one of the few per-row costs left (30 rows ≈ 0.12ms,
    # 74% of the build) and rows overwhelmingly share their window start / reset
    # clock - so format each distinct second once per payload.
    iso_cache = {}

    def iso_at(ts):
        key = int(ts)
        out = iso_cache.get(key)
        if out is None:
            out = iso_cache[key] = wb_time.iso_seconds(ts)
        return out

    # 撞线锚点：事件日志 + 凭证档里的 model_caps，按 (账号, 模型, 重置时刻)
    # 去重——重启后日志可能丢失/被裁，凭证档里持久化的记录是那时唯一的依据；
    # 反之凭证档写失败时日志还在。锚点决定冷却、窗口起点与截断点。
    anchors = {}
    for event in state["events"]:
        app._cap_anchor(anchors.setdefault((event["account"], event["model"]), {}),
                    event["at"], event["reset"])
    for acct in accounts:
        caps = getattr(acct, "model_caps", None)
        if not isinstance(caps, dict):
            continue
        try:
            items = list(caps.items())
        except RuntimeError:
            # 恰好并发在记新撞线（note_model_cap 在另一把锁下改这张表）：
            # 这轮少一个锚点，下一轮重建就补上，不值得为它拿别人的锁。
            continue
        for model, entry in items:
            if isinstance(entry, dict):
                app._cap_anchor(anchors.setdefault((acct.uid, str(model)), {}),
                            entry.get("at"), entry.get("reset"))

    # 按需过滤：昨天或今天没消耗过的模型不参与（判定见 _remaining_activity_floor）。
    # 消耗 = 缓冲里有行（最后一行的时间戳就是该组合最后一次用量），或撞线锚点
    # 落在下界之后——撞线是「把窗口用满」的证据，冷却中的组合不能因为旧行被裁
    # 掉就从面板上消失。
    floor = app._remaining_activity_floor(now)
    active = set()
    for (uid, model), buf in state["usage"].items():
        realm = realm_of.get(uid)
        if realm is None or not buf["at"]:
            continue
        if buf["at"][-1] >= floor:
            active.add((realm, model))
    for (uid, model), entries in anchors.items():
        realm = realm_of.get(uid)
        if realm is None:
            continue
        if any(max(entry["at"], entry["reset"]) >= floor
               for entry in entries.values()):
            active.add((realm, model))

    rows = []
    totals = {}
    for acct in accounts:
        uid = acct.uid
        realm = realm_of.get(uid, "")
        models = set(model for (r, model) in budgets
                     if r == realm and (r, model) in active)
        models.update(model for (u, model) in state["usage"]
                      if u == uid and (realm, model) in active)
        # A quota event is itself proof of model activity. Include it even
        # when the account has no locally observed successful usage yet.
        models.update(model for (u, model) in anchors
                      if u == uid and (realm, model) in active)
        for model in sorted(models):
            entries = anchors.get((uid, model)) or {}
            buf = state["usage"].get((uid, model))
            past = [e for e in entries.values() if e["reset"] <= now]
            future = [e for e in entries.values() if e["reset"] > now]
            last = max(past, key=lambda e: e["reset"]) if past else None
            upcoming = min(future, key=lambda e: e["reset"]) if future else None
            segments = []
            if upcoming is not None:
                # 窗口已用满：正在冷却，额度到恢复时刻才回来。这个窗口的记账
                # 在撞线处截断——已用到撞线时刻为止（上游已经拒收，撞线之后
                # 残留的行不算这个窗口的消耗），所以已用量≈预算，与剩余 0 对
                # 得上。窗口起点是链上上一个重置时刻（链式撞线时），否则重
                # 置时刻 − 24h。
                reset_at = upcoming["reset"]
                window_start = app._cap_window_start(entries, reset_at)
                end = min(now, upcoming["at"] or reset_at)
                used = app._range_sum(buf, window_start, end)
                segments.append({"start": window_start, "end": end, "used": used,
                                 "capped": True, "current": True,
                                 "start_iso": iso_at(window_start),
                                 "end_iso": iso_at(end)})
                cooling = True
                estimated = False
            elif last is not None:
                reset_at = last["reset"]
                window_start = max(reset_at, now - app.LIMIT_WINDOW_SECONDS)
                used = app._range_sum(buf, window_start, now)
                cooling = False
                # 重置时刻超过 24h 的组合锚不住当前窗口：它那个窗口早已到期，
                # 现在这个窗口的起点未知，落在最近 24h 内的用量只是下界，与
                # 从没撞过线的组合同样标 estimated。
                estimated = reset_at < now - app.LIMIT_WINDOW_SECONDS
                if not estimated:
                    # 分段相加：上一段（上一个窗口，在它的撞线处截断）+ 本段
                    # （自恢复时刻起重新记账，旧窗口的用量不计进本段的已用）。
                    if last["at"] > 0:
                        prev_end = min(last["at"], reset_at)
                        prev_start = app._cap_window_start(entries, reset_at)
                        segments.append({
                            "start": prev_start, "end": prev_end,
                            "used": app._range_sum(buf, prev_start, prev_end),
                            "capped": True, "current": False,
                            "start_iso": iso_at(prev_start),
                            "end_iso": iso_at(prev_end)})
                    segments.append({"start": reset_at, "end": now, "used": used,
                                     "capped": False, "current": True,
                                     "start_iso": iso_at(reset_at),
                                     "end_iso": iso_at(now)})
            else:
                window_start = now - app.LIMIT_WINDOW_SECONDS
                used = app._range_sum(buf, window_start, now)
                reset_at = None
                cooling = False
                estimated = True
            budget = budgets.get((realm, model))
            remaining = None
            pct = None
            if cooling:
                # 冷却中的组剩余记 0（没有预算也照记）：额度到恢复时刻才回来。
                remaining = 0
                pct = round(used * 100.0 / budget["avg"], 1) \
                    if budget and budget["avg"] else None
            elif budget:
                remaining = max(0, budget["avg"] - used)
                pct = round(used * 100.0 / budget["avg"], 1) if budget["avg"] else None
            rows.append({
                "uid": uid,
                "nickname": getattr(acct, "nickname", "") or "",
                "realm": realm,
                "model": model,
                "used": used,
                "budget": budget["avg"] if budget else None,
                "budget_min": budget["min"] if budget else None,
                "budget_max": budget["max"] if budget else None,
                "samples": budget["n"] if budget else 0,
                "remaining": remaining,
                "used_pct": pct,
                "window_start": window_start,
                "window_iso": iso_at(window_start),
                "reset_at": reset_at,
                "reset_iso": iso_at(reset_at) if reset_at else None,
                "cooling": cooling,
                "estimated": estimated,
                "segments": segments,
            })
            # 按模型总剩余 = 可用组的剩余之和：冷却/已满的组 remaining 本身就是
            # 0（只加不减，绝不把别的组拉低），没有预算的组计入 unknown 不计数。
            total = totals.get((realm, model))
            if total is None:
                total = totals[(realm, model)] = {
                    "realm": realm, "model": model, "total_remaining": None,
                    "budget": budget["avg"] if budget else None,
                    "pairs": 0, "available": 0, "cooling": 0,
                    "unknown": 0, "estimated": 0,
                }
            total["pairs"] += 1
            if cooling:
                total["cooling"] += 1
            if estimated:
                total["estimated"] += 1
            if remaining is None:
                total["unknown"] += 1
            else:
                total["total_remaining"] = (total["total_remaining"] or 0) + remaining
                if not cooling:
                    total["available"] += 1
    rows.sort(key=lambda r: (r["remaining"] is None,
                             r["remaining"] if r["remaining"] is not None else 0,
                             r["realm"], r["nickname"], r["model"]))
    return {
        "window_seconds": app.LIMIT_WINDOW_SECONDS,
        "generated_at": now,
        "generated_iso": iso_at(now),
        "activity_floor": floor,
        "activity_floor_iso": iso_at(floor),
        "budgets": [dict(budget, realm=realm, model=model,
                         active=(realm, model) in active,
                         samples_list=app._remaining_sample_rows(state["events"], realm, model))
                    for (realm, model), budget in sorted(budgets.items())],
        "models": sorted(totals.values(),
                         key=lambda m: (m["total_remaining"] is None,
                                        -(m["total_remaining"] or 0),
                                        m["realm"], m["model"])),
        "rows": rows,
    }


def remaining_usage(ttl=None):
    """Cached payload: the panel polls every 5s, the numbers change far slower.

    Within the TTL the last payload is returned as is - no rescan of either
    file, no rebuild - which is what makes the 5s polling cost nothing between
    rebuilds. The TTL is deliberately short (WB_REMAINING_TTL, 15s default):
    long enough to serve several polls per rebuild, short enough that a cap or
    a burst of usage shows up while the operator is looking at the panel.
    """
    ttl = app._REMAINING_TTL if ttl is None else ttl
    now = time.time()
    with app._remaining_cache_lock:
        entry = app._remaining_cache
        if entry["data"] is not None and (now - entry["at"]) < ttl:
            return entry["data"]
    # 重建在缓存锁外：它自己会拿状态锁扫描，命中等它的调用不该被拖住。
    data = app._remaining_payload()
    with app._remaining_cache_lock:
        app._remaining_cache.update({"at": time.time(), "built_at": time.time(),
                                 "data": data})
    return data


def remaining_usage_etag():
    """ETag of the current /usage/remaining cache entry, or None.

    与 usage_by_account_etag() 同款：键是常量（这个视图只有一条缓存），配对
    调用由 _json_cached() 保证。轮询在 TTL 内命中同一份载荷 → 同一枚校验符
    → 304；重建后自动换戳。
    """
    with app._remaining_cache_lock:
        entry = app._remaining_cache
        if entry["data"] is None:
            return None
        built_at = entry["built_at"]
    return app._cache_etag("remaining", "all", built_at)


def _remaining_schedule_weight(remaining, budget):
    """估计剩余对应的调度权重：1 = 不加权，2..4 = 越接近耗尽越重。

    没有可比较的尺度时不猜：预算样本缺失（budget 为 None/0）或剩余未知
    （remaining 为 None）一律不加权。剩余 <= 0 也不加权——它没有「先用掉」
    的意义（真正用满的组合正在冷却，本来就不可用；estimated 口径下它只是
    下界，不值得把流量往一个可能已经耗尽的组合上压）。
    """
    try:
        remaining = float(remaining)
        budget = float(budget)
    except (TypeError, ValueError):
        return 1
    if remaining <= 0 or budget <= 0:
        return 1
    ratio = remaining / budget
    for ceiling, weight in app._REMAINING_PRIORITY_BANDS:
        if ratio <= ceiling:
            return weight
    return 1


def remaining_priority_enabled():
    """优先调度开关（默认关）。"""
    return wb_settings.remaining_priority_enabled(app.ACCOUNTS_DIR) is True


def affinity_stable_key_enabled():
    """更稳的会话粘滞键开关（默认开；显式关闭时与旧逻辑一字不差）。"""
    return wb_settings.affinity_stable_key_enabled(app.ACCOUNTS_DIR) is True


def remaining_schedule_weights():
    """{(uid, model): 权重}：估计剩余接近耗尽的组合，权重 > 1。

    只读剩余估算载荷的既有字段（rows 的 uid / model / remaining / budget），
    不碰折叠与预算的实现。载荷自带短 TTL：面板在轮询时本来就维持着它，请求
    路径这里拿到的基本都是缓存，重建只发生在 TTL 到点时（与面板同款成本）。
    best-effort：任何失败都只意味着这一次不加权，绝不能连累请求本身。
    """
    try:
        payload = app.remaining_usage()
        weights = {}
        for row in payload.get("rows") or []:
            weight = app._remaining_schedule_weight(row.get("remaining"),
                                                row.get("budget"))
            if weight > 1:
                weights[(row.get("uid") or "", row.get("model") or "")] = weight
        return weights
    except Exception as exc:
        app.log("remaining priority weights unavailable: %s" % exc)
        return {}


def credits_is_free(value):
    """True when a catalogue credits string means "this one costs nothing".

    The same test curate_remote_catalog() uses to pick free siblings; a
    missing or unparsable value is NOT free, so an unknown model stays
    under the credit guard instead of slipping past it.
    """
    return str(value or "").strip().lower() in ("x0.00", "x0", "0", "0.00")


def model_id_is_free(mid, item=None):
    """True when this model costs nothing.

    A known price always wins: ``credits: x0.30`` is paid even if the id ends
    in ``free`` - the operator's low-credit guard must not be bypassed by a
    misleading name. Only when the price is missing/unparsable does the
    ``free`` suffix come in: upstream names its zero-cost tiers that way
    (``hy4flash-free``, ``hy4free``) and those ids are not always present in
    the priced catalogue, so relying on ``credits`` alone left them out of the
    free set and a paid balance blocked a free request.
    """
    credits = (item or {}).get("credits")
    if app.credits_is_free(credits):
        return True
    if str(credits or "").strip():
        # 明确写了价格但不是免费：付费判定优先于任何名称推断。
        return False
    return str(mid or "").strip().lower() in wb_accounts.CONFIRMED_FREE_MODEL_IDS


def free_models_by_realm():
    """realm -> set of model ids that cost nothing ("x0.00" or confirmed free).

    Built in precedence order: ``CONFIRMED_FREE_MODEL_IDS`` -> bundled static
    snapshot -> desktop cache file -> live ``_models_cache`` - all local
    reads, no network - and cached for a minute so the request path pays
    nothing. An explicit non-zero price in a higher layer removes the model
    from the free set even if a lower layer or the confirmed list included it.
    The daily credit guard uses it to tell paid models from free ones, per
    realm: the same id can be free on one exit and paid on the other.
    """
    now = time.time()
    data = app._free_models_cache.get("data")
    if data is not None and (now - app._free_models_cache.get("at", 0.0)) < app._FREE_MODELS_TTL:
        return data
    out = {}
    for realm, source in (("intl", getattr(wb_catalog, "STATIC_INTL_MODELS", [])),
                          ("cn", getattr(wb_catalog, "STATIC_CN_MODELS", []))):
        by_lower = {mid.lower(): mid
                    for mid in wb_accounts.CONFIRMED_FREE_MODEL_IDS}

        def _apply(mid, item):
            key = str(mid or "").strip()
            low = key.lower()
            if not low:
                return
            credits = item.get("credits") if isinstance(item, dict) else None
            if app.credits_is_free(credits):
                by_lower[low] = key
            elif str(credits or "").strip():
                by_lower.pop(low, None)

        for item in source or []:
            if isinstance(item, dict):
                _apply(item.get("id"), item)
        cached = app.read_cached_remote_catalog(realm)
        if cached:
            for mid, item in (cached[1] or {}).items():
                _apply(mid, item)
        # The live /v3/config result can contain a newly free model that neither
        # the bundled snapshot nor the desktop cache file knows yet (hy4free).
        live = (app._models_cache.get(realm) or {}).get("data") or []
        for mid, item in live:
            _apply(mid, item)
        out[realm] = set(by_lower.values())
    app._free_models_cache.update({"at": now, "data": out})
    return out


def free_model_candidates(realm="intl"):
    """Ordered free chat models for automatic daily-activity fallback.

    The live catalogue is the source of truth; the desktop cache and bundled
    snapshot only fill gaps. ``deepseek-v4.1-flash`` is deliberately excluded:
    the intl alias sends it to the paid ``-sg`` build now, so it is the
    preferred model rather than a free fallback. The same applies to every
    ``-sg`` variant and to anything whose catalogue price is not x0.00.
    """
    r = realm if realm in ("intl", "cn") else "intl"
    preferred = wb_accounts.DAILY_CHAT_MODEL
    excluded = {preferred.lower(), (preferred + "-sg").lower()}
    sources = []
    live = (app._models_cache.get(r) or {}).get("data") or []
    if live:
        sources.append(live)
    cached = app.read_cached_remote_catalog(r)
    if cached:
        sources.append(list((cached[1] or {}).items()))
    # The gateway's own last successful /v3/config copy. It is not part of the
    # /v1/models read path, but it is the freshest local evidence on a headless
    # install where the desktop app is absent and the 300s cache is cold.
    try:
        with open(app.catalog_cache_path(r), encoding="utf-8") as fh:
            archived = app.parse_remote_catalog(json.load(fh))
        if archived:
            sources.append(list((archived[1] or {}).items()))
    except Exception:
        pass
    sources.append(getattr(
        wb_catalog, "STATIC_CN_MODELS" if r == "cn" else "STATIC_INTL_MODELS",
        getattr(wb_catalog, "STATIC_MODELS", [])))
    out = []
    seen = set()
    for source in sources:
        for entry in source or []:
            if isinstance(entry, tuple):
                mid, item = entry
            else:
                mid = (entry or {}).get("id") if isinstance(entry, dict) else None
                item = entry
            mid = str(mid or "").strip()
            if not mid or mid in seen or not app.is_chat_model(mid):
                continue
            if mid.lower() in excluded or mid.lower().endswith("-sg"):
                continue
            if not isinstance(item, dict) or not app.credits_is_free(item.get("credits")):
                continue
            seen.add(mid)
            out.append(mid)
        if out:
            break
    return out
