"""HTTP cache validators, compression and key concurrency. See wb_proxy for runtime composition."""

from collections import OrderedDict, deque
import gzip
import hashlib
import io
import os
import threading
import time
import urllib.error
import urllib.request
import wb_chat_scheduling
import wb_settings


def initialize(runtime):
    global app
    app = runtime
    app._DASHBOARD_GZIP_LOCK = threading.Lock()
    # 首页压缩体按身份表示的校验符缓存：文件 / 面板语言 / 默认出口不变时，
    # 那份 1.6MB 的 HTML 只在第一次被 gzip 客户端请求时压一次。
    app._DASHBOARD_GZIP_CACHE = OrderedDict()
    app._DASHBOARD_GZIP_MAX = 8
    app._JSON_GZIP_MIN_BYTES = 2048
    app._JSON_ETAG_BYTES_LOCK = threading.Lock()
    app._JSON_ETAG_BYTES_CACHE = OrderedDict()
    app._JSON_ETAG_BYTES_MAX = 32
    # ---------------------------------------------------------------------------
    # Per-key concurrency tracking (#359)
    # ---------------------------------------------------------------------------
    app._key_queue_count = 0
    app._key_active_concurrency = {}
    app._key_concurrency_lock = threading.Lock()
    # 补丁：per-key 并发排队用的信号量。上游只在超限时直接拒绝，客户端会瞬间拿到
    # 429；这里改成有界等待，和用户批准的行为对齐（WB_CHAT_SLOT_WAIT 秒后仍未
    # 拿到才拒绝）。字典按 key id 懒创建，信号量初值在首次拿到 limit 时绑定。
    app._key_semaphores = {}
    app._key_semaphore_lock = threading.Lock()
    # 面板上「不带参数」的 POST 按钮：按钮会带一个 `{}` body，而路由从不解析它。
    # 这些 body 必须在分发前排空 —— 否则那 2 个字节留在 socket 里，同一条 keep-alive
    # 连接上的下一个请求会以 "{}GET /usage?..." 进场 → 501，面板那一轮轮询白丢（日志里
    # 是 `code 501, message Unsupported method ('{}GET')`，紧跟在一条 200 的 POST
    # 之后一两秒）。集中一处是因为按路由各写一遍已经漏过两回：/console/toggle 与
    # /shutdown 修好之后，/updates/check、/updates/install、/quota-scan/run 又漏了。
    # 新增这类「不读 body」的面板路由，请加进这个元组，别在路由里另写一份。
    app.BODYLESS_PANEL_POSTS = ("/console/toggle", "/shutdown", "/updates/check",
                            "/updates/install", "/quota-scan/run",
                            "/settings/restriction/reset",
                            "/settings/rescue/reset",
                            "/settings/device-token/reload",
                            "/settings/device-token/feeder/detect",
                            "/settings/device-token/feeder/refresh")


# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------
def _accepts_gzip(header_value):
    """Accept-Encoding 里是否明确接受 gzip（q=0 视为拒绝）。

    只找 gzip 这一项：面板首页只需要决定「压不压」，不需要做内容协商的
    优先级排序；没写 gzip 或写了 q=0 就按不接受处理，退回原始字节。
    """
    for part in str(header_value or "").split(","):
        token, _, params = part.partition(";")
        if token.strip().lower() != "gzip":
            continue
        quality = 1.0
        for param in params.split(";"):
            name, _, value = param.partition("=")
            if name.strip().lower() == "q":
                try:
                    quality = float(value.strip())
                except ValueError:
                    quality = 0.0
        return quality > 0
    return False


def _dashboard_gzip_cached(etag):
    """Return pre-compressed dashboard bytes for `etag`, or None on miss."""
    if not etag:
        return None
    with app._DASHBOARD_GZIP_LOCK:
        cached = app._DASHBOARD_GZIP_CACHE.get(etag)
        if cached is not None and isinstance(app._DASHBOARD_GZIP_CACHE, OrderedDict):
            app._DASHBOARD_GZIP_CACHE.move_to_end(etag)
        return cached


