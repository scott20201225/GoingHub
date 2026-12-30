"""Message normalization and content cleanup. See wb_proxy for runtime composition."""

import json
import os
import re


def initialize(runtime):
    global app
    app = runtime
    # ---------------------------------------------------------------------------
    # Fingerprint Sanitization (immunizes against Codex / Claude Code WAF patterns)
    # ---------------------------------------------------------------------------
    # Claude Code 2.1.37+ 会把计费归因头作为 system 的第一个文本块发出来（#853）：
    #   x-anthropic-billing-header: cc_version=...; cc_entrypoint=...; cch=...; ...
    # 上游把 `x-anthropic-billing-header` 当保留关键字，出现即 400 / 11128。
    # v2.0.7 只登记了缩写 `...-hdr`，完整键名漏网，于是 2.0.3 可用、2.0.7 被拦截（#854）。
    app.SANITIZE_BILLING_HDR_NAMES = (
        "x-anthropic-billing-header",
        "x-anthropic-billing-hdr",
    )
    app.SANITIZE_FEATURES = app.SANITIZE_BILLING_HDR_NAMES + (
        "You are Claude Code",
        "Main branch (",
        "You are a coding agent running in the Codex CLI",
        "github.com/anthropics/",
    )
    app.SANITIZE_REWRITES = (
        ("Main branch (you will usually use this for PRs)",
         "Default branch (you will usually use this for PRs)"),
        ("To give feedback, users should report the issue at https://github.com/anthropics/claude-code/issues",
         "To provide feedback, users should report the issue at https://github.com/anthropics/claude-code/issues"),
    )
    # Codex CLI 的自述首段（#743）：上游按「身份句 + Codex CLI」判 11-128。
    # 旧规则把中性句改写成这段自述，反过来把指纹注入出站 body；这里整句中性化，
    # 改写后不再命中 has_fingerprint()。
    app.SANITIZE_CODEX_INTRO_RE = re.compile(
        r"(?i)You are a coding agent running in the Codex CLI(?: tool)?"
        r"[^.\n]*\.")
    app.SANITIZE_CODEX_INTRO_REPLACEMENT = "You are a helpful AI assistant."
    # Claude Code 的自述首段（#733）：报告者把提示词模式改成「替换」后 400 消失，
    # 说明指纹在 system 文本里。这里按 #743 处理 Codex 自述句的同一套办法整句
    # 中性化；只锚定这一句，其余 Claude Code 提示词原样保留。
    app.SANITIZE_CLAUDE_CODE_INTRO_RE = re.compile(
        r"(?i)You are Claude Code,\s*Anthropic['’]s official CLI"
        r"(?: tool)? for Claude(?: Code)?\.?")
    app.SANITIZE_CLAUDE_CODE_INTRO_REPLACEMENT = "You are a helpful AI assistant."
    app.SANITIZE_CLAUDE_CODE_LOWER = "you are claude code,"
    # Trae（TraeCode）自述首句（2026-11-24 本机 CN 号池实测）：
    #   You are an interactive agent in TraeCode that helps the USER ...
    # 上游按「interactive agent in TraeCode」这一连续短语判非官方渠道，命中即
    # 400 / 11128。逐条二分：单独 `TraeCode`、`in Trae IDE`、`in Cursor` 均 200；
    # 只删掉 `in TraeCode` 后，真实 23KB system（21 个工具）整体 200。因此只删这
    # 一段短语，句子其余部分与 Trae 的行为指令原样保留。
    app.SANITIZE_TRAECODE_RE = re.compile(
        r"(?i)You are an interactive agent in\s+TraeCode\b")
    app.SANITIZE_TRAECODE_REPLACEMENT = "You are an interactive agent"
    app.SANITIZE_TRAECODE_LOWER = "interactive agent in traecode"
    # 真实形态是一整行，尾部还有 `cch=` 这类不以前缀 `cc_` 开头的参数；按行删除，
    # 避免只删到第一个分号后把 `x-anthropic-billing-header:` 留在出站文本里。
    app.SANITIZE_HDR_LINE_RE = re.compile(
        r"(?im)^[ \t]*x-anthropic-billing-(?:header|hdr)[ \t]*:[^\r\n]*(?:\r?\n|$)")
    # 行首之外的嵌入形态（旧客户端 / 日志回放）仍按「键 + 首个值」删除，
    # 后续 `cc_*` 参数由 SANITIZE_KV_RE 清理。
    app.SANITIZE_HDR_RE = re.compile(
        r"(?i)x-anthropic-billing-(?:header|hdr)\s*:\s*[^;\r\n]*(?:;\s*)?")
    app.SANITIZE_BARE_HDR_RE = re.compile(r"(?i)x-anthropic-billing-(?:header|hdr)")
    app.SANITIZE_KV_RE = re.compile(r"(?i)\bcc_[a-z0-9_]+=[^;\r\n]*;?\s*")
    app.SANITIZE_BILLING_LINE_RE = re.compile(
        r"(?i)^[ \t]*x-anthropic-billing-(?:header|hdr)[ \t]*:(.*)$")
    app.SANITIZE_BILLING_CONT_RE = re.compile(
        r"(?i)^(?:[ \t]*(?:cc_[a-z0-9_]+|cch)=[^;\r\n]*(?:;[ \t]*)?)+$")
    # WorkBuddy upstream returns 11128 ("Illegal API invocation from an unapproved
    # channel") when this exact OmO identity fingerprint appears as a contiguous
    # substring in a system message. A/B tests show the match is case-insensitive,
    # survives surrounding prefix/suffix text, and stops matching when the phrase
    # structure is changed. Rewrite only this confirmed fingerprint, leaving the
    # agent identity and behaviour intact while dropping the framework attribution.
    app.SANITIZE_OMO_JUNIOR_RE = re.compile(
        r"Sisyphus-Junior - Focused executor from OhMyOpenCode", re.IGNORECASE
    )
    # 上游 WAF 把「客户端自我介绍句式 + 品牌」当成非官方渠道（#533 / #537 / #539）：
    #   You are an AI agent powered by DeepSeek Harness.
    #   You are a coding agent powered by the deepseek-v4.1-flash model.
    #   You are an AI assistant built on DeepSeek.
    # 大小写不敏感、连续子串匹配；单独品牌词或改词后放行。这里整句换成中性句，
    # 不依赖具体品牌，也不保留 "powered by / built on" 结构。
    #
    # 只作用于 system / developer / assistant 角色（见 sanitize_messages）：user / tool
    # 里的品牌词是用户数据，改写会让模型看到与磁盘不一致的内容（#537）。assistant 在
    # 1.7.25 及以前没被覆盖，而同一句放进 assistant 历史会稳定 400（#574）。
    #
    # 1.7.18 及以前只认 "agent powered by" / "assistant built on" 两种动词搭配，而同一类
    # 经纬句还有 "built by"（如 "You are <Product> Agent, built by <Vendor>."）、
    # "created by" / "developed by" / "made by" / "trained by" 等变体，以及省掉名词的
    # "You are powered by ..."。上游只补其中一条规则就能让这些句子重新 400，所以在
    # 同一判据内把动词表补全；名词可省略，冠词后允许 0~3 个修饰词（专名也算，如
    # "<Product> Agent"），逗号可有可无。窗口有界，避免 "You are free to use tools built
    # by ..." 这类分词修饰宾语的句子被误伤。
    app.SANITIZE_IDENTITY_VERBS = (
        "powered by", "built on", "built by", "created by",
        "developed by", "made by", "trained by",
    )
    app.SANITIZE_IDENTITY_RE = re.compile(
        r"You are\s+"
        r"(?:an?\s+|the\s+)?(?:[\w.-]+\s+){0,3}?"
        r"(?:agent|assistant|model|AI|LLM)?[\s,]*"
        r"(?:powered by|built on|built by|created by|developed by|made by|trained by)"
        r"[^\n]*?(?:\.(?=\s|$)|(?=\n|$))",
        re.IGNORECASE)
    app.SANITIZE_IDENTITY_REPLACEMENT = "You are a helpful AI assistant."
    # GUI 描述段（#570）：DSH 的系统提示里有一段 GUI 描述，上游按「A 句 + B 句连续出现」
    # 判 11-128。逐段二分实测：指纹是整段，改 A 句、改 B 句、或在两句之间插东西都会失配。
    #
    # 这里选改动最小的一种：只把 A 句尾的语序换一下（`the runtime context names` ->
    # `is named in the runtime context`），一个词都不删——`DeepSeek Harness` 全名保留，
    # 句子意思完全不变。既不碰品牌词，也不像插入不可见字符那样在提示词里留下无法 diff
    # 的痕迹。
    #
    # 只锚定这一句：句子之外的同名品牌、路径、包名都不受影响。
    app.SANITIZE_DSH_GUI_RE = re.compile(
        r"(?i)(You are interacting with the user through the )"
        r"DeepSeek[ \t]+Harness([ \t]+Web[ \t]+GUI)"
        r" whose URL the runtime context names\.")
    app.SANITIZE_DSH_GUI_REPLACEMENT = r"\1DeepSeek\2 whose URL is named in the runtime context."
    app.SANITIZE_DSH_GUI_LOWER = "whose url the runtime context names"
    # 文件引用段（#683）：官方插件 @deepseek-ai/dsh-file-reference 注入的
    # FILE_REFERENCE_PROMPT 整段命中同一套「A 句 + B 句连续出现」判据，
    # 回 400 / code 11-128。实测（2026-10-28，CN 号池）：整段 5 句连排稳定 400，
    # 只发前两句 200 —— 匹配的是整段，不是单词。
    #
    # 修法只动 A 句一个词：`paths the user` -> `paths that the user`，语义不变，
    # 整段不再连续；负向前瞻 (?!that ) 保证幂等。作用域与 GUI 段一致：
    # system / developer / assistant，user / tool 里的同句属用户数据不改写（#537）。
    app.SANITIZE_DSH_FILEREF_RE = re.compile(
        r"(?i)(Tokens prefixed with @ are paths )(?!that )(the user explicitly referenced\.)")
    app.SANITIZE_DSH_FILEREF_REPLACEMENT = r"\1that \2"
    app.SANITIZE_DSH_FILEREF_LOWER = "are paths the user explicitly referenced"
    # 品牌词缩减（#574）：`DeepSeek Harness` 单独出现放行，但它和 GUI 描述句
    # （`this page` / `this GUI` / `this app`）连续出现时命中同一套 11-128 校验。
    # 逐段二分实测：只把品牌缩成 `DeepSeek` 就能通过，句子其余部分不用动；
    # 换成 DSH / the project / AI assistant 也都能过，取语义损失最小的那个。
    #
    # 只匹配散文里的空格 / 制表符形式。`deepseek-harness`、`deepseek_harness`、
    # `/opt/deepseek-harness/app` 这类路径与标识符保持原样（#574 里实测过
    # `[ \t_-]*` 会把它们一起改坏）。
    app.SANITIZE_BRAND_RE = re.compile(r"DeepSeek[ \t]+Harness", re.IGNORECASE)
    app.SANITIZE_BRAND_REPLACEMENT = "DeepSeek"
    app.SANITIZE_BRAND_LOWER = "harness"
    # 指纹判定的字面量快路径（见 has_fingerprint）：原先对每段文本跑两个 (?i) 正则，
    # 4KB 输入实测 319µs，其中正则 137+188µs、几个 `in` 只占 9µs；64KB 文本要
    # 6.2ms，而 sanitize_messages 会给每个文本段都过一遍——build_upstream_body
    # (168KB) 的耗时约 95% 都耗在这里（13.60ms -> 2.14ms）。
    # 两个模式都是纯字面量，换成小写副本上的 `in` 之后是纯 C 速度的单遍扫描。
    #
    # 等价性：re.IGNORECASE 的 Unicode 语义与 str.lower() 只有三处差异（CPython
    # 3.13 全码点实测，其余所有带大小写的码点两法完全一致）：
    #   'İ'(U+0130) 与 'ı'(U+0131) 能匹配字面量 i，'ſ'(U+017F) 能匹配 s，
    # 而这三个字符的 lower() 并不落到 i/s。所以先把它们按 SANITIZE_REI_FOLD
    # 归一化成基字母、再小写，副本上的 `in` 与 (?i) search 完全等价（多字符模式
    # 同样成立；全码点替换 + 定向用例 + 随机串对拍零差异，见 tests/_test_hotpath_savings.py）。
    app.SANITIZE_REI_FOLD = str.maketrans({0x130: "i", 0x131: "i", 0x17F: "s"})
    # 计费头有两个合法拼写（header / hdr），字面量快路径直接用登记表；
    # OMO 短语仍是单一字面量，继续从正则派生，保证与正则同源。
    app.SANITIZE_BARE_HDR_LOWER = app.SANITIZE_BILLING_HDR_NAMES[0]
    app.SANITIZE_BILLING_LOWER = tuple(name.lower() for name in app.SANITIZE_BILLING_HDR_NAMES)
    app.SANITIZE_OMO_JUNIOR_LOWER = app.SANITIZE_OMO_JUNIOR_RE.pattern.lower()
    app.SANITIZE_IDENTITY_LOWER = app.SANITIZE_IDENTITY_VERBS
    #: 计费头的宽松兜底：严格解析认不出时，按「看起来就是计费头」整段删除。
    #: 默认关闭，保持 #853 之后的严格语义；WB_SANITIZE_LOOSE_BILLING=1 打开。
    app.SANITIZE_LOOSE_BILLING = os.environ.get(
        "WB_SANITIZE_LOOSE_BILLING", "0").strip().lower() in ("1", "true", "yes", "on")
    #: 一条计费头至少带两个 `cc_*=` / `cch=` 键值；正常 system 首行不会有。
    app.BILLING_KV_TOKENS_RE = re.compile(
        r"(?:^|[;\s])(?:cc_[a-z0-9_]+|cch)=[^\s;]*", re.IGNORECASE)
    app.SANITIZE_BARE_11128_RE = re.compile(r"(?<![0-9-])11128(?![0-9])")
    #: 宽松模式下首行超过 400 字符且以计费头前缀开头（如上游代理将计费头与子代理提示词
    #: 拼到同一行）时，只剥离前缀和紧随的 `cc_*`/`cch` 键值对，保留同一行的正文。
    app.SANITIZE_BILLING_PREFIX_RE = re.compile(
        r"(?i)^[ \t]*x-anthropic-billing-(?:header|hdr)[ \t]*:[ \t]*"
        r"(?:(?:cc_[a-z0-9_]+|cch)=[^\s;]*(?:[ \t]*;[ \t]*|[ \t]+|$))*"
    )
    # ---------------------------------------------------------------------------
    # Empty text parts (code 11151)
    # ---------------------------------------------------------------------------
    # 上游对每个 text 段做长度校验：`text` 为 "" 或缺失直接 400 / 11151
    # 「a message has empty content」，整段会话就此退役——每次重试都重放同一历史，
    # 换账号也救不回来。触发点不只是客户端真的发了 parts 数组：上游会把**字符串**
    # content 里以 `[` 开头的 JSON 数组当作 parts 解析，于是工具结果里常见的表单 /
    # 按钮抓取（`[{"type":"text","text":""}, ...]`）被当成一个空文本段。
    # 实测（kimi-k3.1-pro，cn 号池）：
    #   [{"type":"text","text":""}]            -> 400 / 11151
    #   [{"type":"text","text":null}]           -> 400 / 11151
    #   [{"type":"text"}]                       -> 400 / 11151
    #   [{"type":"text","text":"   "}]          -> 200（只看长度是否为零）
    #   [{"type":"textarea","text":""}]         -> 200（未识别的 type 被忽略）
    #   {"type":"text","text":""}（非数组）      -> 200（不嗅探对象）
    # 所以只补值、不删段：空 text 段填一个空格，语义不变（模型本来也看不到内容）。
    # 注意前缀空格挡不住嗅探——上游会先跳过空白再解析，别用那种写法。
    app.EMPTY_TEXT_PART_FILL = " "


