"""Media account selection, budgets and task state. See wb_proxy for runtime composition."""

import json
import os
import threading
import time
import wb_accounts
import wb_ledger
import wb_media
import wb_media_client
import wb_media_tasks
import wb_pool_scope
import wb_pool_text
import wb_settings
import wb_time


def initialize(runtime):
    global app
    app = runtime
    # ---------------------------------------------------------------------------
    # 日志窗口
    #
    # 面板的眼睛按钮改为在新窗口打开运行日志页（?tab=logs）。服务端不再 spawn
    # 任何进程：容器 / Linux 上没有窗口可开，Windows 上也不需要第二个 python 进程
    # （#427）。启动脚本仍可单独拉起 console_tail.py，那是命令行通道，与本按钮无关。
    # ---------------------------------------------------------------------------
    app.UPSTREAM = "https://www.workbuddy.ai"
    app.CHAT_PATH = "/v2/chat/completions"
    #: 媒体路由（生图 / 改图 / 生视频）。与 chat 并列的一层，鉴权走同一个 API Key 门，
    #: 但**不占** chat 的并发槽：一次生图要十几秒、一条视频要几十秒到几分钟。
    app.MEDIA_POST_PATHS = (
        "/v1/images/generations", "/images/generations",
        "/v1/images/edits", "/images/edits",
        "/v1/videos", "/videos",
    )
    app.AUDIO_POST_PATHS = (
        "/v1/audio/speech", "/audio/speech",
        "/v1/audio/transcriptions", "/audio/transcriptions",
    )
    #: 去水印路由。本地像素运算，不碰上游、不扣积分，所以**不受媒体总闸管**——它
    #: 有自己的开关（settings.watermark.enabled），因为两者的风险完全不同：生图是
    #: 花钱，去水印只是多一个能读 URL 的入口。
    app.WATERMARK_POST_PATHS = ("/v1/images/strip-watermark",)
    #: 嵌入路由。与 chat 同一个 API Key 门，同样不占 chat 并发槽（它是一次性的
    #: 短请求，排队只会让批量任务互相堵）。
    app.EMBEDDINGS_POST_PATHS = ("/v1/embeddings", "/embeddings")
    #: MCP 端点。单一路径，方法全在 JSON-RPC 的 method 字段里。
    app.MCP_PATH = "/mcp"
    #: MCP 的 initialize 会把这整段塞给客户端，所以它要能独立看懂：讲清能用什么、
    #: 哪一步要花钱、产物多久失效。写得像给同事留的便条，而不是 API 文档摘要。
    app.MCP_INSTRUCTIONS = """\
本网关把 WorkBuddy 的生图 / 改图 / 生视频与只读额度预检能力包装成 MCP 工具，鉴权与 REST 相同
（Authorization: Bearer <网关 API Key>）。

用法要点：
1. 先用 list_generation_models 看当前区有哪些模型、各自约束与实测单价。
2. 长任务开跑前可调用只读预检工具：
   - get_credit_balance：读取本地缓存的账户积分余额汇总（balance=null 表示尚无有效快照，不代表 0）；
   - get_model_remaining：读取本地 24h 滚动模型剩余额度估算与可用/冷却账号分布（model 支持小写子串匹配）。
   两个预检工具均只读本地缓存、不发上游请求、不消耗积分。
3. generate_image / edit_image 是同步调用，一次约 5.7 积分/张，返回 COS 签名 URL
   （约 24 小时失效），要长期保留请及时下载；需要二进制就传 response_format=b64_json。
4. generate_video 默认立即返回任务号（202），再用 get_video_task 轮询；传 wait=true
   才阻塞到出片（可能几十秒到几分钟，一条 5 秒视频约 57~129 积分）。
5. 模型名使用该出口的上游真实 id；出口由 API Key 绑定或面板默认出口决定。
6. strip_watermark 是**本地后处理**，不消耗上游积分，但要求画面底部本来就有一条
   纯白留白（生图常见的水印区）。没有留白会回 422 并给出实测数字，这时先用
   edit_image 把画面下方约 1/3 涂成纯白，再来裁。

工具的业务失败以 isError: true 返回（HTTP 仍是 200），只有请求信封写坏才是
JSON-RPC 错误。"""
    #: 生视频任务的终态。出现在这里的 status 意味着「不会再有变化了」，wait=true 的
    #: 阻塞轮询见到就收工。用集合而不是 `== "succeeded"`：失败与取消同样要立刻返回，
    #: 否则调用方会一直等到超时才发现任务早就死了。
    app._MCP_TASK_FINAL_STATES = frozenset((
        "succeeded", "success", "done", "completed", "finished",
        "failed", "failure", "error", "canceled", "cancelled", "expired",
    ))
    #: 去水印允许回读的域名后缀。**只放上游产物域**：这个端点的入参可以是一个 URL，
    #: 如果不收口，它就变成了一个「让网关替我请求任意地址并把响应体编码回来」的
    #: SSRF 探针。产物域是唯一的正当来源，其它来源请调用方自己转 data URL。
    app.WATERMARK_HOST_SUFFIXES = (".myqcloud.com",)
    #: 下载待裁图片的超时。产物图最大几十 MB，60 秒是「慢但不至于无限等」的折中。
    app.WATERMARK_FETCH_TIMEOUT = 60.0
    #: 嵌入请求最多换几个账号。与 chat 的重试量级一致：嵌入便宜，但换号要重发整批
    #: 输入，3 次已经足够覆盖「这个号刚好被限流」这种偶发。
    app.EMBEDDINGS_ROTATE_MAX = 3
    #: 去水印的请求体上限。入参是整张图的 base64，`wb_watermark.MAX_BYTES` 是 32 MB
    #: 原始字节、编码后约 43 MB，再包一层 JSON 信封，48 MB 才够用。
    app.WATERMARK_MAX_PAYLOAD_BYTES = 48 * 1024 * 1024
    #: 媒体请求体上限。改图的输入图是 data URL：8 MB 原图编码后约 10.7 MB，再包一层
    #: JSON 就逼近通用上限（默认 16 MB，还可能被 max_payload_mb 调小），而那条上限是
    #: 给 chat 定的。媒体单独放宽，且**只放宽不收紧**：用户配得更大就随他。
    app.MEDIA_MAX_PAYLOAD_BYTES = 24 * 1024 * 1024
    #: 一次媒体调用最多换几个账号。与 chat 的重试量级一致；媒体贵，再多就是烧钱。
    app.MEDIA_ROTATE_MAX = 3
    #: 媒体并发槽。默认 4：生图单张十几秒，一条视频的**提交**只要几秒（轮询在后台 worker），
    #: 所以这里管的是「同时在跑的请求数」，不是「同时在排队的任务数」。
    app.MEDIA_SLOTS_DEFAULT = 4
    try:
        app.MEDIA_SLOTS = max(1, int(os.environ.get("WB_MEDIA_SLOTS", app.MEDIA_SLOTS_DEFAULT)))
    except ValueError:
        app.MEDIA_SLOTS = app.MEDIA_SLOTS_DEFAULT
    app._MEDIA_SLOTS_SEM = threading.BoundedSemaphore(app.MEDIA_SLOTS)
    app._MEDIA_INFLIGHT = 0
    app._MEDIA_INFLIGHT_LOCK = threading.Lock()
    app._MEDIA_RATE_LOCK = threading.Lock()
    #: (key_id, 分钟桶) → 本分钟内已发的生图次数。只在内存里：重启清零是可接受的，
    #: 它是一道防误循环的闸，不是账本（账本在 usage.jsonl）。
    app._MEDIA_RATE = {}
    #: `/v3/config` 的**原始** payload（含 media tags），按区缓存。与 _models_cache 分开：
    #: 后者已被投影成聊天目录，媒体条目在投影里丢了（selectCliModels 不认它们）。
    app._catalog_raw = {}
    #: 换号可能就过了的失败：都是「这个账号此刻不行」而不是「这个请求不对」。
    app.MEDIA_RETRYABLE = frozenset(("AUTH", "RATE_LIMIT", "NO_CREDIT", "UPSTREAM"))
    #: 可能已经扣过积分的失败，要进模型级冷却。
    #: REJECTED / INVALID_ARGS / NO_MEDIA_MODEL 不在其中——它们一分钱没花。
    app.MEDIA_BILLABLE = frozenset(("AUTH", "RATE_LIMIT", "NO_CREDIT", "UPSTREAM",
                                "EMPTY_RESULT", "TASK_FAILED"))
    #: (Key, 本地日期) → 当天已花的媒体积分。**只在内存里**：重启清零可接受，
    #: 与「每分钟次数」同一取舍——它是防失控的闸，账本在 usage.jsonl。
    app._MEDIA_KEY_SPEND = {}
    app._MEDIA_KEY_SPEND_LOCK = threading.Lock()
    # ---------------------------------------------------------------- 生视频的任务表与学区间
    #
    # 任务表是懒单例：模块导入时不建目录、不起线程——测试里 import wb_proxy 是常事，
    # 不该顺带在磁盘上留一个 media/ 目录。
    app._MEDIA_TASKS = None
    app._MEDIA_TASKS_LOCK = threading.Lock()
    #: 上游在拒绝文案里自报的时长区间，按 (区, 模型 id) 记。目录没给 videoGeneration 的
    #: 账号本地无从校验，只能让上游先拒一次；学到之后第二次同样的越界值就能在本地拦下
    #: （零请求、零冷却）。键带上区域名，因为模型 id 不跨区。
    app._MEDIA_LEARNED_SECONDS = {}
    app._MEDIA_LEARNED_LOCK = threading.Lock()
    #: 单价账本：`(模型, 分辨率) → 积分/秒`，来源是上游 `usage.credit` ÷ 秒数。
    #: 该数值与账号余额**核对得上**：实测一条 4 秒视频记账 57.14，服务账号
    #: `credits.remain` 随后正好减少 57.14（入账有约 2 分钟延迟，早查会看成没扣）。
    #: 核对工具见 scripts/reconcile_credits.py。
    #:
    #: 上游目录**没有价格字段**，价格只在结算时以 `credit` 返回，所以真实单价只能从
    #: "实扣 ÷ 秒数"反推。为什么要单独记：原来的估算用一个一刀切的 26 积分/秒，
    #: 对 minimax（实测 14.29/秒）高估 82%——余额紧时会把本来跑得起的调用挡掉；
    #: 对高分辨率档位又可能低估，而低估的后果是账号被一次调用打穿。
    app._MEDIA_PRICES = {}
    app._MEDIA_PRICES_LOCK = threading.Lock()
    app._MEDIA_PRICES_PATH = None
    #: 生图实测单价（积分/张），键 = 模型 id。与视频分开记：一个是按秒、一个是按张，
    #: 混在一张表里迟早会把单位搞错。
    app._MEDIA_IMAGE_PRICES = {}
    app._MEDIA_IMAGE_PRICES_PATH = None
    #: 账本第三段（档位）允许的取值：普通 / 带参考素材 / 静音 / 静音+参考素材。
    app._PRICE_TIERS = ("", "ref", "mute", "refmute")
    app.MODELS_PATH = "/v2/enterprises/personal/models"


