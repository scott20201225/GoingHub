"""Daily, hourly and minute aggregation windows. See wb_proxy for runtime composition."""

import copy
import os
import threading
import time
import wb_settings
import wb_time
import wb_usage_io
from wb_usage_analytics import _ANALYTICS_WINDOW, KEY_MODEL_TOP_N


def initialize(runtime):
    global app
    app = runtime
    # 日桶求和要跳过的字段：started 是每份快照各自的创建时刻，不是累计量。
    # 与 _USAGE_CACHE_SNAPSHOT_NUMBERS 同源（同一份构造函数的数字字段），只是
    # 在模块加载顺序上不能引用它（那段常量在文件更靠后），所以这里自己推导。
    app._USAGE_DAY_SNAPSHOT_FIELDS = tuple(
        k for k, v in app._empty_stats().items()
        if isinstance(v, (int, float)) and not isinstance(v, bool) and k != "started")
    # analytics 小时子表的保留小时数：小时层只为近期的自定义窗口服务，而每个小时
    # 桶的形状与日桶一样重（summary + 每账号/每模型/每 key），跟着 32 天的日桶
    # 全留会让 checkpoint 膨胀十几倍。48 小时覆盖「从昨天某个整点起」这类最常用
    # 的手动窗口，剪枝又在每天新建日桶时跑一次，实际保留 48~72 小时。调大只是让
    # checkpoint 变大（层覆盖更宽），调小只是让更早的自定义窗口退回整段扫描
    # （结果仍然正确，只是慢）。
    app._USAGE_HOUR_KEEP_HOURS = 48
    # 闭窗口边沿账的上限：只有「at 恰好落在整秒上」的行进账，真实日志里几乎为
    # 零（at 是 time.time() 的浮点秒，落在整秒上的概率约百万分之一）。手改过的
    # 日志可能有很多，超过上限就停记并留痕——闭窗口退回整段扫描，正确性优先。
    app._CLOSED_WINDOW_HITS_MAX = 256
    # ---------------------------------------------------------------------------
    # 时间序列的日/小时/分钟桶
    #
    # usage_timeseries() 本来就把行按时间装桶，但每次缓存未命中都要整段扫描
    # （路由器上 range=week 约 2 秒）。窗口边界同样是本地午夜，而它的桶宽只有
    # 3600 与 86400 两种能与窗口对齐；span<=6h 的窗口（自定义区间，选择器
    # 见 _usage_timeseries_scope）给出 step=60，边界是任意分钟格点，日/小时桶
    # 都答不了——这一档由「最近 6 小时的分钟环」回答（见 _fold_usage_series_minute）。
    # 折叠时顺手维护这三层，窗口就是它们的切片：每个输出桶恰好等于一个存量桶
    # （不做跨桶相加），所以连浮点求和都是逐位一致的——不像 snapshot/analytics
    # 的窗口半需要把日桶相加。
    # ---------------------------------------------------------------------------
    app._series_state = {}
    app._series_state_lock = threading.Lock()
    # credit 历史只保留最近这么多条（整段扫描返回的也是窗口内的前 50 条）。
    app._SERIES_CREDITS_KEEP = 50
    # 分钟环的保留窗口：6 小时，与选择器给出 step=60 的最大跨度（span<=6h）一一
    # 对应。分钟桶比小时桶密 60 倍，跟着日桶的 32 天保留会让 checkpoint 翻好几倍，
    # 而更早的窗口本来就该由小时层（step=3600）回答——所以环只留最近 6 小时。
    # 保留线用「桶的 at 严格小于 max_at - 窗口」判定，窗口服务条件写成
    # lo >= max_at - 窗口；两者一配对，服务得上的窗口需要的桶恰好一个不落
    # （窗口起点必须落在分钟格点上，见 _series_minute_grid_ok）。
    app._SERIES_MINUTE_WINDOW = 6 * 3600
    # 折叠途中环的临时上限：超过就按保留线剪一次。剪枝是 O(环大小)、而环的
    # 正常大小 <= 361（6 小时 + 两个端点），720 是给「冷折时环里还堆着更早的
    # 桶」留的余量——这样整趟冷折的内存有界（满环约 200KB），不用等折完才剪。
    app._SERIES_MINUTE_RING_CAP = 720


def _usage_keep_setting(key):
    """面板设的聚合保留值（没设过 / 读不出来返回 None）。

    环境变量始终优先（现场调、测试里来回切），面板设置只在没有环境变量时
    生效——与 upstream_timeouts() 读 header_timeout_seconds 同一条路子。
    """
    try:
        cfg = wb_settings.usage_config(app.ACCOUNTS_DIR)
    except Exception:
        return None
    value = cfg.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def _usage_day_keep_days():
    """日桶保留天数，默认 32；WB_USAGE_DAY_KEEP_DAYS 优先，其次面板设置。

    每次调用都读环境变量，理由与 WB_USAGE_CACHE 相同（现场调、测试里来回切）。
    """
    raw = os.environ.get("WB_USAGE_DAY_KEEP_DAYS")
    if raw is not None:
        try:
            return max(1, int(raw))
        except (TypeError, ValueError):
            return app._USAGE_DAY_KEEP_DAYS
    return app._usage_keep_setting("day_keep_days") or app._USAGE_DAY_KEEP_DAYS