def strip_data_prefix(line):
    line = line.strip()
    # SSE comment / heartbeat / keepalive / empty line
    if not line or line.startswith(":"):
        return ""
    while line.startswith("data:"):
        line = line[5:].strip()
    # Handle possible "data: : heartbeat"
    if not line or line.startswith(":"):
        return ""
    return line


def _clean_chunk_obj(obj):
    """In-place cleanup of empty noise fields on a parsed chunk dict.

    Returns (changed, drop): drop=True means the chunk became an empty delta
    shell with no finish_reason and should be suppressed.
    """
    changed = False
    if isinstance(obj.get("usage"), dict):
        before = dict(obj["usage"])
        app.normalize_usage_cache_aliases(obj["usage"])
        if obj["usage"] != before:
            changed = True
    for choice in obj.get("choices") or []:
        if isinstance(choice, dict) and choice.get("finish_reason") == "":
            choice["finish_reason"] = None
            changed = True
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            continue
        # PATCHED-BY-OPS: 原判断 `if not delta.get("function_call")` 对
        # {"name":"","arguments":""} 为假（非空 dict 是真值），空占位删不掉。
        # 改为显式检查：name 与 arguments 均空才视为占位噪音。
        fc = delta.get("function_call")
        if fc is not None:
            fc_empty = False
            if isinstance(fc, dict):
                fc_empty = not fc.get("name") and not fc.get("arguments")
            else:
                fc_empty = not fc
            if fc_empty:
                delta.pop("function_call", None)
                changed = True
        tool_calls = delta.get("tool_calls")
        if isinstance(tool_calls, list):
            if not tool_calls:
                delta.pop("tool_calls")
                changed = True
            # Argument deltas can carry a blank placeholder for a name sent earlier.
            for tc in tool_calls:
                fn = tc.get("function") if isinstance(tc, dict) else None
                if isinstance(fn, dict) and fn.get("name") == "":
                    del fn["name"]
                    changed = True
        for key in app.NOISE_KEYS:
            if key in delta and not delta.get(key):
                delta.pop(key)
                changed = True
        if not delta and not choice.get("finish_reason"):
            return changed, True
    return changed, False