class MediaRateLimited(Exception):
    """429 的鸭子类型载体：`_rate_limited()` 只读 wait / message / detail。"""

    def __init__(self, wait):
        Exception.__init__(self, "media rate limit")
        self.wait = int(wait or 60)
        self.message = ("媒体请求太频繁：每 Key 每分钟的生图上限已用尽，请 %d 秒后再试"
                        % self.wait)
        self.detail = ""


def _as_text(value):
    """非空字符串才算数（`None` / 空串 / 非字符串一律视为"没给"）。"""
    return value if isinstance(value, str) and value.strip() != "" else ""


def _mcp_error_text(status, body):
    """把网关的错误信封压成一句给模型看的话。

    模型读不了 HTTP 状态码，它读的是工具返回的文本。所以这里把 `{"error":
    {"message": ...}}` 拆出来，前面挂上状态码，剩下的字段（code / retry_after）
    用紧凑 JSON 补在后面——足够让它判断「是该改参数还是该等一会儿」。
    """
    detail = ""
    message = ""
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            message = app._as_text(error.get("message"))
            extra = {key: error[key] for key in ("code", "retry_after", "reset_at")
                     if error.get(key) not in (None, "")}
            if extra:
                detail = json.dumps(extra, ensure_ascii=False)
        elif isinstance(error, str):
            message = error.strip()
    if not message:
        message = json.dumps(body, ensure_ascii=False)[:400] if body is not None else ""
    parts = ["HTTP %d" % status]
    if message:
        parts.append(message)
    if detail:
        parts.append(detail)
    return "：".join(parts)