def _dashboard_gzip(etag, body):
    """把首页压成 gzip 字节；压缩失败返回 None，调用方退回未压缩。"""
    with app._DASHBOARD_GZIP_LOCK:
        cached = app._DASHBOARD_GZIP_CACHE.get(etag)
        if cached is not None and isinstance(app._DASHBOARD_GZIP_CACHE, OrderedDict):
            app._DASHBOARD_GZIP_CACHE.move_to_end(etag)
    if cached is not None:
        return cached
    try:
        # 用 GzipFile 而不是 gzip.compress(..., mtime=0)：后者到 3.11 才接受
        # mtime，而本仓库要兼容 3.9。mtime=0 让同一份输入产出稳定字节。
        buffer = io.BytesIO()
        with gzip.GzipFile(fileobj=buffer, mode="wb", compresslevel=6,
                           mtime=0) as out:
            out.write(body)
        packed = buffer.getvalue()
    except Exception:
        return None
    max_entries = getattr(app, "_DASHBOARD_GZIP_MAX", 8)
    with app._DASHBOARD_GZIP_LOCK:
        app._DASHBOARD_GZIP_CACHE[etag] = packed
        if isinstance(app._DASHBOARD_GZIP_CACHE, OrderedDict):
            app._DASHBOARD_GZIP_CACHE.move_to_end(etag)
            while len(app._DASHBOARD_GZIP_CACHE) > max_entries:
                app._DASHBOARD_GZIP_CACHE.popitem(last=False)
        elif len(app._DASHBOARD_GZIP_CACHE) > max_entries:
            app._DASHBOARD_GZIP_CACHE.clear()
            app._DASHBOARD_GZIP_CACHE[etag] = packed
    return packed


def _gzip_bytes(raw):
    """Compress JSON bytes deterministically with gzip (Python 3.9+ compatible)."""
    try:
        buffer = io.BytesIO()
        with gzip.GzipFile(fileobj=buffer, mode="wb", compresslevel=5,
                           mtime=0) as out:
            out.write(raw)
        return buffer.getvalue()
    except Exception:
        return None


def _if_none_match_hit(header_value, etag):
    """If-None-Match 头是否命中给定的 ETag。

    RFC 7232 §3.2：字段值是一个逗号分隔的 entity-tag 列表，且 If-None-Match
    用弱比较——W/ 前缀忽略，所以 W/"x" 与 "x" 等同；"*" 匹配任何已存在的表示。
    """
    for token in header_value.split(","):
        token = token.strip()
        if token == "*":
            return True
        if token.startswith("W/"):
            token = token[2:].strip()
        if token and token == etag:
            return True
    return False


def _cache_etag(kind, key, built_at):
    """给带 TTL 缓存的只读接口派生一个强校验符（ETag）。

    由 (接口名, 缓存键, 缓存条目的构建时刻) 三者派生，**不是**对响应字节做哈希：

      - 构建时刻在两次重建之间是恒定的，所以"数字没变"的轮询回 304；缓存一重建
        它必然变化，客户端立刻拿到新数据。哈希响应字节恰好相反——payload 里有
        time.time() 派生的字段（/usage 的 started/since、/usage/timeseries 的
        桶边界与 until），同一份缓存被序列化两次都不逐字节相同，tag 会永远不命中，
        每次轮询照样重传 10~100KB，还白搭一次全量序列化 + 哈希的 CPU。
      - (键, 时刻) 都是现成的，一次 sha1 只哈希几十字节的键文本；哈希整个响应体
        则要先把 JSON 序列化出来，在 5 秒一轮的热路径上反而更贵。

    键文本进摘要而不是直接拼进 tag：缓存键里含调用方给的 realm，它可能带引号 /
    反斜杠（`?realm=a"b` 一路原样进键），拼出来会发出一个畸形的 ETag 头；摘要
    则永远是合法的 etagc 字符。摘要只取 16 个十六进制位：它只需要在"同一实例的
    少量缓存条目"之间区分，不是安全边界。
    """
    stamp = "%x" % int(built_at * 1_000_000)
    digest = hashlib.sha1(("%s\x1f%s" % (kind, key)).encode("utf-8")).hexdigest()[:16]
    return '"%s-%s"' % (stamp, digest)