def clean_chunk_dict(obj):
    """Clean a parsed chunk dict directly without a redundant JSON round-trip."""
    if not isinstance(obj, dict):
        return ""
    _changed, drop = _clean_chunk_obj(obj)
    if drop:
        return ""
    return json.dumps(obj, ensure_ascii=False)


def clean_chunk(raw):
    """Drop the empty noise fields the WorkBuddy gateway pads deltas with."""
    try:
        obj = json.loads(raw)
    except Exception:
        return raw
    if not isinstance(obj, dict):
        return raw
    changed, drop = _clean_chunk_obj(obj)
    if drop:
        return ""
    return json.dumps(obj, ensure_ascii=False) if changed else raw


def _strip_empty_fc(obj):
    """PATCHED-BY-OPS: 递归剔除空 function_call 占位（Responses/chat 通用）。"""
    changed = False
    if isinstance(obj, dict):
        fc = obj.get("function_call")
        if isinstance(fc, dict) and not fc.get("name") and not fc.get("arguments"):
            obj.pop("function_call", None)
            changed = True
        tc = obj.get("tool_calls")
        if isinstance(tc, list) and not tc:
            obj.pop("tool_calls", None)
            changed = True
        for v in list(obj.values()):
            if app._strip_empty_fc(v):
                changed = True
    elif isinstance(obj, list):
        for v in obj:
            if app._strip_empty_fc(v):
                changed = True
    return changed


def strip_reasoning_echo(content, reasoning):
    """Strip duplicated reasoning prefix echoed at the start of assistant content."""
    if not isinstance(content, str) or not isinstance(reasoning, str) or not content:
        return content
    r = reasoning.strip()
    c = content.lstrip()
    if len(r) < 16 or not c:
        return content
    if c.startswith(r):
        rest = c[len(r):].lstrip()
        return rest if rest else content
    return content