def _mcp_task_id(body):
    """从任务回执里挖出任务 id。

    上游历史上换过字段名（task_id / id / video_id），宽容一点比让调用方猜好：
    这里只认这三个，且必须是**非空字符串**——返回整数 id 的旧接口并不存在，
    而把 `True` 当成 id 只会在轮询时变成一个永远查不到的任务。
    """
    if not isinstance(body, dict):
        return ""
    for key in ("task_id", "id", "video_id"):
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    task = body.get("task")
    if isinstance(task, dict):
        for key in ("task_id", "id"):
            value = task.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def acquire_media_slot():
    """拿一个媒体并发槽；满员返回 False（调用方回 503 + Retry-After）。"""
    if not app._MEDIA_SLOTS_SEM.acquire(blocking=False):
        return False
    with app._MEDIA_INFLIGHT_LOCK:
        app._MEDIA_INFLIGHT += 1
    return True


def release_media_slot():
    with app._MEDIA_INFLIGHT_LOCK:
        if app._MEDIA_INFLIGHT > 0:
            app._MEDIA_INFLIGHT -= 1
    try:
        app._MEDIA_SLOTS_SEM.release()
    except ValueError:
        pass


def media_inflight():
    with app._MEDIA_INFLIGHT_LOCK:
        return app._MEDIA_INFLIGHT