def _anthropic_messages_enabled():
    if wb_settings.enable_anthropic_messages(app.ACCOUNTS_DIR):
        return True
    return os.environ.get("WB_ENABLE_ANTHROPIC_MESSAGES", "").strip().lower() in (
        "1", "true", "yes", "on")


def _wait_inference_slot(sem, cancelled=None):
    if sem is app._chat_slots:
        wb_chat_scheduling.update_auto(app)
    if cancelled is None:
        return sem.acquire(timeout=app.CHAT_SLOT_WAIT_SECONDS)
    end = time.monotonic() + app.CHAT_SLOT_WAIT_SECONDS
    while not cancelled.is_set():
        left = max(0, end - time.monotonic())
        if sem.acquire(timeout=min(0.1, left)):
            return True
        if not left:
            break
    return False


def _acquire_key_slot(key_entry, cancelled=None):
    """Try to acquire a concurrency slot for key_entry. Returns (ok, current, limit).

    补丁：并发占满时不再立即返回 False（客户端会瞬间吃到 429），改用有界信号量
    排队，最多等 CHAT_SLOT_WAIT_SECONDS 秒。limit 变化时按新值重建信号量。
    """
    if not isinstance(key_entry, dict):
        return True, 0, 0
    k_id = key_entry.get("id")
    if not k_id:
        return True, 0, 0
    limit = int(key_entry.get("concurrency_limit") or 0)
    if limit <= 0:
        return True, 0, 0
    with app._key_concurrency_lock:
        current = app._key_active_concurrency.get(k_id, 0)
    with app._key_semaphore_lock:
        entry = app._key_semaphores.get(k_id)
        if entry is None or entry[0] != limit:
            if entry is not None:
                # limit 被改小：按已占用的数量初始化，避免凭空多出配额
                sem = threading.BoundedSemaphore(max(1, limit))
                for _ in range(min(current, limit)):
                    try:
                        sem.acquire(blocking=False)
                    except Exception:
                        pass
            else:
                sem = threading.BoundedSemaphore(max(1, limit))
                for _ in range(current):
                    try:
                        sem.acquire(blocking=False)
                    except Exception:
                        pass
            entry = [limit, sem]
            app._key_semaphores[k_id] = entry
        sem = entry[1]
    if cancelled is not None and cancelled.is_set():
        acquired = False
    elif sem.acquire(blocking=False):
        acquired = True
    else:
        with app._key_concurrency_lock:
            app._key_queue_count += 1
        try:
            acquired = app._wait_inference_slot(sem, cancelled)
        finally:
            with app._key_concurrency_lock:
                app._key_queue_count -= 1
    with app._key_concurrency_lock:
        if acquired:
            app._key_active_concurrency[k_id] = app._key_active_concurrency.get(k_id, 0) + 1
            return True, app._key_active_concurrency[k_id], limit
        return False, app._key_active_concurrency.get(k_id, 0), limit


def _release_key_slot(key_entry):
    """Release a concurrency slot for key_entry.（补丁：同时归还信号量）"""
    if not isinstance(key_entry, dict):
        return
    k_id = key_entry.get("id")
    if not k_id:
        return
    limit = int(key_entry.get("concurrency_limit") or 0)
    if limit <= 0:
        return
    with app._key_concurrency_lock:
        current = app._key_active_concurrency.get(k_id, 0)
        if current > 1:
            app._key_active_concurrency[k_id] = current - 1
        else:
            app._key_active_concurrency.pop(k_id, None)
    with app._key_semaphore_lock:
        entry = app._key_semaphores.get(k_id)
        sem = entry[1] if entry else None
    if sem is not None:
        try:
            sem.release()
        except ValueError:
            # 释放次数超过初值（limit 被调小过），忽略即可，不能让异常打断请求收尾
            pass


class _NoSelfRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None