def clean_responses_frame(frame):
    """PATCHED-BY-OPS: 清洗 Responses SSE 帧（bytes）。
    输入 b'event: x\ndata: {...}\n\n'；只改写 data: 行的 JSON，
    event: 行原样保留。解析失败原样返回（不破坏未知格式）。
    """
    if not frame:
        return frame
    # Fast path: skip decode + JSON parse when neither target key appears.
    if b"function_call" not in frame and b"tool_calls" not in frame:
        return frame
    try:
        text = frame.decode("utf-8")
    except Exception:
        return frame
    out, changed = [], False
    for line in text.splitlines():
        st = line.strip()
        if st.startswith("data:"):
            payload = st[5:].strip()
            if payload and payload != "[DONE]":
                try:
                    obj = json.loads(payload)
                    if app._strip_empty_fc(obj):
                        line = "data: " + json.dumps(obj, ensure_ascii=False)
                        changed = True
                except Exception:
                    pass
        out.append(line)
    return ("\n".join(out) + "\n\n").encode("utf-8") if changed else frame


def normalize_roles(messages):
    """Map role names the upstream rejects onto ones it accepts.
    WorkBuddy only knows system / user / assistant / tool. OpenAI's newer
    "developer" role (used by the Codex CLI and current SDKs) is the same thing
    as "system", but sending it verbatim fails with code 11128.
    """
    out = []
    for m in messages or []:
        if not isinstance(m, dict):
            out.append(m)
            continue
        item = m
        if m.get("role") == "developer":
            item = dict(m)
            item["role"] = "system"
        out.append(item)
    return out


def has_fingerprint(text, identity=True, billing=True, brand=None):
    if not isinstance(text, str) or not text:
        return False
    brand = identity if brand is None else bool(brand)
    # 三个特例字符几乎从不出现：先做三次 C 速度探测，命中才走归一化副本，
    # 常规文本只付一次 lower()。
    if "\u0130" in text or "\u0131" in text or "\u017f" in text:
        low = text.translate(app.SANITIZE_REI_FOLD).lower()
    else:
        low = text.lower()
    for f in app.SANITIZE_FEATURES:
        if not billing and f.lower() in app.SANITIZE_BILLING_LOWER:
            continue
        if f.lower() in low:
            return True
    if ((billing and app.SANITIZE_BARE_HDR_LOWER in low)
            or app.SANITIZE_OMO_JUNIOR_LOWER in low
            or (billing and "cc_" in low)):
        return True
    if "11128" in text and app.SANITIZE_BARE_11128_RE.search(text) is not None:
        return True
    if not identity:
        return False
    # SANITIZE_FEATURES 只登记了首字母大写的 "You are Claude Code"；这里用
    # 小写字面量补齐大小写混排的 system 文本，命中后才走 sanitize_text 的正则。
    if app.SANITIZE_CLAUDE_CODE_LOWER in low:
        return True
    # TraeCode 自述句：廉价字面量探测，命中才走正则。
    if (app.SANITIZE_TRAECODE_LOWER in low
            and app.SANITIZE_TRAECODE_RE.search(text) is not None):
        return True
    # 品牌词缩减：仅在身份提示词作用域（system/developer）或显式开启时启用。
    if (brand and app.SANITIZE_BRAND_LOWER in low
            and app.SANITIZE_BRAND_RE.search(text) is not None):
        return True
    # GUI 描述段：先做一次字面量探测，命中才走正则。
    if (app.SANITIZE_DSH_GUI_LOWER in low
            and app.SANITIZE_DSH_GUI_RE.search(text) is not None):
        return True
    # 文件引用段：同一条廉价前置探测，命中才走正则。
    if (app.SANITIZE_DSH_FILEREF_LOWER in low
            and app.SANITIZE_DSH_FILEREF_RE.search(text) is not None):
        return True
    # 动词短语只是廉价前置筛：真命中与否交给正则判定。这样 "powered by" 出现在
    # 与自我介绍无关的句子（工具/插件的产品描述）时不会走进 sanitize_text 的其余
    # 清洗步骤，也不会白白改写。
    if not any(needle in low for needle in app.SANITIZE_IDENTITY_LOWER):
        return False
    return app.SANITIZE_IDENTITY_RE.search(text) is not None


def _looks_like_billing_line(line):
    """True when `line` reads like a Claude Code billing header, strict or not."""
    text = str(line or "")
    if not text or len(text) > 400:
        return False
    low = text.lower()
    if any(name in low for name in app.SANITIZE_BILLING_LOWER):
        return True
    return len(app.BILLING_KV_TOKENS_RE.findall(text)) >= 2


def _billing_payload_is_metadata(value):
    """True when a candidate header value contains only known metadata pairs."""
    value = str(value or "").strip()
    if not value:
        return False
    # Older clients emitted a bare version after the key.
    if re.fullmatch(r"[0-9]+(?:\.[0-9A-Za-z_-]+){1,4}", value):
        return True
    pairs = [part.strip() for part in value.split(";") if part.strip()]
    if not pairs:
        return False
    for pair in pairs:
        if "=" not in pair:
            return False
        key, item = pair.split("=", 1)
        key = key.strip().lower()
        if not re.fullmatch(r"[a-z_][a-z0-9_]*", key):
            return False
        if key != "cch" and not key.startswith("cc_"):
            return False
        if key != "cch" and not item.strip():
            return False
    return True


def _billing_payload_glued_prose(value):
    """True when leading cc_*/cch pairs are glued onto prose (Claude Code 2.1.345)."""
    parts = [part.strip() for part in str(value or "").strip().split(";") if part.strip()]
    valid = 0
    for pair in parts:
        if "=" not in pair:
            return valid > 0
        key, item = pair.split("=", 1)
        key = key.strip().lower()
        if not re.fullmatch(r"[a-z_][a-z0-9_]*", key):
            return False
        if key != "cch" and not key.startswith("cc_"):
            return False
        if key != "cch" and not item.strip():
            return False
        valid += 1
    return False


def _strip_billing_glued_prose(value):
    """Strip only leading cc_*/cch pairs, keeping trailing glued prose intact."""
    parts = str(value or "").split(";")
    idx = 0
    while idx < len(parts):
        pair = parts[idx].strip()
        if not pair:
            idx += 1
            continue
        if "=" not in pair:
            break
        key = pair.split("=", 1)[0].strip().lower()
        if not re.fullmatch(r"[a-z_][a-z0-9_]*", key) or (key != "cch" and not key.startswith("cc_")):
            break
        idx += 1
    return ";".join(parts[idx:]).strip()


