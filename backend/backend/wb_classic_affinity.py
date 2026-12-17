"""Account selection, affinity and request fingerprints. See wb_proxy for runtime composition."""

from collections import OrderedDict, deque
import hashlib
import json
import os
import re
import threading
import time
import wb_pool_scope


def initialize(runtime):
    global app
    app = runtime
    # ---------------------------------------------------------------------------
    # Prefix-based session affinity (PATCHED-BY-OPS)
    # ---------------------------------------------------------------------------
    # 上游 prompt cache 是【账号级】的：只有同一个账号再次看到相同前缀才会命中。
    # 实测证据（wk 实例 11 个号）：8 次完全相同的前缀请求被轮询分散到 8 个账号，
    # 缓存率全部为 0%；而带上会话标识固定落到同一账号时，第 2 次起缓存率即 95.2%。
    #
    # sub2api / DSH 等客户端并不发送 X-Conversation-Id 之类的会话标识，
    # 于是 hub 走纯轮询，同一对话每一轮都换账号，缓存必然归零。
    #
    # 这里在缺少显式会话键时，用【对话稳定前缀】派生亲和键：
    # 取消息列表的前两条（system + 首条 user），它们在整段对话生命周期内不变，
    # 因此同一对话的每一轮都会落到同一账号；而不同对话的首条 user 不同，
    # 依旧会分散到各账号，负载均衡不受影响。
    app.AFFINITY_BY_PREFIX = os.environ.get("WB_AFFINITY_BY_PREFIX", "1").lower() not in (
        "0", "false", "no", "off")
    app.AFFINITY_DEBUG = os.environ.get("WB_AFFINITY_DEBUG", "0").lower() in (
        "1", "true", "yes", "on")
    # 亲和的上限：对话超过这么多条消息后不再绑定账号。
    #
    # 为什么需要上限：亲和把整段对话钉在同一个账号上，而对话的上下文是单调
    # 增长的，于是那一个账号要反复接收越来越大的请求体。实测（wk4 实例，
    # 2026-10-08，333 个请求）请求体与上游断连率的关系：
    #
    #     msgs <150    82 个请求   断连率  0.0%
    #     msgs 150-300 59 个请求   断连率  3.4%
    #     msgs 300-400 64 个请求   断连率  7.8%
    #     msgs 400-500 50 个请求   断连率 10.0%
    #
    # 断连（TimeoutError / RemoteDisconnected）会触发重试，把一个 8.8s 的请求
    # 拖到 11.6s，首字延迟随之翻倍。超过阈值后放弃亲和，让这个对话重新参与
    # 轮询：代价是它丢掉前缀缓存，收益是断连和重试消失。
    #
    # 阈值不能设得太低，否则会波及正常长度的对话（本实例 94% 的请求缓存命中率
    # 来自亲和）。设 0 表示不限制，保持 1.6.x 的原有行为。
    app.AFFINITY_MAX_MSGS = int(os.environ.get("WB_AFFINITY_MAX_MSGS", "400") or 0)
    # 超限对话改成【页内轮转】而不是撒到整个池子。
    #
    # 为什么：整池轮转下每个账号要等「池子大小」轮才再见到这段对话，间隔一旦
    # 超过上游缓存的存活期就整段漏。线上实测（2026-10-10，37706 条请求）：超限
    # 对话占 59% 的 prompt token，却贡献了 64% 的漏掉量，签名是只命中约 24k 的
    # 系统提示（账号见过同一客户端的系统提示、没见过这段历史）——典型的「落在
    # 没预热过的账号上」。页内轮转把「再见到」的周期从「池子大小」轮缩到 size
    # 轮，页里每个账号都留着前缀；同时超大请求体仍摊在 size 个账号上，不是压回
    # 一个（那正是 400 条上限要解决的断连问题）。
    #
    # 取值：≥2 = 页大小（账号数）；1 = 和普通对话一样钉住（等于取消上限）；
    # 0 = 保持 1.6.x 的整池轮转。页的划分见 wb_accounts.AccountPool._page_slice。
    app.AFFINITY_PAGE_SIZE = int(os.environ.get("WB_AFFINITY_PAGE_SIZE", "3") or 0)
    #: 单发 /v1/messages 落到几个号上。0 = 关闭（回落现状：被首条 user 文本打散到整池）。
    app.MSGSTAT_SHARDS = int(os.environ.get("WB_MSGSTAT_SHARDS", "0") or 0)
    #: 亲和键每天换一次盐：同一 (key, 模型, system, tools) 组合的 conversation id
    #: 每天重新开一桶，避免上游把几千个不相干的单发调用聚成同一条会话。
    app.MSGSTAT_DAILY_SALT = os.environ.get(
        "WB_MSGSTAT_DAILY_SALT", "1").strip().lower() not in ("0", "false", "no", "off")
    app.LOG_BUFFER = deque(maxlen=2000)
    app._LOG_LOCK = threading.Lock()
    app._LOG_COUNTER = 0
    # ------------------------------------------------- 账号手机号脱敏（隐私出口）
    # 账号池里多数账号把手机号当昵称用，而面板要把它显示出来。真值只保留在内存对象
    # 与 accounts/*.json 磁盘文件里；**所有出口**（面板 JSON、导出件、看板日志、
    # 控制台 stderr）一律换成 138****1234。
    #
    # 为什么值级正则带 ^$ 锚点、文本级正则带 (?!\d)/(?<!\d) 边界：面板载荷里有 26 位
    # 订单号（deal_name）、10 位时间戳、11 位以上的 token 计数，裸匹配 1[3-9]\d{9}
    # 会把它们切一段出来当成手机号改掉——那是数据损坏，不是脱敏。
    #
    # 首三位 1[3-9]\d 仍要求连续（真实号码不会是 1-38-…）；只在 3-4-4 分组之间容忍
    # 常见书写分隔符（- . · 空格 制表符）。刻意不含换行，避免跨行把两段数字拼成号码。
    # 分隔符容忍不削弱「大数字不被切段」这条保证：26 位订单号是连续数字，10 位时间戳
    # 根本凑不满 11 位，二者的数字边界 (?!\d)/(?<!\d) 依旧成立。
    app._PHONE_EXACT = re.compile(r"^1[3-9]\d{9}$")
    app._PHONE_SEP = r"[ \t\-.·]?"
    # 文本级还要挡住「标识符里恰好有一段 3-4-4 数字」：#581 的国内号 uid
    # `6ef20bf4-76fa-4085-b179-97517476cc1e` 里的 `179-97517476` 满足 3-4-4 形状，
    # 掩码后 uid 变成 `…b179****7476cc1e`，面板拿这个假 uid 回传，
    # `AccountPool.get()` 永远返回 None → 404 no such account → 前端「操作失败」。
    # 左右都要求不是标识符字符（字母 / 数字 / 下划线），散文里的号码不受影响
    # （中文、空格、标点都是合法边界）。
    app._PHONE_IN_TEXT = re.compile(
        r"(?<![0-9A-Za-z_])(1[3-9]\d)" + app._PHONE_SEP + r"(\d{4})" + app._PHONE_SEP
        + r"(\d{4})(?![0-9A-Za-z_])"
    )
    # 键名本身承载标识符：这些值里的数字串不是手机号，一律原样返回。
    # 值级正则（_mask_phone）只看 nickname，不受影响。
    app._IDENTITY_KEYS = frozenset((
        "uid", "account", "accountId", "id", "file", "path", "machineId",
        "sessionId", "key", "token", "accessToken", "refreshToken",
    ))