def _usage_hour_keep_days():
    """小时桶保留天数，默认 2；WB_USAGE_HOUR_KEEP_DAYS 优先，其次由面板的
    「小时层保留」折算（向上取整到整天）。

    两个状态各有一条小时层保留线（snapshot 按天，analytics 按小时），面板只
    暴露一个「小时层保留（小时）」，所以这里跟着它走，免得调了一个另一个不动。
    取值再小也保留一天（max(1, ...)）：小时层至少要能服务「今天的整点窗口」，
    否则等于没建。
    """
    raw = os.environ.get("WB_USAGE_HOUR_KEEP_DAYS")
    if raw is not None:
        try:
            return max(1, int(raw))
        except (TypeError, ValueError):
            return app._USAGE_HOUR_KEEP_DAYS
    hours = app._usage_keep_setting("hour_keep_hours")
    if hours:
        return max(1, (hours + 23) // 24)
    return app._USAGE_HOUR_KEEP_DAYS


def _usage_day_buckets_enabled():
    """日桶总开关，默认开；WB_USAGE_DAY_BUCKETS=0 退回逐行扫描口径。

    与 WB_USAGE_CACHE 同样的用法：现场紧急关掉、测试在一个进程里来回切。
    关掉时既不折日桶也不用它们，窗口路径与改动前逐字节一致。小时层挂在
    日桶上（每个日桶里的 hours 子表），所以这个开关一并管住小时层：关掉
    时既不折小时桶，整点窗口也退回逐行口径。
    """
    return os.environ.get("WB_USAGE_DAY_BUCKETS", "1").strip().lower() not in (
        "0", "false", "no", "off")


def _usage_hour_keep_hours():
    """小时子表保留小时数，默认 48；WB_USAGE_HOUR_KEEP_HOURS 优先，其次面板设置。

    每次调用都读环境变量，理由与 WB_USAGE_DAY_KEEP_DAYS 相同（现场调、测试
    里来回切）。
    """
    raw = os.environ.get("WB_USAGE_HOUR_KEEP_HOURS")
    if raw is not None:
        try:
            return max(1, int(raw))
        except (TypeError, ValueError):
            return app._USAGE_HOUR_KEEP_HOURS
    return app._usage_keep_setting("hour_keep_hours") or app._USAGE_HOUR_KEEP_HOURS


def _local_day_key(ts):
    """ts 所属的本地日历日，"YYYY-MM-DD"。

    用字符串而不是午夜 epoch 当日桶的键：窗口与日桶的比较就是一次字符串
    比较（ISO 日期天然有序），查询不必再算一遍本地午夜，也不会被夏令时的
    日长变化影响——同一套本地日历日规则在折叠与查询两侧都成立。

    结果按 ts 记忆（见「行级结果记忆」）：一次冷启动里三个视图各扫一遍日志，
    每一行都要问一次日键，第二、第三遍直接取。时区被 tzset() 换过时表整体
    作废；不可哈希的 ts（坏行）不进表，照旧真算、照旧抛同样的异常。
    """
    memo = app._row_day_memo
    if app._row_memo_tz is not app.time.tzname:
        app._row_memo_tz_changed()
    try:
        hit = memo.get(ts)
    except TypeError:
        return wb_time.day_key(ts)
    if hit is not None:
        return hit
    key = wb_time.day_key(ts)
    cap = app._ROW_MEMO_MAX
    if cap > 0:
        if len(memo) >= cap:
            # 满了：只收「不比表里最旧那条更旧」的 ts。扫描从头往尾走，表里
            # 留住的因此总是最近的一批行，第二遍走到尾部照样命中。
            oldest = next(iter(memo))
            if app._row_memo_at(ts) < app._row_memo_at(oldest):
                return key
            memo.pop(oldest, None)
        memo[ts] = key
    return key


def _day_key_start(key):
    """日键 -> 该日的本地午夜 epoch。"""
    lt = time.strptime(key, "%Y-%m-%d")
    return wb_time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))


def _window_day_key(since):
    """窗口起点能由日桶推导时返回它的日键，否则 None。

    只有「起点正好是本地午夜」的窗口才拆得成整天的并集：at >= 本地午夜
    等价于「日键 >= 那天的键」。自定义区间的起点是任意时刻，拆不开——那条
    路径保持整段扫描（正确性优先）。
    """
    if since is None:
        return None
    if app._local_midnight(since) != since:
        return None
    return app._local_day_key(since)