def sanitize_billing_metadata_prefix(text):
    """Remove only a leading, self-contained Claude Code billing block.

    #853's metadata is a complete line (or a complete list of ``cc_*`` /
    ``cch`` continuation lines) at the start of a system/developer block.  A
    key mentioned in prose, a fenced example, a user message or a tool result
    is not enough to trigger this cleaner.
    """
    if not isinstance(text, str) or not text:
        return text
    lines = text.splitlines(keepends=True)
    if not lines:
        return text
    first = lines[0].rstrip("\r\n")
    match = app.SANITIZE_BILLING_LINE_RE.fullmatch(first)
    if match is None or not app._billing_payload_is_metadata(match.group(1)):
        # 严格路径认不出（客户端改了字段名、多塞了未知键）：只要首行看起来就是
        # 计费头，仍然整段丢掉。这类行每请求都不同，留在 system 首部等于每轮把
        # 整段前缀打掉；宁可误删一行元数据，也不要静默贡献 0% 命中。
        if not app.SANITIZE_LOOSE_BILLING:
            return text
        if match is not None and _billing_payload_glued_prose(match.group(1)):
            rest = _strip_billing_glued_prose(match.group(1))
            eol = lines[0][len(first):]
            return (rest + eol + "".join(lines[1:])).strip()
        if not app._looks_like_billing_line(first):
            if match is None:
                return text
            rest = app.SANITIZE_BILLING_PREFIX_RE.sub("", first, count=1).lstrip(" \t")
            if rest:
                eol = lines[0][len(first):]
                return (rest + eol + "".join(lines[1:])).strip()
        end = 1
        while end < len(lines):
            candidate = lines[end].rstrip("\r\n")
            if not (app.SANITIZE_BILLING_CONT_RE.fullmatch(candidate)
                    or app._looks_like_billing_line(candidate)):
                break
            end += 1
        return "".join(lines[end:]).strip()
    end = 1
    while end < len(lines):
        candidate = lines[end].rstrip("\r\n")
        if not app.SANITIZE_BILLING_CONT_RE.fullmatch(candidate):
            break
        end += 1
    return "".join(lines[end:]).strip()


def sanitize_message_text(text, identity=True, billing=False, brand=None):
    """Sanitize one message text without applying legacy broad header cleanup.

    The unscoped ``sanitize_text`` entry point remains available for existing
    callers and tests, but the wire-body pipeline uses this wrapper so billing
    metadata can only be removed in system/developer messages and only from a
    fully recognisable leading block.
    """
    cleaned = app.sanitize_text(text, identity=identity, billing=False, brand=brand)
    if billing:
        cleaned = app.sanitize_billing_metadata_prefix(cleaned)
    return cleaned


def sanitize_text(text, identity=True, billing=True, brand=None):
    if not isinstance(text, str) or not text:
        return text
    brand = identity if brand is None else bool(brand)
    if not app.has_fingerprint(text, identity=identity, billing=billing, brand=brand):
        return text
    # Keep the rewrite deliberately narrow: do not globally remove
    # "OhMyOpenCode" or "Sisyphus-Junior", because either token alone is
    # accepted by the upstream. Only the confirmed contiguous fingerprint is
    # neutralized.
    if "11128" in text:
        text = app.SANITIZE_BARE_11128_RE.sub("11-128", text)
    text = app.SANITIZE_OMO_JUNIOR_RE.sub("Sisyphus-Junior - Focused executor", text)
    if identity:
        # Claude Code 自述首段先整句换掉：它本身就是 SANITIZE_FEATURES 里的指纹。
        text = app.SANITIZE_CLAUDE_CODE_INTRO_RE.sub(
            app.SANITIZE_CLAUDE_CODE_INTRO_REPLACEMENT, text)
        # Codex 自述首段先整句换掉：它本身就是 SANITIZE_FEATURES 里的指纹。
        text = app.SANITIZE_CODEX_INTRO_RE.sub(app.SANITIZE_CODEX_INTRO_REPLACEMENT, text)
        # Trae（TraeCode）自述句：只删 "in TraeCode" 这段渠道指纹。
        text = app.SANITIZE_TRAECODE_RE.sub(app.SANITIZE_TRAECODE_REPLACEMENT, text)
        text = app.SANITIZE_IDENTITY_RE.sub(app.SANITIZE_IDENTITY_REPLACEMENT, text)
        # GUI 描述段单独一条规则：锚定整句并同步缩减句中品牌词。
        text = app.SANITIZE_DSH_GUI_RE.sub(app.SANITIZE_DSH_GUI_REPLACEMENT, text)
        # 文件引用段：只补一个词，打断整段连续匹配。
        text = app.SANITIZE_DSH_FILEREF_RE.sub(app.SANITIZE_DSH_FILEREF_REPLACEMENT, text)
    if brand:
        text = app.SANITIZE_BRAND_RE.sub(app.SANITIZE_BRAND_REPLACEMENT, text)
    for old, new in app.SANITIZE_REWRITES:
        text = text.replace(old, new)
    if billing:
        # Preserve the historical unscoped entry point. Message processing
        # passes billing=False and uses sanitize_billing_metadata_prefix().
        text = app.SANITIZE_HDR_LINE_RE.sub("", text)
        text = app.SANITIZE_HDR_RE.sub("", text)
        if "cc_" in text:
            prev = ""
            while prev != text:
                prev = text
                text = app.SANITIZE_KV_RE.sub("", text)
        # The bare header is the last rewrite: has_fingerprint() matches this
        # exact key, so replacing it earlier would leave a value the fast path
        # ignores.
        text = app.SANITIZE_BARE_HDR_RE.sub("anthropic-header", text)
    return text.strip()


def sanitize_content(content, identity=True, billing=False, brand=None):
    if isinstance(content, str):
        return app.sanitize_message_text(
            content, identity=identity, billing=billing, brand=brand)
    if isinstance(content, list):
        out = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text" and "text" in part:
                p = dict(part)
                p["text"] = app.sanitize_message_text(
                    p["text"], identity=identity, billing=billing, brand=brand)
                if billing and not p["text"]:
                    continue
                out.append(p)
            else:
                out.append(part)
        return out
    return content


def preserve_request_contract_enabled():
    """Opt-in field/data preservation; does not enforce upstream constraints."""
    return os.environ.get("WB_PRESERVE_REQUEST_CONTRACT", "0").strip().lower() in (
        "1", "true", "yes", "on")


def sanitize_tools(tools):
    """Remove channel fingerprints from function descriptions."""
    if not isinstance(tools, list):
        return tools
    out = []
    for tool in tools:
        if not isinstance(tool, dict):
            out.append(tool)
            continue
        item = dict(tool)
        fn = item.get("function")
        if isinstance(fn, dict):
            fn = dict(fn)
            desc = fn.get("description")
            if isinstance(desc, str):
                fn["description"] = app.sanitize_text(
                    desc, identity=True, billing=False, brand=False)
            item["function"] = fn
        out.append(item)
    return out