def current_account():
    """Account used for display purposes (health / usage summaries)."""
    return app.representative_account(scope=app._representative_text_scope())


def _representative_text_scope():
    """Keep the old text-only display when pool separation is enabled."""
    if wb_pool_scope.separation_enabled():
        return wb_pool_scope.SCOPE_TEXT
    return None


def representative_account(realm=None, scope=None):
    """Pool representative with a legacy-pool compatibility fallback.

    AccountPool accepts ``scope``; test and embedding pools written before
    pool separation only accept ``realm``. Catalog refresh, health summaries
    and media catalog reads all need the same seam, so the fallback lives
    here instead of being repeated at every call site.
    """
    if app.POOL is None:
        return None
    if scope is not None:
        try:
            return app.POOL.representative(realm=realm, scope=scope)
        except TypeError as exc:
            if "unexpected keyword argument" not in str(exc):
                raise
    return app.POOL.representative(realm=realm)


def quota_scan_interval_hours():
    """The polling period the quota scanner runs on, for the panel caption."""
    try:
        import wb_quota_scan
        return int(getattr(wb_quota_scan, "SCAN_INTERVAL", 6 * 3600) // 3600)
    except Exception:
        return 6


def quota_scan_snapshot(limit=12):
    """Recent quota-scan rows, or [] when the module cannot answer.

    A broken state file must never take the settings page down with it.
    """
    try:
        import wb_quota_scan
        return wb_quota_scan.snapshot(app.ACCOUNTS_DIR, limit=limit)
    except Exception:
        return []


def affinity_route(messages):
    """This conversation's (session_key, page).

    `session_key` is the stable conversation key; `page` is the (index, size)
    of the pool page a conversation past AFFINITY_MAX_MSGS rotates over, or
    None for every other case (short conversations, the page switched off, and
    conversations whose client supplied its own session key). Both come from
    the same head hash, so every turn of a conversation agrees on its key and
    its page without any server-side state.

    With ``affinity_stable_key_enabled`` the hashed head is longer: the default
    head is [system, first user], which two conversations with the same opening
    line share - they then overwrite each other's binding every turn and each
    turn lands on the other one's account, dropping the prefix cache each time.
    Adding the first assistant reply (and the user turn after it) makes the two
    keys diverge from the second turn on. The switch is on by default; an
    existing install can turn it off to restore the old key derivation.
    """
    if not app.AFFINITY_BY_PREFIX:
        return None, None
    try:
        msgs = messages or []
        if not msgs:
            return None, None
        head = msgs[:2]
        if app.affinity_stable_key_enabled() and len(msgs) > 2:
            # 只加「首条 assistant 回复」这一条：它是两个同开场白会话第一个必然
            # 不同的地方，又只占一轮的 token，哈希开销可忽略。system 提示相同
            # 时它同样稳定（同一会话每轮都能算出同一个键）。
            head = msgs[:3]
        digest = app._affinity_digest(head)
        key = "pfx-" + digest
        if app.AFFINITY_MAX_MSGS > 0 and len(msgs) > app.AFFINITY_MAX_MSGS:
            if app.AFFINITY_PAGE_SIZE > 1:
                page = (int(digest[:8], 16) % app.AFFINITY_PAGE_SIZE, app.AFFINITY_PAGE_SIZE)
                if app.AFFINITY_DEBUG:
                    app.log("affinity: %d msgs (> %d), page %d/%d"
                        % (len(msgs), app.AFFINITY_MAX_MSGS, page[0], page[1]))
                return key, page
            if app.AFFINITY_PAGE_SIZE == 1:
                # Pinned like any other conversation: the cap is switched off.
                return key, None
            if app.AFFINITY_DEBUG:
                app.log("affinity: skip %d msgs (> %d), letting the pool rotate"
                    % (len(msgs), app.AFFINITY_MAX_MSGS))
            return None, None
        return key, None
    except Exception:
        return None, None


def derive_affinity_key(messages):
    """Conversation key only; see affinity_route for the pool page."""
    return app.affinity_route(messages)[0]


def _affinity_digest(head):
    """sha256[:16] of a message head; shared by affinity_route and the prebind."""
    blob = json.dumps(head, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def affinity_prefix_key(messages, head=2):
    """'pfx-<digest>' for the first `head` messages, as affinity_route derives it."""
    if not messages:
        return None
    return "pfx-" + app._affinity_digest(messages[:head])


def _msgstat_text(message):
    content = (message or {}).get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                parts.append(str(part.get("text") or part.get("content") or ""))
            else:
                parts.append(str(part))
        return "".join(parts)
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=False, sort_keys=True)


def msgstat_affinity_key(key_id, chat):
    """Stable affinity key for a one-shot /v1/messages call, or None.

    A single-shot call is [system, user] and is never streamed; the user text
    differs on every call, so the prefix-derived key (affinity_route) differs
    too and every call round-robins onto a cold account. The upstream prompt
    cache is per account, so a cold account re-pays the whole system prefix.

    Hash only the parts that stay stable for one client configuration instead,
    and bucket the volatile tail over MSGSTAT_SHARDS so a few accounts stay
    warm. Returns None (prefix affinity) for anything that looks like a real
    conversation: streamed, or already past the first continuation.
    """
    if app.MSGSTAT_SHARDS <= 0 or not isinstance(chat, dict):
        return None
    msgs = chat.get("messages") or []
    if chat.get("stream") or len(msgs) > 3 or len(msgs) < 2:
        return None
    names = []
    for tool in (chat.get("tools") or []):
        fn = tool.get("function") if isinstance(tool, dict) else None
        name = fn.get("name") if isinstance(fn, dict) else None
        names.append(str(name or ""))
    stable = app._affinity_digest({
        "k": key_id or "",
        "m": chat.get("model") or "",
        "s": app._msgstat_text(msgs[0]),
        "t": sorted(names),
    })
    volatile = hashlib.sha256(
        json.dumps(msgs[1:], ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:8]
    key = "msgstat-%s-%d" % (stable, int(volatile, 16) % app.MSGSTAT_SHARDS)
    if app.MSGSTAT_DAILY_SALT:
        key += "-" + time.strftime("%Y-%m-%d")
    return key


def prebind_prefix_second_turn(chat):
    """Turn 2 hashes msgs[:3] while turn 1 bound msgs[:2]; carry the account over.

    Without this the second turn is always a new affinity key, so it lands on a
    cold account and re-pays the whole prefix. Only the first continuation is
    touched: later turns already agree with turn 2.
    """
    if app.POOL is None or not app.affinity_stable_key_enabled():
        return
    msgs = chat.get("messages") if isinstance(chat, dict) else None
    if not msgs or len(msgs) != 4:
        return
    old, new = app.affinity_prefix_key(msgs, 2), app.affinity_prefix_key(msgs, 3)
    if not old or not new or old == new:
        return
    try:
        uid = app.POOL.affinity.get(old)
    except Exception:
        uid = None
    if uid:
        try:
            app.POOL.affinity.bind(new, uid)
        except Exception:
            pass


def prompt_fingerprint(messages):
    """Privacy-safe fingerprint of the outgoing prompt.
    Cache hits need a byte-identical prefix, so these hashes answer "is my
    prefix stable / is my conversation continuous?" without storing any text.
    """
    try:
        msgs = messages or []
        hasher = hashlib.sha256(b"[")
        n = len(msgs)
        system_sha = ""
        prefix_sha = ""
        for idx, msg in enumerate(msgs):
            if n > 1 and idx == n - 1:
                prefix_h = hasher.copy()
                prefix_h.update(b"]")
                prefix_sha = prefix_h.hexdigest()[:12]
            item = json.dumps(msg, ensure_ascii=False, sort_keys=True).encode("utf-8")
            if idx == 0 and isinstance(msg, dict) and msg.get("role") == "system":
                system_sha = hashlib.sha256(item).hexdigest()[:12]
            if idx:
                hasher.update(b", ")
            hasher.update(item)
        hasher.update(b"]")
        out = {"msgs_sha": hasher.hexdigest()[:12], "n_msgs": n}
        if msgs:
            out["system_sha"] = system_sha
            out["prefix_sha"] = prefix_sha
        return out
    except Exception:
        return {}