def _hour_window_key(since):
    """窗口起点能由小时桶推导时返回 (日键, 小时序号)，否则 None。

    只有「起点正好是本地整点」的窗口才拆得成整小时桶的并集：小时桶按
    「离那天本地午夜多少个 3600 秒」切格点（见 _usage_hour_bucket），所以
    起点必须同时满足两条——本地墙上时间落在整点（_local_hour_start 能原样
    还原），并且离本地午夜的距离是 3600 的整数倍。夏令时把日边界挪动、
    或时区按半小时偏移的情形，只要 since 不落在格点上就返回 None（退回
    扫描，正确性优先）。

    整点起点也可能是本地午夜（两者同时成立）：调用方先问日桶，所以这条
    只在「不是午夜」时兜住自定义区间的整点窗口。
    """
    if since is None:
        return None
    if app._local_hour_start(since) != since:
        return None
    day_key = app._local_day_key(since)
    day_at = app._day_key_start(day_key)
    k = int((since - day_at) // 3600)
    if day_at + k * 3600 != since:
        return None
    return day_key, k


def _window_hour_aligned(since):
    """窗口起点是否落在「本地午夜 + k*3600」的小时格点上。

    小时桶的格点是「离那天的本地午夜多少秒」（见 _analytics_hour_bucket），
    所以起点减它所属那天的本地午夜必须是 3600 的整数倍。自定义区间的起点是
    任意分钟时拆不开——那条路径保持整段扫描（正确性优先）；起点正好是本地
    午夜时恒成立（0 是 3600 的整数倍），与 _window_day_key 相容。
    """
    if since is None:
        return False
    return (app._local_midnight(since) - since) % 3600 == 0


def _closed_window_hit_record(state, at):
    """行恰好落在整秒上时记一笔（闭窗口走桶求和的边沿账）。

    桶按 at 严格切分（见 _usage_hour_bucket）：闭窗口 [since, until] 与
    「at < until 的那批桶」只差「恰好落在 until 上的行」，所以直到那一刻
    没有整秒行时，桶的和就是窗口的全部（见 _closed_window_edge_ok）。这份
    账只收真正进了桶的那些行（realm/剪枝线与折叠同一套判定），记录点因此
    在 _usage_day_bucket 的过滤之后。

    at 不是有限数（手改日志的 Infinity/NaN）时整秒判定不成立就跳过——
    `at // 1` 对这些值不抛异常，不把一次折叠打断在这里。
    """
    if at != at // 1:
        return
    hits = state["hits"]
    if len(hits) >= app._CLOSED_WINDOW_HITS_MAX:
        state["hits_overflow"] = True
        return
    hits.append(int(at))


def _closed_window_edge_ok(state, until):
    """闭窗口的右边界能否由存量桶回答：直到 until 为止没有行落在整秒上。

    直到那一刻没有整秒行时，「[since, until] 的行」与「at < until 的桶」是
    同一批（桶按 at 严格切分，恰好落在 until 上的行归后一桶）；真有一行
    恰好落在 until 上时桶切不出它，只能退回整段扫描。账记满（见
    _closed_window_hit_record）同样退回。
    """
    if state["hits_overflow"]:
        return False
    return until not in state["hits"]


def _window_day_key_safe(ts):
    """_window_day_key 的取值安全版：取值离谱时返回 None。

    手写的极大 since/until（例如 6e18）会让 _local_midnight 里的
    time.localtime 抛 OSError——那只是「这个窗口服务不了」的一种，按退回
    整段扫描处理，不该把端点打成 500（与 _series_window_day_key 同一个用意）。
    """
    try:
        return app._window_day_key(ts)
    except (OSError, OverflowError, ValueError):
        return None


def _window_hour_key_safe(ts):
    """_hour_window_key 的取值安全版：取值离谱时返回 None（同上）。"""
    try:
        return app._hour_window_key(ts)
    except (OSError, OverflowError, ValueError):
        return None


def _new_window_snapshot_bucket(at):
    """一份带格点 at 的窗口半快照桶（日桶与小时桶共用这个形状）。

    started 不参与求和（见 _add_usage_snapshot），形状保留只是让校验与
    all-time 半共用同一套 _usage_cache_snapshot_ok。at 是这个桶的本地格点
    （日的午夜 / 小时的整点）epoch：小时桶按它切 3600 的格点，求和侧按它
    做格点校验——与时间序列的桶同一套做法（_new_series_bucket）。
    """
    bucket = app._empty_stats()
    bucket["at"] = at
    return bucket


def _day_snapshot_bucket(key, day_start):
    """一天一份的窗口半快照桶；形状与 _empty_stats() 一致。"""
    return app._new_window_snapshot_bucket(day_start)


def _day_analytics_bucket(key, day_start):
    """一天一份的窗口形状 analytics maps（带 at 与小时子表，见「小时层」一节）。

    at 是那天的本地午夜：小时子表按「离本地午夜多少秒」切，行的归属因此
    不依赖折叠时刻（迟写/补写的行落回它时间戳所属的那天那小时）。
    """
    bucket = app._new_analytics_maps()
    bucket["at"] = day_start
    bucket["hours"] = {}
    return bucket


def _new_analytics_hour_bucket(at):
    """一小时一份的窗口形状 analytics maps（带 at；见「小时层」一节）。"""
    bucket = app._new_analytics_maps()
    bucket["at"] = at
    return bucket


def _analytics_hour_bucket(day, at):
    """这一行该折进的小时桶（day 桶的 hours 子表）；不该折时返回 None。

    小时键是「离那天的本地午夜多少秒」的整小时数（字符串，与 JSON 往返后的
    形状一致，同时间序列的小时子表）。本地午夜落在不存在的小时里（夏令时在
    午夜切换的极少数时区）时这一行放不进格点：把整天的 hours 摘掉，让覆盖
    这一天的小时窗口整体退回扫描（日桶本身照常，不受影响）。
    """
    if day is None:
        return None
    hours = day.get("hours")
    if hours is None:
        return None
    day_at = int(day["at"])
    if at < day_at:
        day.pop("hours", None)
        return None
    hour = str(int((at - day_at) // 3600))
    sub = hours.get(hour)
    if sub is None:
        sub = hours[hour] = app._new_analytics_hour_bucket(day_at + int(hour) * 3600)
    return sub


def _day_series_bucket(key, day_start):
    """一天一份的时间序列桶（带小时子表，见 _fold_usage_series）。"""
    bucket = app._new_series_bucket(day_start)
    bucket["hours"] = {}
    return bucket


def _usage_day_bucket(state, row, r, factory):
    """这一行该折进哪个日桶；必要时新建（顺带剪枝），不该折时返回 None。

    行的归属只看它自己的 at：补写/迟到的行必须落进它时间戳所属的那天。
    realm 不匹配的行折叠本来就会跳过，这里也不为它建桶；总开关关掉时连
    日桶都不折（窗口路径也不会用它们，见 _usage_day_buckets_enabled）。
    """
    if not app._usage_day_buckets_enabled():
        return None
    if r and not app.row_matches_realm(row, r):
        return None
    at = row.get("at") or 0
    key = app._local_day_key(at)
    floor = state.get("days_floor")
    if floor is not None and key < floor:
        # 剪枝线以下的天：那些桶已经被丢掉，而且任何可服务的窗口都从
        # days_floor 那天起，这一行不在其中——跳过不影响窗口。
        return None
    app._closed_window_hit_record(state, at)
    days = state["days"]
    bucket = days.get(key)
    if bucket is None:
        bucket = days[key] = factory(key, app._day_key_start(key))
        app._prune_day_buckets(state, days, key)
    return bucket


def _prune_day_buckets(state, days, newest_key):
    """丢掉任何窗口都够不到的旧日桶，并把 days_floor 抬到剪枝线。

    days_floor 的语义是「这份状态从哪天起是完整的」：它就是剪枝线（最新那天
    往前 _usage_day_keep_days() 天），没剪过时第一次折到新的一天也会把它记
    下来——比这条线更早的窗口一律退回整段扫描（时钟大幅回拨、日志里有远古
    补写行这类情况），宁可多扫一次，不能少算一天。

    analytics 状态还挂着一条更短的小时子表保留线（state["hours_keep"]）：
    小时层只为近期的自定义窗口服务，只摘旧天的 "hours" 子表，日桶本身照常
    留满保留天数。被摘掉的天由查询侧按「这一天还有没有 hours」自己表达
    （见 _analytics_window_from_hours），所以这里不用另存一个 floor。
    """
    newest_at = app._day_key_start(newest_key)
    keep_days = app._usage_day_keep_days()
    horizon = app._local_day_key(newest_at - max(
        keep_days, state.get("history_days", 0)) * 86400)
    for old in [k for k in days if k < horizon]:
        del days[old]
    floor = state.get("days_floor")
    if floor is None or floor < horizon:
        state["days_floor"] = horizon
    # 带小时层的状态（snapshot，见 _usage_hour_bucket）顺带剪小时表：小时层
    # 的保留期比日桶短，剪枝线要跟着一起抬。analytics / series 的状态没有
    # hours_floor_at 这个键，不会被这条带到。
    if "hours_floor_at" in state:
        app._prune_hour_buckets(state, days, newest_key)
    # analytics 状态还挂着一条更短的小时子表保留线（state["hours_keep"]）：
    # 小时层只为近期的自定义窗口服务，只摘旧天的 "hours" 子表，日桶本身照常
    # 留满保留天数。
    if state.get("hours_keep"):
        hour_horizon = app._local_day_key(app._day_key_start(newest_key)
                                      - app._usage_hour_keep_hours() * 3600)
        for key, bucket in days.items():
            if key < hour_horizon:
                bucket.pop("hours", None)
    if state.get("history_days"):
        hour_horizon = app._local_day_key(newest_at - keep_days * 86400)
        for key, bucket in days.items():
            if key < hour_horizon:
                bucket.pop("hours", None)


def _days_cover(state, day_key):
    """这份状态的日桶能否服务以 day_key 为起点的窗口。

    days_floor 是剪枝线：比它早的窗口可能少了被剪掉的天，只能退回扫描。
    它最早也要折到第一个新的一天才会记下（没折过就是 None，此时谁都不服务
    ——调用方总是先折到文件尾，所以实际不会遇到）。
    """
    floor = state.get("days_floor")
    return floor is not None and day_key >= floor


def _usage_hour_bucket(state, row, day):
    """这一行该折进哪个小时桶；不该折时返回 None。

    小时桶挂在日桶里（`hours` 子表），键是「离当天本地午夜的 3600 秒个数」
    的字符串——与时间序列的小时子桶同一套格点规则（见 _fold_usage_series）：
    桶的 at = 日桶 at + 序号*3600，所以每个桶恰好覆盖一个整点区间，跨桶
    求和不会重复也不会漏。

    at 早于日桶 at 的行（极少数时区在本地午夜切换夏令时，午夜那一刻不存在）
    放不进格点：整张小时表摘掉并留痕（`hours` 记为 None），求和侧看到没有表
    就退回按小时分组的冷路径（日桶本身照常，日窗口不受影响）。留痕是为了
    挡住「摘掉之后又来了这一天的行、把表重建出来」——重建的表缺了被摘掉的
    那批行，一旦被求和侧选中就是少算。

    hours_floor_at 是小时层的剪枝线：比它早的天不再折小时表。迟写/补写的
    行可能落回很久以前那天（日桶还留着），但那张表早被剪掉，重新建起来
    只会得到一张缺了其余小时的表——求和侧一旦用它就会少算，所以这里直接
    不折（求和侧另有 _hours_cover 兜底）。
    """
    floor = state.get("hours_floor_at")
    if floor is None or day["at"] < floor:
        return None
    at = row.get("at") or 0
    day_at = day["at"]
    hours = day.get("hours")
    if hours is None and "hours" in day:
        # 这天的小时表被摘过（午夜兜底）：不再重建，见 docstring。
        return None
    if at < day_at:
        day["hours"] = None
        return None
    if hours is None:
        hours = day["hours"] = {}
    hour = str(int((at - day_at) // 3600))
    sub = hours.get(hour)
    if sub is None:
        sub = hours[hour] = app._new_window_snapshot_bucket(day_at + int(hour) * 3600)
    return sub


def _prune_hour_buckets(state, days, newest_key):
    """丢掉保留窗口之外的日桶里的小时表，并把 hours_floor_at 抬到剪枝线。

    小时层比日桶短命：它只服务最近几天的整点窗口（见 _USAGE_HOUR_KEEP_DAYS）。
    剪枝按天走（与 _prune_day_buckets 同一套算术），所以实际保留在
    keep_days 与 keep_days+1 天之间。hours_floor_at 的语义与 days_floor 相同
    ——「这份状态的小时层从哪个时刻起是完整的」——更早的整点窗口一律退回
    冷路径，宁可多扫一次，不能少算一个桶。
    """
    horizon_at = app._day_key_start(newest_key) - app._usage_hour_keep_days() * 86400
    horizon = app._local_day_key(horizon_at)
    for key in list(days):
        if key < horizon and "hours" in days[key]:
            # 与午夜兜底同一个留痕：表置 None 而不是删键。剪枝线（下面那条）
            # 本来也挡着重建，但留痕让「这张表不可用」成为桶自己的事实，
            # 求和侧与折叠侧不必再依赖两条线的一致性。
            days[key]["hours"] = None
    floor = state.get("hours_floor_at")
    if floor is None or floor < horizon_at:
        state["hours_floor_at"] = horizon_at


def _hours_cover(state, since):
    """这份状态的小时层能否服务起点为 `since` 的窗口。

    hours_floor_at 是剪枝线（见 _prune_hour_buckets）：比它早的窗口可能少了
    被剪掉的小时表，只能退回扫描。它最早也要折到第一个新的一天才会记下
    （没折过就是 None，此时谁都不服务——调用方总是先折到文件尾）。
    """
    floor = state.get("hours_floor_at")
    return floor is not None and since >= floor


def _hours_floor_on_adopt(days, stored):
    """采用 checkpoint 时的小时层剪枝线：取「文件里的」与「按最新一天现算」
    的较晚者。

    较晚者一定安全：剪枝线只会往前抬，抬高了最多是少服务几天（那些窗口
    退回冷路径），永远不会服务一张被剪过的表。两条都挡住同一条路——拿
    不完整的表当完整（那是这个层唯一会算错数的方向）：文件里那条可能是
    别的保留天数下写的，现算这条跟着当前 WB_USAGE_HOUR_KEEP_DAYS 走。
    """
    recomputed = None
    if days:
        recomputed = app._day_key_start(max(days)) - app._usage_hour_keep_days() * 86400
    if stored is None:
        return recomputed
    if recomputed is None:
        return stored
    return max(stored, recomputed)


def _add_usage_bucket(dst_map, key, src):
    """把一个 by_model* 桶并入同键的桶（不存在就整只拷进来）。"""
    dst = dst_map.get(key)
    if dst is None:
        dst_map[key] = app._copy_usage_bucket(src)
        return
    for field in app._USAGE_CACHE_BUCKET_NUMBERS:
        dst[field] += src.get(field) or 0
    for acct, count in src["accounts"].items():
        dst["accounts"][acct] = dst["accounts"].get(acct, 0) + count


def _add_usage_snapshot(dst, src):
    """把一份窗口半快照按字段并入另一份（日桶求和用）。

    逐字段相加，不是重折：日桶是不可变的聚合，窗口只是它们的和。started
    是每份快照各自的创建时刻，不是累计量，跳过。
    """
    for field in app._USAGE_DAY_SNAPSHOT_FIELDS:
        dst[field] += src.get(field) or 0
    for mid, count in src["cost_missing"].items():
        dst["cost_missing"][mid] = dst["cost_missing"].get(mid, 0) + count
    for mid, bucket in src["by_model"].items():
        app._add_usage_bucket(dst["by_model"], mid, bucket)
    for mid, realms in src["by_model_realm"].items():
        for rr, bucket in realms.items():
            app._add_usage_bucket(dst["by_model_realm"].setdefault(mid, {}), rr, bucket)
    for mid, realms in src["by_model_acct"].items():
        for rr, accts in realms.items():
            tgt = dst["by_model_acct"].setdefault(mid, {}).setdefault(rr, {})
            for acct, bucket in accts.items():
                app._add_usage_bucket(tgt, acct, bucket)


def _add_analytics_models(dst, src):
    """把一份 {model: {requests, tokens, reasoning, cost_cny}} 并入另一份。"""
    for mid, stat in src.items():
        tgt = dst.get(mid)
        if tgt is None:
            dst[mid] = dict(stat)
            continue
        for field in ("requests", "tokens", "reasoning", "cost_cny"):
            tgt[field] += stat.get(field) or 0


def _add_analytics_window_maps(dst, src, half=_ANALYTICS_WINDOW):
    """把一份窗口形状的 analytics maps 并入另一份（日桶求和用）。

    日桶本身就是 _ANALYTICS_WINDOW 那一半的形状（window / window_models），
    所以这里只动这两个键；realms / last_at 照并，虽然 _merge_analytics_halves
    最终取的是 all-time 侧的值。
    """
    stat, models = half
    app._add_analytics_stat(dst["summary"], src["summary"])
    for uid, entry in src["accts"].items():
        tgt = dst["accts"].get(uid)
        if tgt is None:
            tgt = dst["accts"][uid] = {
                "uid": uid, "nickname": uid, "realm": entry["realm"],
                "domain": "", stat: app._new_analytics_stat(), models: {}}
        app._add_analytics_stat(tgt[stat], entry[stat])
        app._add_analytics_models(tgt[models], entry[models])
    for mid, entry in src["models"].items():
        tgt = dst["models"].get(mid)
        if tgt is None:
            tgt = dst["models"][mid] = {"model": mid,
                                        stat: app._new_analytics_model_stat()}
        app._add_analytics_stat(tgt[stat], entry[stat])
    for kid, entry in src["keys"].items():
        tgt = dst["keys"].get(kid)
        if tgt is None:
            tgt = dst["keys"][kid] = {
                "key": kid, stat: app._new_analytics_stat(),
                models: {}, "realms": {}, "last_at": 0}
        app._add_analytics_stat(tgt[stat], entry[stat])
        app._add_analytics_models(tgt[models], entry[models])
        for rr, count in entry["realms"].items():
            tgt["realms"][rr] = tgt["realms"].get(rr, 0) + count
        if entry["last_at"] > tgt["last_at"]:
            tgt["last_at"] = entry["last_at"]


def _copy_analytics_window_maps(maps):
    """一份窗口形状 maps 的深拷贝（落盘用，形状同 _new_analytics_maps()）。

    日桶/小时桶还会多带 at（两者都有）与 hours 子表（日桶）：照原样拷贝、
    键序保持折叠时的插入顺序——checkpoint 不排序，加载回来要与冷启动逐字节
    一致（见 _usage_cache_write）。
    """
    out = {"summary": dict(maps["summary"]), "accts": {}, "models": {}, "keys": {}}
    for uid, entry in maps["accts"].items():
        copy = dict(entry)
        copy["window"] = dict(entry["window"])
        copy["window_models"] = app._copy_analytics_models(entry["window_models"])
        out["accts"][uid] = copy
    for mid, entry in maps["models"].items():
        out["models"][mid] = {"model": mid, "window": dict(entry["window"])}
    for kid, km in maps["keys"].items():
        copy = dict(km)
        copy["window"] = dict(km["window"])
        copy["window_models"] = app._copy_analytics_models(km["window_models"])
        copy["realms"] = dict(km["realms"])
        out["keys"][kid] = copy
    if "at" in maps:
        out["at"] = maps["at"]
    hours = maps.get("hours")
    if hours is not None:
        out["hours"] = {h: app._copy_analytics_window_maps(sub)
                        for h, sub in hours.items()}
    return out


def _scan_usage_snapshot_window_days(r, since, until, pricing_on=None):
    """窗口半的冷路径：整段扫一遍，先按日分桶再相加。

    日桶状态不可用（还没折过、被剪枝、折叠出错）时走这里。结果必须与日桶
    状态给出的窗口半逐字节一致：窗口起点是本地午夜（until 给出时终点也是
    本地午夜），两边装的是同一批行、同一个「按日分组」的求和口径，只是桶
    一个现折、一个存量。

    状态冷时它是窗口请求的直接答案（不折状态，重折留给 all-time 视图与
    预热器，见 _usage_snap_state_cold）；其余情形它紧跟一次 all-time 折叠
    （_usage_snapshot_window_from_days 先折到文件尾才发现日桶不够用），
    行级记忆几乎全中：同一批行刚在 all-time 半算过价与日键。窗口外的行由
    skip 挡在解析之前，这条路只付窗口内那批行。价表照样在本函数开头取一次。
    """
    pricing = app._pricing_inputs(pricing_on)
    days = {}

    def fold(row):
        at = row.get("at") or 0
        if since and at < since:
            return
        if until and at > until:
            return
        key = app._local_day_key(at)
        bucket = days.get(key)
        if bucket is None:
            bucket = days[key] = app._empty_stats()
        app._fold_usage_snapshot(row, bucket, r, None, None, pricing_on,
                             pricing=pricing)

    _, error = app._scan_usage_from(
        0, fold,
        skip=lambda line: app._line_outside_window(line, since or None,
                                               until or None),
        skip_raw=lambda raw: app._line_outside_window_bytes(raw, since or None,
                                                        until or None),
        bounds=(since or None, until or None))
    if error is not None:
        app.log(f"usage snapshot read failed: {error}")
    snap = app._empty_stats()
    for key in sorted(days):
        app._add_usage_snapshot(snap, days[key])
    return snap


def _scan_usage_snapshot_window_hours(r, since, until, pricing_on=None):
    """窗口半的冷路径：整段扫一遍，先按小时分桶再相加。

    小时层状态不可用（还没折过、被剪枝、折叠出错、那天的格点不成立）时走
    这里。结果必须与小时桶状态给出的窗口半逐字节一致：窗口起点是本地整点
    （until 给出时终点也落在同一套格点上），两边装的是同一批行、同一个
    「按（日，小时）分组」的求和口径，只是桶一个现折、一个存量。

    分组与 _usage_hour_bucket 同一套算术（日键 + 离午夜多少个 3600 秒），
    但这里对 at 早于本地午夜的行照折不误（键可以是负的）：状态侧那种行会
    把整张小时表摘掉、窗口退回这条路径，所以这条路径必须把它们算进去。
    排序按 (日键, 序号) 数值序，与状态侧的遍历顺序一致。

    价表在本函数开头取一次，行级记忆（见「行级结果记忆」）跟着这一批扫描
    走：同一批行通常刚在 all-time 半算过价与日键，这里几乎全中。
    """
    pricing = app._pricing_inputs(pricing_on)
    hours = {}
    day_ats = {}

    def fold(row):
        at = row.get("at") or 0
        if since and at < since:
            return
        if until and at > until:
            return
        key = app._local_day_key(at)
        day_at = day_ats.get(key)
        if day_at is None:
            day_at = day_ats[key] = app._day_key_start(key)
        hour = int((at - day_at) // 3600)
        bucket = hours.get((key, hour))
        if bucket is None:
            bucket = hours[(key, hour)] = app._empty_stats()
        app._fold_usage_snapshot(row, bucket, r, None, None, pricing_on,
                             pricing=pricing)

    _, error = app._scan_usage_from(
        0, fold,
        skip=lambda line: app._line_outside_window(line, since or None,
                                               until or None),
        skip_raw=lambda raw: app._line_outside_window_bytes(raw, since or None,
                                                        until or None),
        bounds=(since or None, until or None))
    if error is not None:
        app.log(f"usage snapshot read failed: {error}")
    snap = app._empty_stats()
    for key in sorted(hours):
        app._add_usage_snapshot(snap, hours[key])
    return snap


def _scan_usage_analytics_window_days(realm, since, until, stop_at=None,
                                      pricing_on=None):
    """窗口半 analytics 的冷路径：按日分桶再相加（见 snapshot 版）。"""
    pricing = app._pricing_inputs(pricing_on)
    days = {}

    def fold(row):
        at = row.get("at") or 0
        if since is not None and at < since:
            return
        if until is not None and at > until:
            return
        key = app._local_day_key(at)
        maps = days.get(key)
        if maps is None:
            maps = days[key] = app._new_analytics_maps()
        app._fold_usage_analytics(row, realm, maps, app._ANALYTICS_WINDOW, pricing_on,
                              pricing=pricing)

    _, error = app._scan_usage_from(
        0, fold, stop_at=stop_at,
        skip=lambda line: app._line_outside_window(line, since, until),
        skip_raw=lambda raw: app._line_outside_window_bytes(raw, since, until),
        bounds=(since, until))
    if error is not None:
        app.log("compute_usage_analytics failed: %s" % error)
    out = app._new_analytics_maps()
    for key in sorted(days):
        app._add_analytics_window_maps(out, days[key])
    return out


def _scan_usage_analytics_window_hours(realm, since, until, stop_at=None,
                                       pricing_on=None):
    """窗口半 analytics 的冷路径（起点整小时）：按小时分桶再相加。

    小时层不可用（还没折过、被剪枝、折叠出错、until 切在桶中间）时走这里。
    结果必须与小时桶状态给出的窗口半逐字节一致：两边装的是同一批行、同一个
    「按小时分组」的求和口径，只是桶一个现折、一个存量。

    分桶与折叠侧同一条规则（离那天的本地午夜多少秒）；本地午夜落在不存在
    的小时里时这一天的小时键会变成负数，求和照样把它算进去（分组只是浮点
    结合顺序的载体），所以这条冷路径不依赖格点是否成立。

    价表在本函数开头取一次，行级记忆（见「行级结果记忆」）跟着这一批扫描走。
    """
    pricing = app._pricing_inputs(pricing_on)
    days = {}

    def fold(row):
        at = row.get("at") or 0
        if since is not None and at < since:
            return
        if until is not None and at > until:
            return
        key = app._local_day_key(at)
        day = days.get(key)
        if day is None:
            day = days[key] = (app._day_key_start(key), {})
        day_at, hours = day
        hour = str(int((at - day_at) // 3600))
        maps = hours.get(hour)
        if maps is None:
            maps = hours[hour] = app._new_analytics_maps()
        app._fold_usage_analytics(row, realm, maps, app._ANALYTICS_WINDOW, pricing_on,
                              pricing=pricing)

    _, error = app._scan_usage_from(
        0, fold, stop_at=stop_at,
        skip=lambda line: app._line_outside_window(line, since, until),
        skip_raw=lambda raw: app._line_outside_window_bytes(raw, since, until),
        bounds=(since, until))
    if error is not None:
        app.log("compute_usage_analytics failed: %s" % error)
    out = app._new_analytics_maps()
    for key in sorted(days):
        _day_at, hours = days[key]
        for hour in sorted(hours, key=int):
            app._add_analytics_window_maps(out, hours[hour])
    return out


def _new_series_bucket(at):
    """一个时间序列桶；键序与 _usage_timeseries_uncached 的输出逐字一致。"""
    return {"at": at, "requests": 0, "errors": 0, "prompt_tokens": 0,
            "completion_tokens": 0, "reasoning_tokens": 0, "cached_tokens": 0,
            "total_tokens": 0, "credit": 0.0}


def _feed_series_bucket(bucket, row):
    """一行折进一个序列桶（日桶或小时桶）。

    口径与 _usage_timeseries_uncached 的折叠逐条一致：completed 计 requests
    与令牌，其它结果（含客户端中止）计 errors；credit 只要不是客户端中止就
    累加。
    """
    outcome = app.row_outcome(row)
    n = int(row.get("_agg_count") or 1)
    if outcome == "completed":
        bucket["requests"] += n
        for field in ("prompt_tokens", "completion_tokens", "reasoning_tokens",
                      "cached_tokens", "total_tokens"):
            bucket[field] += (row.get(field) or 0)
    else:
        bucket["errors"] += n
    if outcome != "client_aborted":
        bucket["credit"] += (row.get("credit") or 0)


def _series_credit_entry(at, row):
    """一条计费行的载荷：整段扫描与增量缓冲共用的字段表。

    两边的条目会出现在同一个响应的 credits 数组里，键序也是响应字节的
    一部分，所以只能有一份定义。
    """
    return {"at": at, "iso": row.get("iso") or "",
            "model": row.get("model") or "",
            "account": row.get("account") or "",
            "credit": row.get("credit") or 0,
            "total_tokens": row.get("total_tokens") or 0}


def _series_credit_push(credits, row, at):
    """把一条带 credit 的行放进「最近 50 条」缓冲。

    整段扫描返回的 credits 是窗口内按 at 倒序的前 50 条；缓冲里始终留着
    最新的一批（至少 50 条，涨到 100 条时裁回 50），于是任何后缀窗口
    （today/week/month 都是）的前 50 条都在这批里——比缓冲最旧一条还旧的
    行不可能是窗口的前 50 条。at 相同时两边都是稳定排序，顺序（日志顺序）
    一致。
    """
    credits.append(app._series_credit_entry(at, row))
    if len(credits) > app._SERIES_CREDITS_KEEP * 2:
        credits.sort(key=lambda item: item.get("at") or 0, reverse=True)
        del credits[app._SERIES_CREDITS_KEEP:]


def _series_minute_key(at):
    """行 -> 它所属的分钟桶键：epoch 分钟（向下取整）。

    键用 epoch 分钟而不是「离本地午夜多少秒」：分钟窗口的起点是任意分钟格点
    （自定义区间的 since），不锚在本地午夜上，所以桶的格点也取绝对分钟；
    这样跨午夜、跨小时都是同一张表，切片不必按天分组。
    """
    return int(at // 60)


def _fold_usage_series_minute(state, row, at):
    """一行折进分钟环（与日/小时桶同一 realm 过滤、同一折叠口径）。

    保留线以下的桶不建（建了也会被下一次剪枝丢掉）：窗口要服务得上的行都在
    max_at - 6h 之上，更早的行折进来只是白建一个马上被剪的桶。
    """
    key = app._series_minute_key(at)
    if key * 60 < state["max_at"] - app._SERIES_MINUTE_WINDOW:
        return
    minutes = state["minutes"]
    bucket = minutes.get(key)
    if bucket is None:
        bucket = minutes[key] = app._new_series_bucket(key * 60)
        if len(minutes) > app._SERIES_MINUTE_RING_CAP:
            app._prune_series_minutes(state)
    app._feed_series_bucket(bucket, row)


def _prune_series_minutes(state):
    """丢掉保留线（max_at - 6h）以下的分钟桶。

    只按 max_at 剪，不跟日桶的 32 天剪枝线：分钟环的覆盖范围就是它自己的
    保留窗口，与日桶保留多少天无关。判定与 _fold_usage_series_minute 的
    跳过条件同一条（桶的 at 严格小于保留线），两边不会出现「建的桶马上被剪」
    或「剪了还需要的桶」。
    """
    horizon = state["max_at"] - app._SERIES_MINUTE_WINDOW
    minutes = state["minutes"]
    for key in [k for k in minutes if k * 60 < horizon]:
        del minutes[key]


def _fold_usage_series(row, r, state):
    """一行折进时间序列状态：日桶 + 小时桶 + 分钟环 + credit 缓冲。"""
    at = row.get("at") or 0
    if at > state["max_at"]:
        # 折过的最大 at：窗口上界（hi=now）只要不低于它，存量桶就都在窗口内。
        # 越界的行（时钟回拨/补写）会让它偏大，那只是更保守，方向安全。
        state["max_at"] = at
    bucket = app._usage_day_bucket(state, row, r, app._day_series_bucket)
    if bucket is None:
        return
    app._feed_series_bucket(bucket, row)
    # 分钟环放在小时桶的午夜兜底之前：兜底会 return（那一天的 hours 摘掉），
    # 而分钟环与日/小时格点无关，漏折一行就会让它的覆盖出现空洞。
    app._fold_usage_series_minute(state, row, at)
    if "hours" not in bucket:
        if state.get("history_days") and (row.get("credit") or 0) > 0:
            app._series_credit_push(state["credits"], row, at)
        return
    if at < bucket["at"]:
        # 本地午夜落在不存在的小时里（极少数时区的夏令时正好在午夜切换）：
        # 这一天的行放不进小时格点，把 hours 摘掉让切片对这一天整体退回扫描
        # （日桶本身照常，step=86400 的切片不受影响）。
        bucket.pop("hours", None)
        return
    # 小时子桶按「离那天的本地午夜多少秒」切：窗口起点是本地午夜时，窗口
    # 序列的桶序号 k = 天序号*24 + 小时序号（夏令时不在日边界上时也一样，
    # 因为两边都是纯 epoch 算术；日边界被夏令时挪动的情形由 _series_slice
    # 的格点校验挡住）。键写成字符串，与 JSON 往返后的形状一致。
    hour = str(int((at - bucket["at"]) // 3600))
    sub = bucket["hours"].get(hour)
    if sub is None:
        sub = bucket["hours"][hour] = app._new_series_bucket(
            bucket["at"] + int(hour) * 3600)
    app._feed_series_bucket(sub, row)
    if (row.get("credit") or 0) > 0:
        app._series_credit_push(state["credits"], row, at)


def _usage_series_state_ready(r):
    """把 `r` 的时间序列状态推进到文件尾；返回 (state, offset, error)。

    调用方必须已持有 _series_state_lock。时间序列折叠不算价，所以状态只带
    realm 指纹（行没有 realm 字段时 row_realm() 会读它）。

    状态里的 `minutes_from` 是分钟环的完整线：从零折起（含 refold）时它是
    None（环对整份日志完整）；采用了一份没有分钟环的旧 checkpoint 时，环只
    对采用点之后折进来的行完整，那条线就是采用时的 max_at（见
    _usage_cache_adopt_series）。
    """
    state = app._series_state.get(r)
    history = 374 if r is None and app.USAGE_BOARD is not None else 0
    if state is None or state.get("history_days", 0) != history:
        state = app._series_state[r] = {
            "days": {}, "days_floor": None, "max_at": 0, "credits": [],
            "minutes": {}, "minutes_from": None,
            "hits": [], "hits_overflow": False,
            "offset": 0, "key": None, "realm": None, "tail": b"",
            "history_days": history,
            "pruned_stamp": None, "pruned_loaded": False}
    realm = app._realm_inputs()
    log_key = app._usage_log_key()
    pruned_stamp = wb_usage_io.pruned_stamp(app.USAGE_LOG)
    if state["key"] is None:
        # 全新状态（进程刚起来）：先问 checkpoint，问不到才从零折起。
        if not app._usage_cache_adopt_series(r, state, log_key, realm):
            state.update({"days": {}, "days_floor": None, "max_at": 0,
                          "credits": [], "minutes": {}, "minutes_from": None,
                          "hits": [], "hits_overflow": False,
                          "offset": 0, "tail": b"",
                          "pruned_stamp": pruned_stamp, "pruned_loaded": False})
    elif (state["realm"] != realm or state.get("pruned_stamp") != pruned_stamp
            or not app._log_resume_ok(state, log_key)):
        state.update({"days": {}, "days_floor": None, "max_at": 0,
                      "credits": [], "minutes": {}, "minutes_from": None,
                      "hits": [], "hits_overflow": False,
                      "offset": 0, "tail": b"",
                      "pruned_stamp": pruned_stamp, "pruned_loaded": False})
    state.update({"realm": realm, "key": log_key})
    offset, error = app._scan_usage_from(
        state["offset"], lambda row: app._fold_usage_series(row, r, state),
        skip_pruned=bool(state.get("pruned_loaded")))
    if error is None:
        state["offset"] = offset
        state["tail"] = app._log_tail_signature(offset)
        if not app._scan_batch_is_probe():
            state["pruned_loaded"] = True
            state["pruned_stamp"] = pruned_stamp
        # 折叠途中的剪枝是按上限触发的，收尾再剪一次，落盘的环就是保留窗口
        # 以内的那一批（状态不折时这里也不花时间：环大小 <= 上限）。
        app._prune_series_minutes(state)
    return state, offset, error


def _series_output_bucket(bucket):
    """存量桶 -> 输出桶（键序固定；日桶的 hours 子表不进输出）。"""
    return {"at": bucket["at"], "requests": bucket["requests"],
            "errors": bucket["errors"], "prompt_tokens": bucket["prompt_tokens"],
            "completion_tokens": bucket["completion_tokens"],
            "reasoning_tokens": bucket["reasoning_tokens"],
            "cached_tokens": bucket["cached_tokens"],
            "total_tokens": bucket["total_tokens"], "credit": bucket["credit"]}


def _series_minute_grid_ok(lo):
    """窗口起点能否落在分钟环的格点上：lo 必须是 60 的整数倍。

    整段扫描的桶边界是 lo + k*60，存量分钟桶的边界是 epoch 分钟的整数倍；
    两组边界一一对应（可以整桶取用）当且仅当 lo 自己落在格点上。面板的
    datetime-local 输入给的就是整分钟（fromLocalInputValue 只到分钟），
    手写的带小数的 since 一律退回整段扫描。
    """
    return int(lo) == lo and int(lo) % 60 == 0


def _series_window_day_key(lo):
    """窗口起点 lo 的本地日键；取值超出平台 epoch 范围时返回 None。

    _local_day_key 走 time.localtime，手写的极大 since（例如 6e18）会让它抛
    OSError——那只是「这个窗口服务不了」的一种，按退回整段扫描处理，不该把
    端点打成 500。分钟切片拿这个键做 days_floor 覆盖判断，拿不到就退回扫描。
    """
    try:
        return app._local_day_key(lo)
    except (OSError, OverflowError, ValueError):
        return None


def _series_closed_cut_ok(state, lo_i, hi, step):
    """闭窗口的右边界能否由存量桶回答：hi 落在桶格点上，且直到它没有整秒行。

    桶按 at 严格切分（日/小时桶锚在本地午夜，分钟环锚在 epoch 分钟），所以
    hi 落在与桶同一条格点上时，「[lo, hi] 的行」与「at < hi 的桶」只差
    「恰好落在 hi 上的行」；那一刻有整秒行时桶切不出它，只能退回整段扫描
    （见 _closed_window_edge_ok）。取值离谱的 hi（手写 URL）按不成立处理，
    退回整段扫描——与 _series_window_day_key 的取值保护同一个用意。
    """
    if not app._closed_window_edge_ok(state, hi):
        return False
    if step == 60:
        try:
            return app._series_minute_grid_ok(hi)
        except (OverflowError, ValueError):
            return False
    try:
        hi_i = int(hi)
    except (OverflowError, ValueError):
        return False
    if hi_i != hi:
        return False
    return (hi_i - lo_i) % step == 0


def _series_slice_minutes(state, realm, lo, hi, day_key):
    """分钟环的切片；不满足对齐/覆盖条件时返回 None（退回整段扫描）。

    成立条件（缺一不可，任何一条不成立就退回整段扫描——正确性优先）：
      * 窗口起点是分钟格点（见 _series_minute_grid_ok）；
      * hi 不低于折过的最大 at：否则窗口上界会切进桶里，而桶是聚合值，
        切不出一半来（与日/小时切片同一条）。hi 切进数据里（闭窗口）时
        还要过闭窗口闸门（见 _series_closed_cut_ok）：hi 落在分钟格点上、
        且直到那一刻没有整秒行，才按「at < hi 的桶」切，恰好落在 hi 上的
        行由边沿账挡回整段扫描；
      * 窗口起点不早于 max_at - 6h：环的保留线，更早的窗口环里没有桶；
      * 窗口起点晚于 minutes_from：环只从那条线之后才完整（采用过没有
        分钟环的旧 checkpoint 时才有这条线，见 _usage_series_state_ready）；
      * 每个桶的 at 落在键*60 上且不晚于 max_at（形状校验之外的防御，
        与 _series_slice 对小时子桶的格点校验同一个用意）。
    输出桶与整段扫描逐条相同（同一批行、同一个网格、同一个累加口径），
    credits 与日/小时切片共用下面同一段选择。
    """
    minutes = state.get("minutes")
    if not minutes:
        # 空环（或状态里没有环）：这一份状态没有任何行落在保留窗口里。空环
        # 答不出窗口里的行，也不能把窗口静默答成空序列——退回整段扫描，
        # 由扫描给出真值（正确的空序列也由它给）。
        return None
    lo_i = int(lo)
    cut = False
    if hi < state["max_at"]:
        # 上界切进环里：闭窗口闸门不成立就退回整段扫描（结果不变）。
        if not app._series_closed_cut_ok(state, lo_i, hi, 60):
            return None
        cut = True
    if not app._series_minute_grid_ok(lo):
        return None
    if lo_i < state["max_at"] - app._SERIES_MINUTE_WINDOW:
        return None
    minutes_from = state.get("minutes_from")
    if minutes_from is not None and lo_i <= minutes_from:
        return None
    if day_key is None:
        # 直接调用（测试）时补上；取值离谱（见 _series_window_day_key）就退回。
        day_key = app._series_window_day_key(lo)
        if day_key is None:
            return None
    if not app._days_cover(state, day_key):
        return None
    if state.get("history_days") and cut and len(state["credits"]) >= app._SERIES_CREDITS_KEEP:
        stamps = [entry["at"] for entry in state["credits"]]
        if min(stamps) >= lo and sum(lo <= at <= hi for at in stamps) < app._SERIES_CREDITS_KEEP:
            return None
    series = []
    for key in sorted(minutes):
        sub = minutes[key]
        at = int(sub["at"])
        if at != key * 60 or at > state["max_at"]:
            return None
        if at < lo_i:
            continue
        if cut and at >= hi:
            # 闭窗口：hi 那一刻归后一桶（桶按 at 严格切分），只取 at < hi
            # 的桶；那一刻有整秒行时上面已经退回。
            break
        out = app._series_output_bucket(sub)
        # 整段扫描的桶 at 是 lo + k*60，类型跟着 lo 走（int 或 float）；
        # 存量桶的 at 是整数，这里按 lo 的类型对齐，两边的 JSON 字节才一致。
        out["at"] = int(at) if isinstance(lo, int) else float(at)
        series.append(out)
    return app._series_payload(state, realm, lo, hi, 60, series)


def _series_payload(state, realm, lo, hi, step, series):
    """切片载荷的公共部分：窗口头 + credit 历史。

    credit 历史：缓冲按 at 倒序稳定排序后取窗口内的前 50 条——与整段扫描
    的选择逐条相同（见 _series_credit_push 的论证）。窗口的两端都要过滤：
    缓冲收的是整份日志的计费行，闭窗口的上界切进缓冲里时（hi < max_at），
    at > hi 的行不属于窗口，整段扫描不会收它们，切片也必须裁掉。
    """
    credits = sorted(state["credits"], key=lambda item: item.get("at") or 0,
                     reverse=True)
    credits = [c for c in credits
               if lo <= (c.get("at") or 0) <= hi][:app._SERIES_CREDITS_KEEP]
    return {"ok": True, "realm": realm or "all",
            "bucket_seconds": step, "since": lo, "until": hi,
            "series": series, "credits": credits}


def _series_slice(state, realm, lo, hi, step, day_key):
    """窗口序列 = 日桶/小时桶/分钟环的切片；不满足对齐条件时返回 None。

    成立条件（缺一不可，任何一条不成立就退回整段扫描——正确性优先）：
      * 窗口起点是本地午夜（day_key 由 _window_day_key 给出）；
      * 桶宽是 3600 或 86400（与窗口对齐的两种）；
      * days_floor 覆盖窗口起点（剪枝/更早的天没折过就只能整段扫）；
      * hi 不低于折过的最大 at，否则窗口上界会切掉桶里的行；hi 切进数据里
        （闭窗口）时还要过闭窗口闸门（见 _series_closed_cut_ok）：hi 落在
        同一套桶格点上、且直到那一刻没有整秒行，才按「at < hi 的桶」切，
        恰好落在 hi 上的行由边沿账挡回整段扫描；
      * 每个桶的 at 落在 lo + k*step 的格点上。这一条同时挡住夏令时：日长
        不是 86400 秒的那天之后，每一天的本地午夜都不再落在 86400 的格点上，
        于是自动退回整段扫描。时区没有夏令时（cn/路由器）时恒真。

    桶宽 60 走分钟环（条件见 _series_slice_minutes），它不要求窗口起点是
    本地午夜，只要求落在分钟格点上。
    """
    if step == 60:
        return app._series_slice_minutes(state, realm, lo, hi, day_key)
    if step not in (3600, 86400):
        return None
    lo_i = int(lo)
    cut = False
    if hi < state["max_at"]:
        # 上界切进桶里：闭窗口闸门不成立就退回整段扫描（结果不变）。
        if not app._series_closed_cut_ok(state, lo_i, hi, step):
            return None
        cut = True
    if not app._days_cover(state, day_key):
        return None
    series = []
    done = False
    for key in sorted(state["days"]):
        if key < day_key or done:
            continue
        bucket = state["days"][key]
        day_at = int(bucket["at"])
        if (day_at - lo_i) % 86400:
            return None
        if step == 86400:
            if cut and day_at >= hi:
                # 闭窗口：hi 那一刻归后一桶（桶按 at 严格切分），只取
                # at < hi 的桶；那一刻有整秒行时上面已经退回。这一天及其后
                # 的桶都在窗口外，done 把循环收口。
                done = True
                continue
            series.append(app._series_output_bucket(bucket))
            continue
        hours = bucket.get("hours")
        if hours is None:
            # 这一天的小时格点不成立（见 _fold_usage_series 的午夜兜底）：
            # 整个窗口退回整段扫描，不能只跳过这一天。
            return None
        for hour in sorted(hours, key=int):
            sub = hours[hour]
            if int(sub["at"]) != day_at + int(hour) * 3600:
                return None
            if (int(sub["at"]) - lo_i) % 3600:
                return None
            if cut and int(sub["at"]) >= hi:
                # 闭窗口的右边界（放在格点校验之后——错开的桶要先退回扫描）。
                done = True
                break
            series.append(app._series_output_bucket(sub))
    return app._series_payload(state, realm, lo, hi, step, series)


def _top_models(bucket, top_n=KEY_MODEL_TOP_N):
    """Split a model bucket into the N busiest models plus one remainder.

    The remainder is flagged with `other` rather than being recognised by its
    label, so a model genuinely called "(其他)" cannot be mistaken for it.
    """
    items = sorted(bucket.items(), key=lambda kv: (-kv[1]["tokens"], -kv[1]["requests"], kv[0]))
    head = [{"model": mid, "requests": s["requests"], "tokens": s["tokens"],
             "reasoning": s["reasoning"]} for mid, s in items[:top_n]]
    rest = items[top_n:]
    other = None
    if rest:
        other = {
            "model": "(其他)",
            "other": True,
            "models": len(rest),
            "requests": sum(s["requests"] for _, s in rest),
            "tokens": sum(s["tokens"] for _, s in rest),
            "reasoning": sum(s["reasoning"] for _, s in rest),
        }
    return head, other