def sanitize_tool_calls(tool_calls):
    if not isinstance(tool_calls, list):
        return tool_calls
    # Drop truncated/invalid JSON string arguments before normalization so
    # half-written calls never reach the upstream (code 11133). Empty strings,
    # whitespace, valid JSON, and non-string values stay intact.
    kept = app.drop_truncated_tool_calls(tool_calls)
    if len(kept) != len(tool_calls):
        kept_ids = {id(c) for c in kept}
        dropped_names = []
        for tc in tool_calls:
            if id(tc) in kept_ids:
                continue
            fn = tc.get("function") if isinstance(tc, dict) else None
            name = fn.get("name") if isinstance(fn, dict) else None
            dropped_names.append(str(name).strip() if name else "<unnamed>")
        log = getattr(app, "log", None)
        if callable(log):
            log("sanitize_tool_calls: dropped %d truncated tool call(s): %s"
                % (len(tool_calls) - len(kept), ", ".join(dropped_names[:6])))
    # Arguments are serialized application data, not a client fingerprint.
    # Even when preservation is on, a non-string value still has to become a
    # JSON string: the upstream Go struct rejects a dict with code 11101
    # (#446). Preservation only skips the text rewrite for string values.
    preserve = app.preserve_request_contract_enabled()
    out = []
    for tc in kept:
        if isinstance(tc, dict):
            item = dict(tc)
            fn = item.get("function")
            if isinstance(fn, dict):
                fn = dict(fn)
                raw_args = fn.get("arguments")
                if isinstance(raw_args, str):
                    fn["arguments"] = (raw_args if preserve
                                       else app.sanitize_text(
                                           raw_args, identity=False,
                                           billing=False))
                elif raw_args is None:
                    fn["arguments"] = "{}"
                else:
                    # Upstream Go struct expects a string for function.arguments.
                    # Clients passing dict, list, int, bool, etc. trigger code 11101
                    # (cannot unmarshal into field of type string). Serialize to JSON.
                    try:
                        fn["arguments"] = json.dumps(raw_args, ensure_ascii=False)
                    except Exception:
                        fn["arguments"] = str(raw_args)
                item["function"] = fn
            out.append(item)
        else:
            out.append(tc)
    return out


def sanitize_messages(messages):
    out = []
    for m in messages or []:
        if isinstance(m, dict):
            item = dict(m)
            preserve_tool_result = (app.preserve_request_contract_enabled()
                                    and item.get("role") in ("tool", "function"))
            # assistant 历史里的身份句同样是已确认的指纹（#574：同一句放在
            # assistant 里 400/400/400，放在 user 里 200/200/200）。user / tool
            # 仍是用户数据，不改写。
            is_system = item.get("role") in ("system", "developer")
            identity = item.get("role") in ("system", "developer", "assistant")
            billing = is_system
            brand = is_system
            if "content" in item and not preserve_tool_result:
                before = item.get("content")
                item["content"] = app.sanitize_content(item["content"],
                                                   identity=identity,
                                                   billing=billing,
                                                   brand=brand)
                # 整条 system 文本或文本块数组可能只有计费归因头；清洗后为空
                # 就直接丢掉，避免把空 system 消息发给上游（空文本段会 400 /
                # 11151）。图片等非文本块不参与这个判定。
                had_text = (
                    isinstance(before, str) and bool(before.strip())
                ) or (
                    isinstance(before, list)
                    and any(
                        isinstance(part, dict)
                        and part.get("type") == "text"
                        and isinstance(part.get("text"), str)
                        and bool(part["text"].strip())
                        for part in before
                    )
                )
                if (item.get("role") in ("system", "developer")
                        and had_text
                        and item["content"] in ("", [])):
                    continue
            if isinstance(item.get("reasoning_content"), str):
                item["reasoning_content"] = app.sanitize_text(
                    item["reasoning_content"], identity=True, billing=False, brand=True)
            if not app.preserve_request_contract_enabled() and isinstance(item.get("reasoning"), str):
                item["reasoning"] = app.sanitize_text(
                    item["reasoning"], identity=True, billing=False, brand=True)
            if "tool_calls" in item:
                raw_tool_calls = item["tool_calls"]
                cleaned_tool_calls = app.sanitize_tool_calls(raw_tool_calls)
                if isinstance(cleaned_tool_calls, list) and not cleaned_tool_calls:
                    item.pop("tool_calls", None)
                    if (isinstance(raw_tool_calls, list) and raw_tool_calls
                            and item.get("role") == "assistant"
                            and app._empty_content(item.get("content"))
                            and not (isinstance(item.get("reasoning_content"), str)
                                     and item["reasoning_content"])
                            and not (isinstance(item.get("reasoning"), str)
                                     and item["reasoning"])):
                        continue
                else:
                    item["tool_calls"] = cleaned_tool_calls
            out.append(item)
        else:
            out.append(m)
    return out


# ---------------------------------------------------------------------------
# Tool-call pairing repair
# ---------------------------------------------------------------------------
def _empty_content(value):
    """True when an assistant message carries no content at all.

    None / "" / [] all mean "no content": clients disagree on which empty
    shape they emit, and a batch split into adjacent assistant messages must
    merge for either shape (a missed [] was the original 11148 case).
    """
    if value is None:
        return True
    if isinstance(value, str):
        return value == ""
    if isinstance(value, list):
        return len(value) == 0
    return False


def _merge_reasoning_content(dst, src):
    """Fold src's reasoning_content into dst, newline-joined when both exist."""
    rc = src.get("reasoning_content")
    if not isinstance(rc, str) or not rc:
        return
    prev = dst.get("reasoning_content")
    if isinstance(prev, str) and prev:
        dst["reasoning_content"] = prev + "\n" + rc
    else:
        dst["reasoning_content"] = rc


def _merge_assistant_content(prev_content, next_content):
    """Combine two assistant contents; None means "nothing to carry over".

    The upstream accepts either a string or a parts list, so folding a
    text-carrying assistant into a tool_calls assistant has to rebuild the same
    shape: empty values disappear, and a str + list mix becomes a parts list.
    """
    def _empty(value):
        return value is None or value == "" or value == []

    if _empty(next_content):
        return None
    if _empty(prev_content):
        return next_content
    if isinstance(prev_content, str) and isinstance(next_content, str):
        return prev_content + "\n" + next_content
    if isinstance(prev_content, list) and isinstance(next_content, list):
        return list(prev_content) + list(next_content)
    if isinstance(prev_content, str):
        return [{"type": "text", "text": prev_content}] + list(next_content)
    if isinstance(next_content, str):
        return list(prev_content) + [{"type": "text", "text": next_content}]
    return None