def media_rate_allow(key_id, per_minute, now=None):
    """每 Key 每分钟的生图次数闸。返回 (是否放行, 建议等待秒数)。

    这是一道「防客户端死循环把额度烧光」的闸，不是账本——账本在 usage.jsonl。
    所以它只在内存里、重启清零是可接受的；也因此它不允许被环境变量调大。
    """
    if per_minute is None or per_minute <= 0:
        return True, 0
    now = time.time() if now is None else now
    bucket = int(now // 60)
    with app._MEDIA_RATE_LOCK:
        # 顺手清掉上一分钟的桶：进程长跑时这张表不会越滚越大。
        for existing in list(app._MEDIA_RATE):
            if existing[1] != bucket:
                del app._MEDIA_RATE[existing]
        slot = (key_id or "", bucket)
        used = app._MEDIA_RATE.get(slot, 0)
        if used >= per_minute:
            return False, max(1, int(60 - (now % 60)))
        app._MEDIA_RATE[slot] = used + 1
    return True, 0


def _media_day_key(key_id):
    return (key_id or "", wb_time.day_key(time.time()))


def media_key_spend(key_id):
    with app._MEDIA_KEY_SPEND_LOCK:
        return app._MEDIA_KEY_SPEND.get(app._media_day_key(key_id), 0.0)


def media_key_spend_add(key_id, credit):
    """记一笔媒体花费（实际扣费，不是预估）。"""
    try:
        amount = float(credit or 0)
    except (TypeError, ValueError):
        return
    if amount <= 0:
        return
    with app._MEDIA_KEY_SPEND_LOCK:
        slot = app._media_day_key(key_id)
        app._MEDIA_KEY_SPEND[slot] = app._MEDIA_KEY_SPEND.get(slot, 0.0) + amount
        today = slot[1]
        for existing in list(app._MEDIA_KEY_SPEND):
            if existing[1] != today:
                del app._MEDIA_KEY_SPEND[existing]


def media_key_spend_allow(key_id, cost, limit):
    """当天这个 Key 还能不能花 `cost` 积分。`limit <= 0` 表示不限。

    这是第二道闸门：**Key 级**防「一个客户端把整个池子烧光」，账号级的
    `daily_credit_limit` 防「某个账号被烧穿」。两层都过才派发。
    预检用**预估上界**（图片 6、视频 26/秒），累计用**实际扣费**——保守方向反了就
    起不到护栏作用。
    """
    if not limit or limit <= 0:
        return True, ""
    spent = app.media_key_spend(key_id)
    projected = spent + max(0.0, float(cost or 0))
    if projected > float(limit):
        return False, ("本 Key 今日媒体花费已达 %.2f / %g 积分上限（本次预估 %g）"
                       % (spent, limit, cost))
    return True, ""


def media_reserve(account, model=None):
    """这次调用要替账号留住、不能动用的积分。

    与 `Account.reserve_blocked()` 同一口径：保留积分为 0 时不管，免费模型不受影响
    （#95 的验收 5：免费模型、打卡任务照旧）。
    """
    is_free = getattr(account, "model_is_free", None)
    if model and callable(is_free) and is_free(model):
        return 0
    try:
        return int(getattr(account, "reserve_credits", 0) or 0)
    except (TypeError, ValueError):
        return 0


def media_budget_ok(account, cost, model=None):
    """派发前的三道预算预检，返回 (是否够, 不够的原因)。

    `ready()` 只回答「这个账号此刻能不能用」，不回答「付不付得起这一次」：
    一条 5 秒 kling 视频约 128 积分，在 300 积分余额的账号上是 43%；而
    `credit_limit_blocked()` 只在 `used >= limit` 时才为真，**不预判本次成本**。
    所以三道都要看：

      1. 缓存余额 `credits["remain"]` —— 余额未知时不拦（与 reserve_blocked 同一口径，
         否则新装的账号会永远派不出去）
      2. 保留线 `reserve_credits` —— `reserve_blocked()` 只比「当前余额」，
         余额 150、保留 100 的账号接一条 128 分的视频照样放行，一次就打到 22。
         这里按「本次预估上界」比：`remain - cost >= reserve` 才派（#95）
      3. 日限额余量 `daily_credit_limit - daily_credits_today` —— 不预检的话，
         媒体单次超额会把账号当日额度顶穿，然后 chat 也被 credit_limit_blocked 摘掉
    """
    credits = getattr(account, "credits", None)
    if isinstance(credits, dict):
        try:
            remain = float(credits.get("remain"))
        except (TypeError, ValueError):
            remain = None
        if remain is not None:
            reserve = app.media_reserve(account, model)
            if remain - cost < reserve:
                if reserve and remain >= cost:
                    return False, ("缓存余额 %g - 本次预估 %g 会低于保留线 %g"
                                   % (remain, cost, reserve))
                return False, "缓存余额 %g 积分 < 本次预估 %g" % (remain, cost)
    try:
        limit = int(getattr(account, "daily_credit_limit", 0) or 0)
    except (TypeError, ValueError):
        limit = 0
    if limit > 0:
        used = getattr(account, "daily_credits_today", None)
        try:
            used = float(used)
        except (TypeError, ValueError):
            used = None
        if used is not None:
            headroom = limit - used
            if headroom < cost:
                return False, ("今日额度剩 %g 积分 < 本次预估 %g"
                               % (max(0.0, headroom), cost))
    return True, ""


def learn_video_seconds(realm, model_id, text):
    """从上游的拒绝文案里学「这个模型支持几秒」，返回 (min, max) 或 None。

    读不出区间就什么都不记——**绝不猜**。实测文案形如
    `unsupported video duration: 1 seconds, supported range: 4-15 seconds`。
    """
    span = wb_media.parse_supported_seconds_range(text or "")
    if span is None:
        return None
    with app._MEDIA_LEARNED_LOCK:
        app._MEDIA_LEARNED_SECONDS[(realm, model_id)] = span
    return span


def learned_video_seconds(realm, model_id):
    with app._MEDIA_LEARNED_LOCK:
        return app._MEDIA_LEARNED_SECONDS.get((realm, model_id))


def media_prices_path():
    """账本落盘位置（与任务表同目录，重启后仍然有效）。"""
    return os.path.join(wb_media_tasks.default_out_dir(), "video-prices.json")


def media_image_prices_path():
    return os.path.join(wb_media_tasks.default_out_dir(), "image-prices.json")


def _ensure_prices_dir(path):
    """落盘前先建目录。

    为什么要有这一步：媒体目录是**第一次跑媒体时才创建**的，账本却可能比它先写
    ——实测第一次生图时 `media/` 还不存在，`open()` 抛 FileNotFoundError 被
    `except Exception: pass` 吞掉，内存里明明学到了 0.03，重启就退回 6.0 的估算值，
    而且没有任何日志痕迹。宁可多一次 makedirs。
    """
    if not path:
        return
    folder = os.path.dirname(path)
    if folder and not os.path.isdir(folder):
        os.makedirs(folder, exist_ok=True)


def learn_image_price(model, credit):
    """记下一次生图的实扣（积分/张）。没有 credit 就不记，绝不猜。"""
    model = (model or "").strip()
    if not model:
        return None
    try:
        credit = float(credit)
    except (TypeError, ValueError):
        return None
    if credit <= 0:
        return None
    price = round(credit, 4)
    with app._MEDIA_PRICES_LOCK:
        app._MEDIA_IMAGE_PRICES[model] = price
        try:
            app._ensure_prices_dir(app._MEDIA_IMAGE_PRICES_PATH)
            with wb_ledger.data_file(app._MEDIA_IMAGE_PRICES_PATH, "w", encoding="utf-8") as handle:
                json.dump(app._MEDIA_IMAGE_PRICES, handle, ensure_ascii=False,
                          indent=2, sort_keys=True)
        except Exception:                                # noqa: BLE001
            pass
    return price


def media_image_price(model):
    """实测单张价格；没有观测值返回 None。"""
    with app._MEDIA_PRICES_LOCK:
        return app._MEDIA_IMAGE_PRICES.get((model or "").strip())


def media_image_cost_hint(model):
    """生图派发前的估计：有实测价按实测，否则用 6.0（保守上界）。"""
    price = app.media_image_price(model)
    return price if price else wb_media.COST_IMAGE_ESTIMATE


def load_media_prices():
    """读回账本；文件不存在或坏了都当空账本，不影响派发。"""
    path = app.media_prices_path()
    app._MEDIA_PRICES_PATH = path
    app._MEDIA_IMAGE_PRICES_PATH = app.media_image_prices_path()
    try:
        with wb_ledger.data_file(app._MEDIA_IMAGE_PRICES_PATH, encoding="utf-8") as handle:
            image_payload = json.load(handle)
        if isinstance(image_payload, dict):
            with app._MEDIA_PRICES_LOCK:
                for model, value in image_payload.items():
                    try:
                        app._MEDIA_IMAGE_PRICES[model] = float(value)
                    except (TypeError, ValueError):
                        continue
    except Exception:                                    # noqa: BLE001
        pass
    try:
        with wb_ledger.data_file(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except Exception:                                    # noqa: BLE001
        return
    if not isinstance(payload, dict):
        return
    with app._MEDIA_PRICES_LOCK:
        for key, value in payload.items():
            parts = (key or "").split("|")
            model = parts[0]
            resolution = parts[1] if len(parts) > 1 else ""
            tier = parts[2] if len(parts) > 2 else ""
            if tier not in app._PRICE_TIERS:
                continue
            try:
                price = float(value)
            except (TypeError, ValueError):
                continue
            if model and price > 0:
                app._MEDIA_PRICES[(model, resolution, tier)] = price


def _save_media_prices_locked():
    path = app._MEDIA_PRICES_PATH
    if not path:
        return
    payload = {("%s|%s|%s" % (model, resolution, tier)).rstrip("|"): price
               for (model, resolution, tier), price in app._MEDIA_PRICES.items()}
    try:
        app._ensure_prices_dir(path)
        with wb_ledger.data_file(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
    except Exception:                                    # noqa: BLE001
        pass                                             # 落盘失败不影响派发


def learn_media_price(model, resolution, credit, seconds, with_reference=False,
                      audio=True):
    """用一次已完成任务的实扣反推单价。

    三个输入缺一不可：`credit` 为空说明上游没给结算值（failed / lost），
    `seconds` 缺失就无法换算成单价。**绝不按猜测补一个数**——错的价格比没有价格
    更坏，它会悄悄改变"付得起吗"的判断。

    `with_reference` 单独一档：**带参考素材的任务按 2 倍计价**（2026-11-02 实测：
    3 张参考图 + 1 段参考视频、5 秒 768P 实扣 142.86 = 28.572/秒，正好是普通
    768P 14.2857/秒 的 2.00 倍）。两档共用同一个键会互相覆盖——那次实测就把
    768P 的普通单价写成了 28.572，之后所有普通任务报价都会翻倍。

    `audio` 同样单独一档：**关掉声音是另一个价**（2026-11-04 实测 kling-video-v3
    720P 3 秒：有声 32.37 = 10.79/秒，静音 21.58 = 7.1933/秒，正好 2/3）。同样的
    覆盖事故已经发生过一次：一条静音任务把 720P 的普通价改成了 7.1933，之后所有
    默认（有声）任务都被低估 33%。
    """
    model = (model or "").strip()
    if not model:
        return None
    try:
        credit = float(credit)
        span = float(seconds)
    except (TypeError, ValueError):
        return None
    if credit <= 0 or span <= 0:
        return None
    price = round(credit / span, 4)
    with app._MEDIA_PRICES_LOCK:
        app._MEDIA_PRICES[app._price_key(model, resolution, with_reference, audio)] = price
        app._save_media_prices_locked()
    return price


def _price_key(model, resolution, with_reference=False, audio=True):
    """账本键：(模型, 分辨率, 档位)。

    档位把「带参考素材」（实测 2 倍）与「静音」（实测 2/3）都编进键里——它们都是
    真实存在的价差，共用一个键就等于让后一次实测悄悄改掉前一次的报价。
    """
    tier = ""
    if with_reference:
        tier += "ref"
    if not audio:
        tier += "mute"
    return ((model or "").strip(), (resolution or "").strip(), tier)


def media_price_per_second(model, resolution=None, exact_only=False,
                          with_reference=False, audio=True):
    """实测单价（上游 credit ÷ 秒数）；没有观测值返回 None。

    精确匹配 `(模型, 分辨率, 档位)` 优先；只有别的分辨率的观测值时取该模型**同一档**
    的**最大值**——估算宁可往高报：高估只是可能少派一次，低估会把账号打穿。

    `exact_only=True` 关掉那个"取最大值"的兜底：**报价**必须诚实，把 4K 的价
    填给没观测过的 1080P 就是错报（实测 minimax 2K 比 768P 贵 60%，两者价差
    不是噪声）。所以对外报价走严格模式，内部预算判断才用宽松模式。
    """
    model = (model or "").strip()
    if not model:
        return None
    tier = app._price_key(model, resolution, with_reference, audio)[2]
    with app._MEDIA_PRICES_LOCK:
        exact = app._MEDIA_PRICES.get((model, (resolution or "").strip(), tier))
        if exact:
            return exact
        if exact_only:
            return None
        # 兜底只在**同一档**里取最大值：拿"带参考素材"的 2 倍价去估普通任务，
        # 会把预算算成两倍，害得本来付得起的单子被拦下；拿静音的 2/3 价去估
        # 有声任务则会低估，反向打穿账号。
        same_model = [price for (name, _res, name_tier), price in app._MEDIA_PRICES.items()
                      if name == model and name_tier == tier]
    return max(same_model) if same_model else None


def backfill_media_prices():
    """从任务历史里回填单价账本（**只用有过实扣的已完成任务**）。

    为什么要回填：账本是我在功能上线后才加的，之前跑过的任务已经在 `tasks.json`
    里留下了"实扣 + 秒数 + 分辨率"，这些是真实结算数据，比任何估算都可信。
    不做这一步，网关会一直用 26/秒的上界，直到下一次真跑视频。
    """
    try:
        with wb_ledger.data_file(os.path.join(wb_media_tasks.default_out_dir(), "tasks.json"),
                  encoding="utf-8") as handle:
            payload = json.load(handle)
    except Exception:                                    # noqa: BLE001
        return 0
    tasks = payload.get("tasks") if isinstance(payload, dict) else None
    if not isinstance(tasks, list):
        return 0
    learned = 0
    for task in tasks:
        if not isinstance(task, dict) or task.get("status") != "completed":
            continue
        # 老任务没有 `has_reference_materials` 这个字段，**无从判断是哪一档**。
        # 当成普通档学就会把"带参考素材"的 2 倍价写进普通档——实测发生过一次：
        # 一条 5 秒 768P 的带素材任务（142.86）把 768P 的普通单价从 14.2857
        # 改成了 28.572，之后每次重启回填都会再写坏一遍。宁可少学一条。
        if "has_reference_materials" not in task:
            continue
        # `enable_audio` 老任务里也没有；缺省按有声（上游默认开声），不要反过来
        # 把静音价当成普通价回填。
        if app.learn_media_price(task.get("model"), task.get("resolution"),
                             task.get("credit"), task.get("seconds"),
                             with_reference=bool(task.get("has_reference_materials")),
                             audio=task.get("enable_audio", True) is not False) is not None:
            learned += 1
    # 生图没有任务表（同步调用），实扣只落在 usage.jsonl 里，也从那儿回填。
    try:
        with app._open_usage_or_file(mode="r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue                     # 半行/坏行跳过，不因此中断回填
                if row.get("kind") == "image" and row.get("credit"):
                    if app.learn_image_price(row.get("model"), row.get("credit")) is not None:
                        learned += 1
    except Exception:                                    # noqa: BLE001
        pass
    if learned:
        app.log("media: 从历史记录回填 %d 条实测单价" % learned, tag="media")
    return learned


def media_cost_hint(model, seconds, resolution=None, with_reference=False,
                    audio=True):
    """派发前的积分估计：有实测价按实测算，没有才退回 26/秒的上界。

    `with_reference` 要如实传：带参考素材是另一档价（实测 2 倍），拿普通档估它
    会低估一半，等于把"付不起"的单子放过去。`audio` 同理（实测静音只要 2/3）。
    """
    return wb_media.estimate_cost(
        "video", seconds,
        price_per_second=app.media_price_per_second(model, resolution,
                                                with_reference=with_reference,
                                                audio=audio))


def guarded_media_pick(guard, pick, excluded, model, body, cost_hint):
    """Recheck the actual request at dispatch, including queued submissions."""
    while True:
        account = pick(excluded)
        if account is None or guard.admit(account, model, body, cost_hint=cost_hint or 0):
            return account
        if account.uid in excluded or app.pinned_account() is not None:
            break
        excluded.add(account.uid)
    raise wb_media.MediaError("NO_CREDIT", "credit_guard: no eligible media account")


def media_task_finished(task):
    """任务到终态时补一笔 usage。

    生图的 credit 在响应里就有，视频的只在轮询完成时才给——所以视频的记账挂在任务表
    的完成回调上，而不是提交流程里（提交时还不知道花了多少）。

    `failed` / `lost` 也可能已经扣过费，但上游没给数值。这里**不编一个 0** 进去：
    那会让账面上看起来这些任务是免费的。
    """
    credit = (task or {}).get("credit")
    if credit is None:
        return
    app.media_key_spend_add(task.get("key"), credit)
    # 用实扣反推单价，下次估算就不必再用一刀切的 26/秒。
    muted = task.get("enable_audio") is False
    learned = app.learn_media_price(task.get("model"), task.get("resolution"),
                                credit, task.get("seconds"),
                                with_reference=bool(task.get("has_reference_materials")),
                                audio=not muted)
    if learned is not None:
        app.log("media: 学到 %s（%s%s%s）单价 %.4f 积分/秒（实扣 %.2f ÷ %s 秒）"
            % (task.get("model"), task.get("resolution") or "默认",
               "·带参考素材" if task.get("has_reference_materials") else "",
               "·静音" if muted else "", learned,
               float(credit), task.get("seconds")), tag="media")
    app.record_usage(task.get("model") or "video", {"credit": credit}, stream=False,
                 account=task.get("account"), outcome="completed",
                 key=task.get("key"), realm=task.get("realm"), kind="video",
                 # 参数必须落到账上：否则同一行只有 credit，事后无法解释
                 # "为什么这次 57.14、那次 128.57"（模型/秒数/分辨率都丢了）。
                 media={"seconds": task.get("seconds"),
                        "resolution": task.get("resolution"),
                        "aspect_ratio": task.get("aspect_ratio"),
                        "enable_audio": task.get("enable_audio"),
                        "image_to_video": task.get("image_to_video")})


def media_account_by_uid(uid):
    """任务表轮询时按 uid 找账号。

    这个函数必须定义在 wb_proxy 里、并被**注入**给任务表：任务表不能自己
    `import wb_proxy`——wb_proxy 以脚本方式运行时模块名是 `__main__`，
    `import wb_proxy` 会把模块代码再跑一遍，拿到一个 `POOL is None` 的影子模块。
    后果是提交成功却立刻 "账号已不可用"。这里读的是本模块自己的 POOL 全局量。
    """
    _, pool = app._ensure_pools()
    if pool is None:
        return None
    try:
        # Task recovery may only resume on a media-pool account. Moving the
        # account back to text makes the task fail clearly instead of silently
        # using a text credential for image/video work.
        return pool.get(uid)
    except Exception:
        return None


#: 参考视频/音频里允许自动上传的素材上限（与图片同一档）
def resolve_reference_uploads(body, realm, model_id, account=None, allowed=None,
                              require_media_scope=False):
    """把 `body` 里参考视频/音频的 data URL 换成**上游抓得到**的 download_url。

    为什么必须换：上游对 `video_url` 是**真去下载的**。data URL 与本地路径都抓不到，
    实测报 `2013: content[4].video_url: media url unreachable`。官方客户端的做法是
    「预签名 → PUT 到 COS → 把 download_url 填进 video_url」，这里照抄。

    上传不花积分（只有提交任务才花），所以用一个临时挑出来的账号做也没关系。
    签名 24 小时有效，因此队列里排队过夜的任务可能需要重传——上游那条路本来也躲不开。
    """
    kinds = (("reference_videos", "video_url", "参考视频"),
             ("reference_audios", "audio_url", "参考音频"))
    pending = [(kind, inner, label) for kind, inner, label in kinds
               if any(wb_media.is_data_url((entry or {}).get(inner) or "")
                      for entry in (body.get(kind) or ()))]
    if not pending:
        return body
    if account is None:
        account = app._pick_media_account_for(
            realm, model_id, 0, set(), allowed=allowed,
            require_media_scope=require_media_scope)
    for kind, inner, label in pending:
        resolved = []
        for entry in body.get(kind) or ():
            url = (entry or {}).get(inner) or ""
            if not wb_media.is_data_url(url):
                resolved.append(entry)
                continue
            data, filename = wb_media.split_data_url(url)
            if len(data) > wb_media.MAX_INPUT_IMAGE_BYTES:
                raise wb_media.MediaError(
                    "INVALID_ARGS",
                    "%s %d 字节，超过 %d 字节上限（先压缩再传）"
                    % (label, len(data), wb_media.MAX_INPUT_IMAGE_BYTES))
            download_url = wb_media_client.upload_reference_file(account, data, filename)
            app.log("media: %s 已上传到上游 (%d 字节)" % (label, len(data)), tag="media")
            resolved.append({inner: download_url})
        body[kind] = resolved
    return body


def _pick_media_account_for(realm, model_id, cost_hint, excluded, allowed=None,
                            require_media_scope=False):
    """选账号的**模块级**实现（后台提交线程也能用）。

    `Handler._pick_media_account` 只是薄薄一层：它把 self 上的 Key 白名单/钉账号
    变成参数再调这里。后台线程没有 self，直接调这个。
    """
    app.apply_daily_guards()
    app.apply_reserve_credits()
    hold = app.restriction_hold_remaining(realm)
    if hold > 0:
        raise wb_media.MediaError(
            "RATE_LIMIT",
            "上游账号级限制生效中（整池暂停），%d 秒后再试" % (int(hold) + 1))
    pinned = app.pinned_account()
    if pinned is not None:
        _, medias = app._ensure_pools()
        if medias is not None:
            try:
                medias.require(pinned, require_media_scope=require_media_scope)
            except wb_pool_scope.ScopeViolation as exc:
                raise wb_media.MediaError("AUTH", str(exc))
            except wb_pool_text.PoolBoundaryBlocked as exc:
                raise wb_media.MediaError("NO_ROUTE", str(exc))
        if allowed is not None and pinned.uid not in allowed:
            raise wb_media.MediaError(
                "AUTH", "钉住的账号不在本 Key 的绑定范围内")
        if pinned.realm != realm:
            raise wb_media.MediaError(
                "INVALID_ARGS", "钉住的账号属于 %s 出口，媒体只走 %s" % (pinned.realm, realm))
        if not pinned.ready(model=model_id):
            raise wb_media.MediaError(
                "UPSTREAM", "钉住的账号此刻不可用：%s" % pinned.unavailable_reason(model=model_id))
        ok, reason = app.media_budget_ok(pinned, cost_hint, model=model_id)
        if not ok:
            raise wb_media.MediaError("NO_CREDIT", "钉住的账号付不起这次调用：%s" % reason)
        return pinned
    _, medias = app._ensure_pools()
    account = (medias.pick(realm=realm, exclude=excluded or set(),
                           model=model_id, allowed=allowed,
                           require_media_scope=require_media_scope)
               if medias is not None else None)
    if account is None:
        return None
    ok, reason = app.media_budget_ok(account, cost_hint, model=model_id)
    if not ok:
        raise wb_media.MediaError("NO_CREDIT", "%s 付不起这次调用：%s" % (account.uid[:8], reason))
    return account


def _media_realm_for_key(handler=None, requested=None):
    """Choose the media exit without a persisted media-realm setting.

    Priority:
      1. the API key's bound realm,
      2. an explicitly requested realm (only for the catalogue endpoint),
      3. the only realm that currently has usable media accounts,
      4. the panel's active realm when it has media accounts, otherwise any
         realm with media accounts, and finally the active realm for a fresh
         install.
    """
    # /health is also served without an API key and is exercised by lightweight
    # request doubles that only implement the health-facing surface. Treat a
    # missing key context as an unbound request instead of assuming every
    # handler carries the full authentication helpers.
    allowed = None
    bound = ""
    if handler is not None:
        allowed_getter = getattr(handler, "_key_allowed_accounts", None)
        realm_getter = getattr(handler, "_key_realm", None)
        if callable(allowed_getter):
            allowed = allowed_getter()
        if callable(realm_getter):
            bound = realm_getter() or ""
    if bound:
        return bound
    if requested:
        # Let the caller's validation turn an unknown explicit realm into 400.
        return requested

    _, medias = app._ensure_pools()
    media_only = bool(
        handler is not None
        and callable(getattr(handler, "_key_pool_scope", None))
        and handler._key_pool_scope() == "media"
    )
    realms = [realm for realm in wb_settings.MEDIA_REALMS
              if medias is not None
              and medias.count_ready(realm=realm, allowed=allowed, refresh=False,
                                     require_media_scope=media_only) > 0]
    if len(realms) == 1:
        return realms[0]
    if app.CURRENT_REALM in realms:
        return app.CURRENT_REALM
    if realms:
        return realms[0]
    # 没有可用账号时，仍要能从留档目录提供模型清单。否则一次冷启动会
    # 把“暂时没有账号”误报成“媒体路由不存在”，客户端会以为功能未开启。
    catalog_realms = [realm for realm in wb_settings.MEDIA_REALMS
                      if app.read_catalog_dump(realm) is not None]
    if app.CURRENT_REALM in catalog_realms:
        return app.CURRENT_REALM
    if catalog_realms:
        return catalog_realms[0]
    return app.CURRENT_REALM if app.CURRENT_REALM in wb_settings.MEDIA_REALMS else "cn"


def media_tasks():
    """生视频任务表的懒单例。

    并发数在这里定：`media.video_concurrency`（默认 3）。轮询线程数跟着它走——一条
    任务的轮询可能阻塞几十秒，单线程会把其它条一起拖住，看起来像"并发没生效"。
    """
    if app._MEDIA_TASKS is None:
        with app._MEDIA_TASKS_LOCK:
            if app._MEDIA_TASKS is None:
                concurrency = 3
                try:
                    config = wb_settings.media_config(app.ACCOUNTS_DIR)
                    concurrency = int(config.get("video_concurrency") or 3)
                except Exception:
                    pass
                concurrency = max(1, concurrency)
                app._MEDIA_TASKS = wb_media_tasks.MediaTaskStore(
                    out_dir=wb_media_tasks.default_out_dir(),
                    workers=concurrency,
                    concurrency=concurrency,
                    on_finish=app.media_task_finished,
                    resolve_account=app.media_account_by_uid,
                    logger=lambda message: app.log(message, tag="media"),
                )
                # 排队中的任务由任务表回调本函数提交（它自己不知道怎么选账号）。
                app._MEDIA_TASKS.set_submitter(app.submit_queued_video_task)
    return app._MEDIA_TASKS


def submit_queued_video_task(task):
    """把排队中的任务真正提交到上游。返回 `{upstream_id, account}`。

    **只用 task 里带回来的字段**（body/model/realm/key 都在内存队列里），所以这里
    不依赖请求上下文——后台线程没有 self。失败抛 `wb_media.MediaError`，任务表会把
    它标成 `rejected`（一分没花、客户端可立刻重试）。
    """
    body = task.get("body") or {}
    model_id = task.get("model")
    realm = task.get("realm") or "cn"
    store = app.media_tasks()

    key_id = task.get("key") or ""
    require_media_scope = False
    if key_id:
        entry = next((item for item in app.configured_keys()
                      if item.get("id") == key_id), None)
        # A queued task whose key was deleted must not fall back to the whole
        # pool: that would spend from accounts the key never owned.
        allowed = (wb_settings.key_allowed_accounts(entry)
                   if entry is not None else set())
        require_media_scope = bool(entry is not None
                                   and wb_settings.key_pool_scope(entry) == "media")
    else:
        allowed = None

    try:
        cost_hint = app.media_cost_hint(
            task.get("model"), task.get("seconds") or 5,
            task.get("resolution"),
            with_reference=bool(task.get("has_reference_materials")),
            audio=task.get("enable_audio") is not False)
    except Exception:
        cost_hint = 0

    def pick(avoid):
        return app._pick_media_account_for(
            realm, model_id, cost_hint, avoid, allowed=allowed,
            require_media_scope=require_media_scope)

    guard = wb_accounts.CreditGuard(app, realm)
    with store._account_reserve_lock:
        excluded = set(store.busy_accounts() or ())
        account = guarded_media_pick(guard, pick, excluded, model_id, body, cost_hint)
        if account is None:
            # 所有账号都在跑任务：退一步用任意可用账号（排队总比报错好）。
            account = guarded_media_pick(guard, pick, set(), model_id, body, cost_hint)
        if account is None:
            raise wb_media.MediaError("UPSTREAM", "没有可用账号跑这次生视频")
        store.reserve_submitting_account(task.get("id"), account.uid)
    try:
        submission = wb_media_client.submit_video(account, body)
        account.note_success(model=model_id)
        result = {"upstream_id": submission["taskId"], "account": account.uid}
        if guard.held:
            result["release_credit"] = guard.release
        return result
    except BaseException:
        guard.release()
        raise


def read_catalog_dump(realm):
    """冷启动时从留档副本读 `/v3/config` 原文；读不到返回 None。

    `catalog/README.txt` 原先写着「Nothing reads it back」。媒体目录是第一个真的
    会读它的消费者（该文件的说明已同步更新）：内存缓存 `_catalog_raw` 只在成功拉取
    后才有，重启后的第一分钟要靠这份副本，否则一次生图会先白白多打一次上游。
    """
    try:
        path = app.catalog_cache_path(realm)
        if not os.path.isfile(path):
            return None
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except Exception:
        return None