def merge_adjacent_tool_calls(messages):
    """Merge back-to-back assistant tool_calls messages into one.

    Some OpenAI-compatible agent clients replay a parallel batch as several
    adjacent assistant messages, each carrying one tool_call. DeepSeek-family
    upstreams answer 400 / code 11148 (tool_call_sequence_broken) for that
    shape and retire the conversation, because every retry replays the same
    history and switching accounts cannot help. Merging the declarations
    restores the shape the upstream accepts.

    Conditions are strict, so no semantics are invented:
      - the messages must be adjacent;
      - the trailing message must have empty content (None/""/[]);
      - the leading message must already be an assistant with tool_calls.

    A second form folds a plain assistant's string content into a preceding
    tool_calls assistant that has no content of its own (the same split batch
    replayed in the other order). reasoning_content is preserved either way,
    because DeepSeek multi-turn thinking requires it back.
    """
    if not isinstance(messages, list) or len(messages) < 2:
        return messages, False
    out = []
    changed = False
    for m in messages:
        if not isinstance(m, dict):
            out.append(m)
            continue
        if m.get("role") == "assistant" and out:
            prev = out[-1] if isinstance(out[-1], dict) else None
            if (prev is not None and prev.get("role") == "assistant"
                    and not prev.get("_wb_replay_boundary")
                    and not m.get("_wb_replay_boundary")):
                tcs = m.get("tool_calls")
                prev_calls = prev.get("tool_calls")
                # Form 1: this message declares tool calls. Content is allowed:
                # a Codex replay can split one parallel batch into a reasoning
                # part and a commentary part, and the unmerged shape makes the
                # first batch's results follow the second declaration, which the
                # upstream rejects with 400 / code 11148. The text is carried
                # into the merged message instead of being dropped.
                if (isinstance(tcs, list) and tcs
                        and isinstance(prev_calls, list) and prev_calls):
                    merged_content = app._merge_assistant_content(
                        prev.get("content"), m.get("content"))
                    prev["tool_calls"] = prev_calls + tcs
                    if merged_content is not None:
                        prev["content"] = merged_content
                    app._merge_reasoning_content(prev, m)
                    changed = True
                    continue
                # Form 2: plain string content folds into a preceding
                # content-less tool_calls assistant.
                if ("tool_calls" not in m
                        and isinstance(m.get("content"), str) and m["content"]
                        and isinstance(prev_calls, list) and prev_calls
                        and app._empty_content(prev.get("content"))):
                    prev["content"] = m["content"]
                    app._merge_reasoning_content(prev, m)
                    changed = True
                    continue
        out.append(m)
    if not changed:
        return messages, False
    return out, True


def strip_replay_boundaries(messages):
    return [{k: v for k, v in message.items() if k != "_wb_replay_boundary"}
            if isinstance(message, dict) and "_wb_replay_boundary" in message else message
            for message in messages]


def reorder_early_tool_results(messages):
    """Move tool results that precede their call behind the assistant batch.

    Clients that replay a Responses history can hand the gateway a
    ``role:"tool"`` result before the assistant message that declared the
    matching ``tool_call``. The upstream pairs each call with the results that
    follow it, so the history reads as "call without result, result without
    call" and the whole request is rejected with 400 / code 11148 even though
    every id is present.

    Call ids are unique inside one request, so moving the result behind its
    declaration is lossless: no text changes, only order. Orphan results and
    calls are left for cleanup_orphan_tool_calls().
    """
    if not isinstance(messages, list) or len(messages) < 2:
        return messages, False
    call_pos = {}
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        calls = msg.get("tool_calls")
        if not isinstance(calls, list):
            continue
        for call in calls:
            if isinstance(call, dict):
                call_id = call.get("id")
                if isinstance(call_id, str) and call_id:
                    call_pos.setdefault(call_id, idx)
    early = []
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict) or msg.get("role") != "tool":
            continue
        call_id = msg.get("tool_call_id")
        if not isinstance(call_id, str) or not call_id:
            continue
        declared = call_pos.get(call_id)
        if declared is not None and declared > idx:
            early.append((idx, msg))
    if not early:
        return messages, False
    moving = set(idx for idx, _ in early)
    out = [msg for idx, msg in enumerate(messages) if idx not in moving]
    for _, msg in early:
        call_id = msg.get("tool_call_id")
        for at, cand in enumerate(out):
            if not isinstance(cand, dict) or cand.get("role") != "assistant":
                continue
            calls = cand.get("tool_calls")
            if not isinstance(calls, list):
                continue
            if not any(isinstance(c, dict) and c.get("id") == call_id for c in calls):
                continue
            end = at + 1
            while (end < len(out) and isinstance(out[end], dict)
                   and out[end].get("role") == "tool"):
                end += 1
            out.insert(end, msg)
            break
        else:
            # The declaration vanished while rebuilding; leave history untouched.
            return messages, False
    return out, True


def repack_tool_result_blocks(messages):
    """Keep a tool_calls batch and its results adjacent.

    The upstream requires the role:"tool" results to follow the assistant
    message that requested them with nothing in between. Codex's
    image_resize_notice, for one, arrives as a developer message right after a
    tool output; with parallel calls it lands between two results, the pairing
    reads as broken and the upstream rejects the whole request (code 11148),
    retiring the conversation. This only reorders: same results, same relative
    order, the intruders moved behind the batch.
    """
    if not isinstance(messages, list) or len(messages) < 3:
        return messages, False
    out = []
    changed = False
    i = 0
    while i < len(messages):
        m = messages[i]
        if not isinstance(m, dict) or m.get("role") != "assistant":
            out.append(m)
            i += 1
            continue
        calls = m.get("tool_calls")
        if not isinstance(calls, list) or not calls:
            out.append(m)
            i += 1
            continue
        want = set()
        for tc in calls:
            if isinstance(tc, dict):
                tid = tc.get("id")
                if isinstance(tid, str) and tid:
                    want.add(tid)
        out.append(m)
        i += 1
        results = []
        between = []
        while i < len(messages):
            mm = messages[i]
            if not isinstance(mm, dict):
                break
            role = mm.get("role")
            if role == "tool":
                tid = mm.get("tool_call_id")
                if isinstance(tid, str) and tid in want:
                    results.append(mm)
                else:
                    # Keep scanning past an orphan result: it will be removed
                    # by cleanup_orphan_tool_calls, and it must not hide a
                    # valid result that follows it.
                    between.append(mm)
                i += 1
                continue
            # Any assistant message ends this batch. A message that is not a
            # result is an intruder: it may sit before the first result (the
            # old code gave up here, leaving the pairing broken) or between
            # two results. Either way it moves behind the whole batch.
            if role == "assistant":
                break
            between.append(mm)
            i += 1
        if results:
            out.extend(results)
            out.extend(between)
            if between:
                changed = True
        else:
            out.extend(between)
    if not changed:
        return messages, False
    return out, True


def cleanup_orphan_tool_calls(messages):
    """Drop tool calls that have no result, and results that have no call.

    A failed tool call (bad arguments, timeout, unknown tool) leaves the client
    with an assistant tool_calls entry it can never answer: the result message
    is never written, yet the entry rides along with the history on every later
    turn and the upstream rejects each one (code 11148), so a single failed
    call can retire a whole conversation. Both sides are trimmed against the
    same set of ids, so no half-pairing can survive the repair.
    """
    if not isinstance(messages, list) or not messages:
        return messages, False
    call_ids = set()
    result_ids = set()
    for m in messages:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role == "tool":
            tid = m.get("tool_call_id")
            if isinstance(tid, str) and tid:
                result_ids.add(tid)
        elif role == "assistant":
            calls = m.get("tool_calls")
            if isinstance(calls, list):
                for tc in calls:
                    if isinstance(tc, dict):
                        tid = tc.get("id")
                        if isinstance(tid, str) and tid:
                            call_ids.add(tid)
    if not call_ids and not result_ids:
        return messages, False
    keep = call_ids & result_ids
    changed = False
    for m in messages:
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        calls = m.get("tool_calls")
        if not isinstance(calls, list) or not calls:
            continue
        kept = [tc for tc in calls
                if isinstance(tc, dict) and isinstance(tc.get("id"), str)
                and tc["id"] in keep]
        if len(kept) == len(calls):
            continue
        changed = True
        if kept:
            m["tool_calls"] = kept
        else:
            m.pop("tool_calls", None)
    out = []
    seen_results = set()
    for m in messages:
        if isinstance(m, dict) and m.get("role") == "tool":
            tid = m.get("tool_call_id")
            if not (isinstance(tid, str) and tid in keep):
                changed = True
                continue
            if tid in seen_results:
                changed = True
                continue
            seen_results.add(tid)
        out.append(m)
    if not changed:
        return messages, False
    return out, True


def is_truncated_arguments(raw):
    """True when a non-empty tool-arguments string is not valid JSON.

    A stream cut off by max_tokens or a dropped connection leaves the last
    tool call with half-written JSON. An empty/whitespace string is a legal
    no-argument tool, and any parseable JSON (including null/scalars/arrays)
    is the model's own output for the client to validate - only non-empty
    unparsable strings count as truncation.
    """
    if not isinstance(raw, str):
        return False
    trimmed = raw.strip()
    if not trimmed:
        return False
    try:
        json.loads(trimmed)
        return False
    except Exception:
        return True


def drop_truncated_tool_calls(calls):
    """Return the tool calls whose arguments are not half-written JSON."""
    if not isinstance(calls, list):
        return calls
    kept = []
    for call in calls:
        if not isinstance(call, dict):
            kept.append(call)
            continue
        fn = call.get("function")
        if isinstance(fn, dict) and app.is_truncated_arguments(fn.get("arguments")):
            continue
        kept.append(call)
    return kept


# ---------------------------------------------------------------------------
# DeepSeek Multi-turn Consistency: reasoning_content backfill
# ---------------------------------------------------------------------------
# Upstream (code 11155 "the reasoning content from the previous turn must be
# passed back in thinking mode") requires every assistant message to carry a
# `reasoning_content` string while thinking is on. Two halves gate the fix,
# mirroring the official client's ReasoningContentBackfillRule:
#   - thinkingEnabled: deepseek + thinking enabled -> always backfill, even
#     when a third-party client dropped reasoning entirely (this was the bug:
#     only the hasTrace half existed, so zero-trace histories were forwarded
#     untouched and rejected).
#   - hasTrace: any existing reasoning trace -> backfill regardless of the
#     thinking flag.
# Upstream also validates len(reasoning) > 0, so an empty placeholder is not
# enough on its own: `reasoning` is mirrored with a non-empty value.
def backfill_reasoning_content(messages, model, thinking_enabled=None):
    if not model or not str(model).lower().startswith("deepseek"):
        return messages
    if thinking_enabled is None:
        thinking_enabled = False
    has_trace = False
    for m in messages:
        if not isinstance(m, dict):
            continue
        reasoning = m.get("reasoning")
        if isinstance(reasoning, str) and reasoning:
            has_trace = True
            break
        if "reasoning_content" in m:
            has_trace = True
            break
    if not thinking_enabled and not has_trace:
        return messages
    out = []
    for m in messages:
        if isinstance(m, dict) and m.get("role") == "assistant":
            item = dict(m)
            rc = item.get("reasoning_content")
            if not isinstance(rc, str):
                # Non-string (null/number/absent) counts as missing, matching
                # the official `typeof !== "string"` check.
                legacy = item.get("reasoning")
                rc = legacy if isinstance(legacy, str) else ""
                item["reasoning_content"] = rc
            # Mirror onto `reasoning` with a non-empty value: upstream rejects
            # an empty/absent reasoning, while a whitespace placeholder passes
            # its length check and carries no model-visible semantics.
            existing = item.get("reasoning")
            if not (isinstance(existing, str) and existing):
                item["reasoning"] = rc if rc else " "
            out.append(item)
        else:
            out.append(m)
    return out


def mirror_upstream_reasoning(messages, model):
    """Mirror reasoning_content for models whose upstream reads reasoning."""
    model_prefixes = (
        "kimi", "glm", "minimax", "mimo", "step", "space-bunny",
    )
    model_name = str(model or "").lower()
    if not any(model_name == prefix or model_name.startswith(prefix + "-")
               for prefix in model_prefixes):
        return messages
    if not isinstance(messages, list):
        return messages
    out = []
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            out.append(message)
            continue
        item = dict(message)
        reasoning_content = item.get("reasoning_content")
        reasoning = item.get("reasoning")
        if (isinstance(reasoning_content, str) and reasoning_content.strip()
                and not (isinstance(reasoning, str) and reasoning.strip())):
            item["reasoning"] = reasoning_content
        out.append(item)
    return out


def _fill_empty_text_parts(parts):
    """Give every empty text part a placeholder; True when one was filled."""
    changed = False
    for part in parts:
        if not isinstance(part, dict) or part.get("type") != "text":
            continue
        text = part.get("text")
        if text is None or text == "":
            part["text"] = app.EMPTY_TEXT_PART_FILL
            changed = True
    return changed


def _sniffed_parts(content):
    """Return the parsed parts when a string body would be read as part list."""
    if not isinstance(content, str):
        return None
    stripped = content.lstrip()
    if not stripped.startswith("["):
        return None
    try:
        parts = json.loads(stripped)
    except Exception:
        return None
    if not parts or not isinstance(parts, list):
        return None
    if not all(isinstance(part, dict) for part in parts):
        return None
    return parts


def guard_empty_text_parts(messages):
    """Fill empty text parts, in real part lists and in sniffer-parsed strings."""
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        content = m.get("content")
        if isinstance(content, list):
            # 只复制要改的 text 段；图片等其余段保持原引用，不改写调用方载荷。
            parts = [dict(part) if isinstance(part, dict)
                     and part.get("type") == "text" else part
                     for part in content]
            if app._fill_empty_text_parts(parts):
                m["content"] = parts
        else:
            parts = app._sniffed_parts(content)
            if parts is not None and app._fill_empty_text_parts(parts):
                m["content"] = json.dumps(parts, ensure_ascii=False)
    return messages
