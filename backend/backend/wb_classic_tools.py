"""Tool schema handling and streamed call recovery. See wb_proxy for runtime composition."""

import copy
import json
import math
import re
import time
import uuid


def initialize(runtime):
    global app
    app = runtime
    # ---------------------------------------------------------------------------
    # Tool Schema Parameters Normalization (avoids code 11129)
    # ---------------------------------------------------------------------------
    app._SCHEMA_TYPE_MAP = {
        "str": "string",
        "text": "string",
        "int": "integer",
        "bool": "boolean",
        "dict": "object",
        "list": "array",
        "float": "number",
    }
    app._SCHEMA_VALID_TYPES = {"string", "number", "integer", "boolean", "array", "object", "null"}
    # Keyword shapes the upstream Go validator rejects outright with code 11129.
    # Verified one construct at a time against copilot.tencent.com: each of these
    # alone yields 400/11129, and everything else in the list below still passes.
    app._SCHEMA_NUMERIC_KEYS = (
        "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
        "multipleOf", "minLength", "maxLength", "minItems", "maxItems",
        "minProperties", "maxProperties",
    )
    app._SCHEMA_BOOLEAN_KEYS = ("uniqueItems", "deprecated", "readOnly", "writeOnly")
    app._SCHEMA_STRING_KEYS = ("description", "title", "format", "pattern")
    app._SCHEMA_PATTERN_ESCAPE = re.compile(
        r"\\\\|\\Q.*?(?:\\E|\Z)"
        r"|\\u(?:(?P<high>[dD][89a-bA-B][0-9a-fA-F]{2})\\u(?P<low>[dD][c-fC-F][0-9a-fA-F]{2})"
        r"|(?P<hex>[0-9a-fA-F]{4}))|(?P<surrogate>[\uD800-\uDFFF])", re.DOTALL)
    # ---------------------------------------------------------------------------
    # DeepSeek DSML Tool Calls Fallback Parser
    # ---------------------------------------------------------------------------
    app.TAG_START = r"<[^>]*DSML[^>]*"
    app.DSML_CALLS_RE = re.compile(app.TAG_START + r"calls>(.*?)</[^>]*DSML[^>]*calls>", re.DOTALL)
    app.DSML_INVOKE_RE = re.compile(app.TAG_START + r"invoke\s+name=[\x22\x27]([^\x22\x27]+)[\x22\x27]>(.*?)</[^>]*invoke>", re.DOTALL)
    app.DSML_PARAM_RE = re.compile(app.TAG_START + r"parameter\s+name=[\x22\x27]([^\x22\x27]+)[\x22\x27][^>]*>(.*?)</[^>]*parameter>", re.DOTALL)
    # ---------------------------------------------------------------------------
    # Printed tool calls on the Chat Completions path
    # ---------------------------------------------------------------------------
    # The Responses path has parsed DSML text since the tool_choice="none" fix, but
    # /v1/chat/completions -- the route the desktop client actually uses -- still
    # forwarded upstream `content` verbatim. When the model printed its call instead
    # of emitting structured tool_calls, the client saw plain text, found no call,
    # and the turn just ended: the markup stayed in the transcript and nothing ran.
    # Reported by the user as "it keeps stopping by itself".
    #
    # Two spellings show up in the wild:
    #   1. the full-width DSML form the suite already pins:
    #      <||DSML|| calls><||DSML|| invoke name="run_code"> ... </||DSML|| invoke>
    #   2. a hybrid the model mixes on its own -- a plain opening tag with DSML
    #      closing tags, and the first parameter's close tag swallowed whole:
    #      <run_code><parameter name="code">...</parameter>
    #      <parameter name="description">...</|DSML| parameter>
    #      </run_code></invoke></|DSML| parameter></|DSML| invoke></|DSML| calls>
    #
    # parse_dsml_tool_calls() above only matches (1): it wants a DSML opening tag
    # for the calls block, which (2) never has. The parser below is driven by the
    # <parameter> elements instead, because those are spelled the same way in both
    # shapes and a parameter name is the one thing a call cannot do without.
    app.LEAK_PARAM_RE = re.compile(
        r"<\s*(?:\|\s*DSML\s*\|\s*)?(?P<tag>parameter|param|arg|argument)\b"
        r"(?P<attrs>[^>]*)>"
        r"(?P<value>.*?)"
        r"</\s*(?:\|\s*DSML\s*\|\s*)?(?:parameter|param|arg|argument)\s*>",
        re.DOTALL | re.IGNORECASE,
    )
    app.LEAK_TAG_RE = re.compile(
        r"<\s*/?\s*(?:\|\s*DSML\s*\|\s*)?"
        r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?P<attrs>[^>]*)>"
    )
    # The full-width spelling (｜｜DSML｜｜) is what the model actually prints;
    # LEAK_TAG_RE only knows the ASCII bars, so closing-tag boundaries get their
    # own matcher that accepts both.
    app.LEAK_CLOSE_RE = re.compile(
        r"<\s*/\s*(?:\|\s*DSML\s*\|\s*|[\uff5c]+\s*DSML\s*[\uff5c]+\s*)?"
        r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)[^>]*>",
        re.IGNORECASE,
    )
    app.LEAK_NAME_ATTR_RE = re.compile(r"""name\s*=\s*["']([^"']*)["']""")
    app.LEAK_WRAPPER_TAGS = {"calls", "tool_calls", "function_calls", "function_call"}
    app.LEAK_PARAM_TAGS = {"parameter", "param", "arg", "argument"}
    # A printed call is complete once one of these closing tags arrives. The
    # stream filter used to wait for EOF, so a long tool call left the client
    # silent and then dumped the whole block at the end (issue #549).
    app.CALL_CLOSE_TAGS = app.LEAK_WRAPPER_TAGS | {"invoke", "run_code", "run_shell"}
    # First characters of every tag the stream filter has to hold text back for.
    app.LEAK_TAG_PREFIXES = (
        "<run_code", "<run_shell", "<invoke", "<parameter", "<param", "<arg",
        "<argument", "<calls", "<tool_calls", "<function_calls", "<function_call",
        "<think", "<thinking",
        "</run_code", "</run_shell", "</invoke", "</parameter", "</param",
        "</arg", "</argument", "</calls", "</tool_calls", "</function_calls",
        "</function_call", "</think", "</thinking",
        "<|dsml|", "</|dsml|",
    )


# ---------------------------------------------------------------------------
# Tool & Tool Choice Normalization (avoids code 11101 on object tool_choice)
# ---------------------------------------------------------------------------
def normalize_tool_choice(obj):
    if "tool_choice" not in obj:
        return
    tc = obj["tool_choice"]
    if isinstance(tc, str):
        val = tc.strip().lower()
        if val == "none":
            # 这里曾经把 tools/functions 一起删掉，那正是 Agent 死循环的成因：
            # 工具声明没了，模型拿不到函数签名、又没有结构化工具通道，却仍被要求
            # 完成任务，于是把调用降级成 DSML / 伪 JSON 文本塞进 content
            # （tool_calls 为空、finish_reason=stop）。客户端解析不到调用只能再
            # 追问一轮，模型又重复一遍 "I'll do it"，上下文每轮 +2 条消息、token
            # 线性膨胀，直到撑爆窗口或用户手动断开。
            #
            # tool_choice="none" 的语义是「本轮不许调用工具」，这层意思由
            # tool_choice 字段本身表达就够了，不需要抹掉能力声明。
            # 上游把 tool_choice 声明为 string（发对象会 11101），所以保持字符串
            # 原样透传，同时保留 tools。
            #
            # 取舍：实测本上游并不真正遵守 tool_choice="none"（保留 tools 后它
            # 仍返回 tool_calls）。但对比两条路 —— 删 tools 会让模型输出不可解析
            # 的文本、Agent 原地空转；留 tools 则走正常 tool_calls 通道，客户端能
            # 正常执行与回填 —— 后者明显更好。确实需要禁止调用时，客户端不传
            # tools 即可。
            obj["tool_choice"] = "none"
        return
    if isinstance(tc, dict):
        typ = (tc.get("type") or "").strip().lower()
        if typ == "none":
            # 同上：保留 tools 声明。上游只认字符串，对象形式必须降级成
            # "none"，否则 11101。
            obj["tool_choice"] = "none"
        elif typ in ("auto", "required"):
            obj["tool_choice"] = typ
        elif typ == "function":
            name = (tc.get("function") or {}).get("name") or tc.get("name") or ""
            obj["tool_choice"] = name.strip() or "auto"
        else:
            obj.pop("tool_choice", None)
    else:
        obj.pop("tool_choice", None)


def _has_re2_unsupported_pattern(pattern):
    """Detect ECMA-262 / PCRE constructs rejected by Go RE2 (lookarounds, backrefs, etc.)."""
    i = 0
    n = len(pattern)
    in_class = False
    class_start = False
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            if i + 1 >= n:
                return False
            nxt = pattern[i + 1]
            if nxt == "Q":
                end = pattern.find(r"\E", i + 2)
                if end < 0:
                    return False
                i = end + 2
                continue
            if not in_class and nxt in ("1", "2", "3", "4", "5", "6", "7", "8", "9", "G", "Z", "R", "h", "K"):
                return True
            if not in_class and nxt == "k" and i + 2 < n and pattern[i + 2] == "<":
                return True
            if in_class:
                class_start = False
            i += 2
            continue
        if in_class:
            if ch == "]" and not class_start:
                in_class = False
            class_start = False
            i += 1
            continue
        if ch == "[":
            in_class = True
            class_start = True
            i += 1
            if i < n and pattern[i] == "^":
                i += 1
            continue
        if ch == "(" and i + 2 < n and pattern[i + 1] == "?":
            nxt = pattern[i + 2]
            if nxt in ("=", "!", ">", "(", "#", "x"):
                return True
            if nxt == "P" and i + 3 < n and pattern[i + 3] == "=":
                return True
            if nxt == "<" and i + 3 < n and pattern[i + 3] in ("=", "!"):
                return True
        i += 1
    return False


def _normalize_schema_pattern(pattern):
    """Translate Unicode escapes and drop patterns unsupported by Go RE2.

    Returns None when the pattern uses syntax RE2 rejects (lookarounds,
    backreferences, atomic/conditional groups) so callers omit the constraint.
    """
    def replace(match):
        if match["high"]:
            high, low = int(match["high"], 16), int(match["low"], 16)
            codepoint = 0x10000 + ((high - 0xD800) << 10) + (low - 0xDC00)
            return r"\x{%X}" % codepoint
        if match["hex"]:
            return r"\x{%s}" % match["hex"]
        if match["surrogate"]:
            return r"\x{%04X}" % ord(match["surrogate"])
        return match[0]

    normalized = app._SCHEMA_PATTERN_ESCAPE.sub(replace, pattern)
    if _has_re2_unsupported_pattern(normalized):
        return None
    return normalized


def _coerce_schema_number(value):
    """Numbers only. Numeric strings are converted; anything else is dropped."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        try:
            num = float(value.strip())
        except (TypeError, ValueError):
            return None
        if not math.isfinite(num):
            return None
        return int(num) if num.is_integer() else num
    return None


def _coerce_schema_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    return None


def _harden_schema_keywords(s):
    """Make every keyword's value type acceptable to the upstream validator.

    Steps 1-8 of `_deep_normalize_schema` repair `type`, `properties`,
    `required` and `items`; they leave the constraint keywords untouched, so a
    client that serializes numbers as strings reaches the upstream unchanged and
    the whole request is rejected (code 11129).
    """
    for key in app._SCHEMA_NUMERIC_KEYS:
        if key not in s:
            continue
        num = app._coerce_schema_number(s[key])
        if num is None:
            s.pop(key, None)
        else:
            s[key] = num
    for key in app._SCHEMA_BOOLEAN_KEYS:
        if key not in s:
            continue
        flag = app._coerce_schema_bool(s[key])
        if flag is None:
            s.pop(key, None)
        else:
            s[key] = flag
    for key in app._SCHEMA_STRING_KEYS:
        if key not in s:
            continue
        value = s[key]
        if value is None:
            s.pop(key, None)
        elif not isinstance(value, str):
            s[key] = str(value)
        elif key == "pattern":
            normalized_pattern = app._normalize_schema_pattern(value)
            if normalized_pattern is None:
                s.pop(key, None)
            else:
                s[key] = normalized_pattern
    # additionalProperties is a bool or a nested schema, never a string
    if "additionalProperties" in s:
        extra = s["additionalProperties"]
        if isinstance(extra, dict):
            app._deep_normalize_schema(extra)
        else:
            flag = app._coerce_schema_bool(extra)
            if flag is None:
                s.pop("additionalProperties", None)
            else:
                s["additionalProperties"] = flag
    if "enum" in s and not isinstance(s["enum"], list):
        s.pop("enum", None)
    if "examples" in s and not isinstance(s["examples"], list):
        s.pop("examples", None)
    # no keyword ever means "null"; the upstream rejects the request outright
    for key in [k for k, v in s.items() if v is None]:
        s.pop(key, None)
    return s


def _deep_normalize_schema(s):
    """Recursively clean and normalize JSON Schema for upstream Go validator."""
    if not isinstance(s, dict):
        return s

    # 1. Strip metadata fields with null/None values (upstream strictly rejects null description/title)
    for k in list(s.keys()):
        if s[k] is None and k in ("description", "title", "format", "pattern", "items", "default"):
            s.pop(k, None)

    # 2. Normalize type declarations
    if "type" in s:
        typ = s["type"]
        if isinstance(typ, str):
            typ_lower = typ.strip().lower()
            if typ_lower in app._SCHEMA_TYPE_MAP:
                s["type"] = app._SCHEMA_TYPE_MAP[typ_lower]
            elif typ_lower not in app._SCHEMA_VALID_TYPES:
                if "properties" in s:
                    s["type"] = "object"
                elif "items" in s:
                    s["type"] = "array"
                else:
                    s.pop("type", None)
            else:
                s["type"] = typ_lower
        elif isinstance(typ, list):
            s["type"] = [app._SCHEMA_TYPE_MAP.get(str(t).lower(), str(t).lower()) for t in typ if t]

    # 3. Ensure object types always have a properties dictionary
    if s.get("type") == "object" or ("properties" in s and s.get("type") is None):
        if s.get("type") is None:
            s["type"] = "object"
        if "properties" not in s or not isinstance(s.get("properties"), dict):
            s["properties"] = {}

    # 4. Clean required list: drop None, empty strings, ensure list of strings
    if "required" in s:
        req = s["required"]
        if isinstance(req, list):
            cleaned_req = [str(x) for x in req if x is not None and str(x).strip()]
            if cleaned_req:
                s["required"] = cleaned_req
            else:
                s.pop("required", None)
        elif isinstance(req, str) and req.strip():
            s["required"] = [req.strip()]
        else:
            s.pop("required", None)

    # 5. Handle array items: unpack tuple schema into dict, recursively normalize
    if "items" in s:
        items = s["items"]
        if isinstance(items, list):
            first_dict = next((it for it in items if isinstance(it, dict)), None)
            s["items"] = app._deep_normalize_schema(dict(first_dict)) if first_dict is not None else {"type": "string"}
        elif isinstance(items, dict):
            app._deep_normalize_schema(items)
        elif items is None:
            s.pop("items", None)

    # 6. Recursively normalize properties
    if "properties" in s and isinstance(s["properties"], dict):
        for prop_name, prop_val in list(s["properties"].items()):
            if isinstance(prop_val, dict):
                app._deep_normalize_schema(prop_val)

    # 7. Recursively normalize definitions / $defs
    for def_key in ("$defs", "definitions"):
        if def_key in s and isinstance(s[def_key], dict):
            for d_name, d_val in list(s[def_key].items()):
                if isinstance(d_val, dict):
                    app._deep_normalize_schema(d_val)

    # 8. Recursively normalize composition keywords (anyOf, oneOf, allOf)
    for comb_key in ("anyOf", "oneOf", "allOf"):
        if comb_key in s and isinstance(s[comb_key], list):
            for sub in s[comb_key]:
                if isinstance(sub, dict):
                    app._deep_normalize_schema(sub)

    app._harden_schema_keywords(s)
    return s


def _copy_json(val):
    """Fast recursive copy for JSON-compatible dicts/lists (avoids copy.deepcopy overhead)."""
    t = type(val)
    if t is dict:
        return {k: _copy_json(v) for k, v in val.items()}
    if t is list:
        return [_copy_json(x) for x in val]
    if t in (str, int, float, bool, type(None)):
        return val
    return copy.deepcopy(val)


def _normalize_tool_parameters(fn):
    """Ensure function parameters comply with strict upstream schema (avoids code 11129).

    Upstream Go schema validator expects function parameters to have:
      - `type: "object"`
      - `properties: {...}` (a dictionary, even if empty)
      - `required` as a list of strings without nulls
      - valid JSON schema types (converting aliases like 'str'/'int'/'dict' to 'string'/'integer'/'object')
      - no null values in metadata fields like description/title
    This function recursively normalizes nested parameters, properties, items, and definitions.

    Note on WB_PRESERVE_REQUEST_CONTRACT (#423):
      Schema validity normalization is an upstream transport-layer requirement,
      not an application-level data rewriting (unfixed schemas cause upstream to
      reject the call with 400 regardless of preservation flags). This fix strictly
      repairs malformed types without stripping compliant fields or modifying
      existing semantic parameters.
    """
    if not isinstance(fn, dict):
        return
    params = fn.get("parameters")
    if params is None or not isinstance(params, dict):
        fn["parameters"] = {"type": "object", "properties": {}}
        return
    p = _copy_json(params)
    if p.get("type") != "object":
        p["type"] = "object"
    if "properties" not in p or not isinstance(p.get("properties"), dict):
        p["properties"] = {}
    app._deep_normalize_schema(p)
    fn["parameters"] = p
    if fn.get("description") is not None and not isinstance(fn["description"], str):
        fn["description"] = str(fn["description"])


def normalize_tools(obj):
    # Older clients might still send root-level `functions`
    if "functions" in obj and "tools" not in obj:
        funcs = obj.pop("functions")
        if isinstance(funcs, list):
            obj["tools"] = [{"type": "function", "function": f} for f in funcs if isinstance(f, dict)]

    tools = obj.get("tools")
    if not tools or not isinstance(tools, list):
        if "tools" in obj:
            obj.pop("tools", None)
        return
    norm = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        # Wrap top-level name tool definition into Chat Completions function schema
        if "name" in t and "function" not in t:
            fn = {
                "name": t.get("name") or "",
                "description": t.get("description") or "",
                "parameters": t.get("parameters") or {},
            }
            if "strict" in t:
                fn["strict"] = t["strict"]
            app._normalize_tool_parameters(fn)
            norm.append({"type": "function", "function": fn})
        else:
            item = dict(t)
            if item.get("type") != "function":
                item["type"] = "function"
            if "function" in item and isinstance(item["function"], dict):
                fn = dict(item["function"])
                app._normalize_tool_parameters(fn)
                item["function"] = fn
            norm.append(item)
    # The upstream Go validator only accepts function names matching
    # ^[A-Za-z0-9_-]{1,64}$. Entries that cannot satisfy that must be dropped
    # rather than forwarded: a bare server-side declaration such as
    # {"type": "web_search"} normalizes to {"type": "function"} with no
    # "function" object at all, and the upstream then rejects the whole
    # request by path tools[N].function.name (code 11133).
    #
    # Names are dropped, never rewritten: renaming would desynchronize the
    # tool_calls names the model emits from the ones the client knows.
    if norm:
        valid = []
        seen = set()
        dropped = []
        for item in norm:
            fn = item.get("function")
            if not isinstance(fn, dict):
                dropped.append("<no function>")
                continue
            name = str(fn.get("name") or "").strip()
            if not re.match(r"^[A-Za-z0-9_-]{1,64}$", name):
                dropped.append(name or "<empty>")
                continue
            if name in seen:
                dropped.append(name + " <dup>")
                continue
            seen.add(name)
            valid.append(item)
        if dropped:
            app.log("normalize_tools: dropped %d unusable tool(s): %s"
                % (len(dropped), ", ".join(dropped[:6])))
        if valid:
            obj["tools"] = valid
        else:
            obj.pop("tools", None)
    else:
        obj.pop("tools", None)
    if obj.get("tools") and not app.preserve_request_contract_enabled():
        obj["tools"] = app.sanitize_tools(obj["tools"])


def _schema_contains_ref(node):
    if isinstance(node, dict):
        if "$ref" in node:
            return True
        return any(app._schema_contains_ref(value) for key, value in node.items()
                   if key not in ("default", "examples", "example", "enum", "const"))
    if isinstance(node, list):
        return any(app._schema_contains_ref(value) for value in node)
    return False


def _inline_kimi_schema_node(node, defs, seen=None, depth=0, budget=None):
    """Inline local JSON Schema references for Kimi tool declarations."""
    if budget is None:
        budget = [10000]
    if depth > 64:
        return {}
    if budget[0] <= 0:
        budget[0] = -1
        return {}
    budget[0] -= 1

    if isinstance(node, list):
        out = []
        for value in node:
            expanded = app._inline_kimi_schema_node(
                value, defs, seen=seen, depth=depth + 1, budget=budget)
            if budget[0] < 0:
                return {}
            out.append(expanded)
        return out
    if not isinstance(node, dict):
        return node

    ref = node.get("$ref")
    if isinstance(ref, str):
        name = None
        for prefix in ("#/$defs/", "#/definitions/"):
            if ref.startswith(prefix):
                name = ref[len(prefix):].replace("~1", "/").replace("~0", "~")
                break
        if name is None:
            return dict(node)
        active = set(seen or ())
        if not name or name not in defs:
            return {"type": "object"}
        if name in active:
            return {}
        active.add(name)
        expanded = app._inline_kimi_schema_node(
            defs[name], defs, seen=active, depth=depth + 1, budget=budget)
        if budget[0] < 0:
            return {}
        siblings = {}
        root = depth == 0
        for key, value in node.items():
            if key == "$ref" or (
                    root and key in ("$defs", "definitions", "$schema")):
                continue
            child = app._inline_kimi_schema_node(
                value, defs, seen=active, depth=depth + 1, budget=budget)
            if budget[0] < 0:
                return {}
            siblings[key] = child
        if siblings and isinstance(expanded, dict):
            expanded = dict(expanded)
            expanded.update(siblings)
        return expanded

    out = {}
    root = depth == 0
    for key, value in node.items():
        if root and key in ("$defs", "definitions", "$schema"):
            continue
        if key in ("default", "examples", "example", "enum", "const"):
            out[key] = value
            continue
        child = app._inline_kimi_schema_node(
            value, defs, seen=seen, depth=depth + 1, budget=budget)
        if budget[0] < 0:
            return {}
        out[key] = child
    return out


def inline_kimi_tool_schemas(body):
    """Inline $ref/$defs in Kimi tool schemas before the request leaves."""
    if not isinstance(body, dict):
        return body
    model = str(body.get("model") or "").strip().lower()
    if model.startswith("cn:"):
        model = model[3:].strip()
    if not model.startswith("kimi") or not isinstance(body.get("tools"), list):
        return body
    return app.inline_tool_schemas(body)


def inline_tool_schemas(body):
    """Inline local $ref/$defs in tool schemas for all models (parity with Go)."""
    if not isinstance(body, dict):
        return body
    if not isinstance(body.get("tools"), list):
        return body

    for tool in body["tools"]:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function")
        if not isinstance(fn, dict):
            continue
        params = fn.get("parameters")
        if not isinstance(params, dict):
            continue
        if not ("$defs" in params or "definitions" in params
                or app._schema_contains_ref(params)):
            continue

        defs = {}
        for key in ("definitions", "$defs"):
            values = params.get(key)
            if isinstance(values, dict):
                defs.update(values)
        budget = [10000]
        expanded = app._inline_kimi_schema_node(
            params, defs, seen=set(), depth=0, budget=budget)
        if budget[0] < 0:
            continue
        if not isinstance(expanded, dict):
            expanded = {"type": "object"}
        fn = dict(fn)
        fn["parameters"] = expanded
        app._normalize_tool_parameters(fn)
        tool["function"] = fn
    return body


# ---------------------------------------------------------------------------
# Stop Sequence Normalization (avoids code 11101 on a string stop)
# ---------------------------------------------------------------------------
def normalize_stop(obj):
    # OpenAI 把 stop 声明成 string | array，客户端传单个字符串完全合法；本上游的
    # Go 端却把该字段定死为 []string，收到字符串直接 400：
    #   Unmarshal chat params failed with error: json: cannot unmarshal string
    #   into Go struct field Request.stop of type []string   (code 11101)
    # 实测（deepseek-v4.1-flash，同一条 prompt，同一个上游账号）：
    #   "stop": "END"     -> 400 / code 11101
    #   "stop": ["END"]   -> 200
    # 归一化成数组后语义完全等价：OpenAI 里单字符串就是单元素数组，模型侧看到的
    # 停止序列一模一样。空字符串 / 空数组 / null / 非法类型一律删字段——它们的实际
    # 含义都是「没有停止序列」，而空值本身在上游同样会被判参数不合法。
    if "stop" not in obj:
        return
    val = obj["stop"]
    if isinstance(val, str):
        val = [val] if val else []
    elif isinstance(val, (list, tuple)):
        val = [s for s in val if isinstance(s, str) and s]
    else:
        val = []
    if val:
        obj["stop"] = val
    else:
        obj.pop("stop", None)


def parse_dsml_tool_calls(text):
    if not text or "DSML" not in text:
        return None, text
    match = app.DSML_CALLS_RE.search(text)
    if not match:
        return None, text
    calls_block = _normalize_dsml_bars(match.group(1))
    tool_calls = []
    for inv_match in app.DSML_INVOKE_RE.finditer(calls_block):
        func_name = inv_match.group(1)
        params_block = _normalize_dsml_bars(inv_match.group(2))
        params = {}
        for p_match in _DSML_PARAM_FULL_RE.finditer(params_block):
            attr = app.LEAK_NAME_ATTR_RE.search(p_match.group("attrs") or "")
            if not attr or not attr.group(1):
                continue
            params[attr.group(1)] = _dsml_param_value(
                p_match.group("attrs"), p_match.group("value"))
        tool_calls.append({
            "id": app._new_id("call_"),
            "name": func_name,
            "arguments": json.dumps(params, ensure_ascii=False),
        })
    clean = (text[:match.start()].strip() + " " + text[match.end():].strip()).strip()
    return tool_calls, clean


def _normalize_dsml_bars(text):
    """Fold full-width or repeated bars around DSML back to ASCII '|DSML|'."""
    return re.sub(r"(?:\||\uff5c)+\s*DSML\s*(?:\||\uff5c)+", "|DSML|", text)


_DSML_STRING_ATTR_RE = re.compile(r"""\bstring\s*=\s*["']?(true|false)["']?""", re.I)
_DSML_PARAM_FULL_RE = re.compile(
    r"<\s*(?:\|\s*DSML\s*\|\s*)?parameter\b(?P<attrs>[^>]*)>(?P<value>.*?)</\s*(?:\|\s*DSML\s*\|\s*)?parameter\s*>",
    re.DOTALL | re.IGNORECASE,
)
_THINK_BLOCK_RE = re.compile(r"<think(?:ing)?>(.*?)</think(?:ing)?>", re.DOTALL | re.IGNORECASE)


def _dsml_param_value(attrs, raw):
    val = str(raw or "").strip()
    m = _DSML_STRING_ATTR_RE.search(str(attrs or ""))
    if m and m.group(1).lower() == "false":
        try:
            return json.loads(val)
        except (ValueError, TypeError):
            return val
    return val


def extract_thinking_from_message(message):
    """Move <thinking>...</thinking>/<think>...</think> blocks from content to reasoning_content."""
    if not isinstance(message, dict):
        return False
    content = message.get("content")
    if not isinstance(content, str) or "<think" not in content.lower():
        return False
    blocks = []
    def _cap(m):
        blocks.append(m.group(1).strip())
        return ""
    cleaned = _THINK_BLOCK_RE.sub(_cap, content).strip()
    if not blocks:
        return False
    think_text = "\n".join(b for b in blocks if b)
    existing = message.get("reasoning_content")
    if not (isinstance(existing, str) and existing):
        message["reasoning_content"] = think_text
        existing = think_text
    if cleaned and isinstance(existing, str) and existing:
        cleaned = app.strip_reasoning_echo(cleaned, existing)
    message["content"] = cleaned
    return True


class ThinkingStreamSplitter:
    """Incrementally split <thinking>/<think> blocks out of streamed content."""

    OPEN_TAGS = ("<thinking>", "<think>")
    CLOSE_TAGS = ("</thinking>", "</think>")

    def __init__(self):
        self.in_think = False
        self.buf = ""

    def feed(self, text):
        if not text:
            return []
        self.buf += text
        out = []
        while self.buf:
            low = self.buf.lower()
            if not self.in_think:
                idx = low.find("<think")
                if idx == -1:
                    keep = 0
                    for i in range(1, min(len(self.buf), 10) + 1):
                        if "<think".startswith(low[-i:]):
                            keep = max(keep, i)
                    if keep:
                        if len(self.buf) > keep:
                            out.append(("text", self.buf[:-keep]))
                        self.buf = self.buf[-keep:]
                        break
                    out.append(("text", self.buf))
                    self.buf = ""
                    break
                matched = None
                for tag in self.OPEN_TAGS:
                    if low.startswith(tag, idx):
                        matched = tag
                        break
                if matched is None:
                    if idx == 0:
                        # Could still be partial "<thinking>" (e.g. "<thinkin").
                        if any(t.startswith(low) for t in self.OPEN_TAGS):
                            break
                        out.append(("text", self.buf[:1]))
                        self.buf = self.buf[1:]
                        continue
                    out.append(("text", self.buf[:idx + 1]))
                    self.buf = self.buf[idx + 1:]
                    continue
                if idx > 0:
                    out.append(("text", self.buf[:idx]))
                self.buf = self.buf[idx + len(matched):]
                self.in_think = True
            else:
                idx_c = -1
                matched_c = None
                for tag in self.CLOSE_TAGS:
                    pos = low.find(tag)
                    if pos != -1 and (idx_c == -1 or pos < idx_c):
                        idx_c = pos
                        matched_c = tag
                if idx_c == -1:
                    keep = 0
                    for tag in self.CLOSE_TAGS:
                        for i in range(1, min(len(self.buf), len(tag) - 1) + 1):
                            if tag.startswith(low[-i:]):
                                keep = max(keep, i)
                    if keep:
                        if len(self.buf) > keep:
                            out.append(("reasoning", self.buf[:-keep]))
                        self.buf = self.buf[-keep:]
                        break
                    out.append(("reasoning", self.buf))
                    self.buf = ""
                    break
                if idx_c > 0:
                    out.append(("reasoning", self.buf[:idx_c]))
                self.buf = self.buf[idx_c + len(matched_c):]
                self.in_think = False
        return [(kind, chunk) for kind, chunk in out if chunk]

    def flush(self):
        if not self.buf:
            return []
        res = [("reasoning" if self.in_think else "text", self.buf)]
        self.buf = ""
        self.in_think = False
        return res


def _strip_spans(text, spans):
    """Remove every [start, end) span, then collapse the leftover blanks."""
    if not spans:
        return text
    kept = []
    last = 0
    for start, end in sorted(spans):
        if start < last:
            continue
        kept.append(text[last:start])
        last = end
    kept.append(text[last:])
    return "".join(kept).strip()


def parse_leaked_tool_calls(text):
    """Recover a tool call the model printed instead of emitting.

    Returns (calls, clean_text) with calls in the same shape as
    parse_dsml_tool_calls(), or (None, text) when nothing was recognised.
    """
    if not text or "<" not in text:
        return None, text
    # Fold the full-width spelling first so both shapes go through one walk.
    original = text
    text = app._normalize_dsml_bars(text)
    found = []
    for m in app.LEAK_PARAM_RE.finditer(text):
        attr = app.LEAK_NAME_ATTR_RE.search(m.group("attrs") or "")
        if not attr or not attr.group(1):
            continue
        found.append((m.start(), attr.group(1), _dsml_param_value(m.group("attrs"), m.group("value")), m.span()))
    if not found:
        return None, original
    tags = list(app.LEAK_TAG_RE.finditer(text))
    calls = []
    for start, pname, value, span in found:
        owner = None
        for tag in tags:
            if tag.start() >= start:
                break
            if tag.group(0).lstrip().startswith("</"):
                continue
            tname = tag.group("name").lower()
            if tname in app.LEAK_WRAPPER_TAGS or tname in app.LEAK_PARAM_TAGS:
                continue
            owner = tag
        name = ""
        if owner is not None:
            attr = app.LEAK_NAME_ATTR_RE.search(owner.group("attrs") or "")
            name = (attr.group(1) if attr else owner.group("name")).strip()
        if not name:
            continue
        key = owner.start() if owner is not None else None
        if calls and calls[-1]["open"] == key:
            calls[-1]["params"][pname] = value
            calls[-1]["spans"].append(span)
        else:
            calls.append({"name": name, "params": {pname: value},
                          "open": key, "spans": [span]})
    if not calls:
        return None, original
    # Everything from the call's opening tag to the last of its parameters is
    # markup rather than prose, so the whole region goes away in one piece.
    regions = []
    for call in calls:
        first = call["open"]
        if first is None:
            first = min(s for s, _e in call["spans"])
        last = max(e for _s, e in call["spans"])
        # Swallow the closing tags that trail the last parameter.
        while True:
            nxt = last
            while nxt < len(text) and text[nxt] in " \t\r\n":
                nxt += 1
            m = app.LEAK_TAG_RE.match(text, nxt)
            if not m or not m.group(0).lstrip().startswith("</"):
                break
            last = m.end()
        regions.append((first, last))
    clean = app._strip_spans(text, regions)
    # Wrappers and stray tags the region walk did not cover (<|DSML| calls>,
    # <think>, ...) are markup too; drop any tag carrying the DSML token.
    leftover = []
    for m in app.LEAK_TAG_RE.finditer(clean):
        if "DSML" in app._normalize_dsml_bars(m.group(0)).upper():
            leftover.append(m.span())
        elif m.group("name").lower() in app.LEAK_WRAPPER_TAGS:
            leftover.append(m.span())
    clean = app._strip_spans(clean, leftover)
    return [{
        "id": app._new_id("call_"),
        "name": call["name"],
        "arguments": json.dumps(call["params"], ensure_ascii=False),
    } for call in calls], clean


def repair_leaked_tool_calls(message):
    """Move a printed call out of `content` and into `tool_calls`.

    Only fires when the message carries no structured call: a real tool_calls
    entry always wins, so a model that emits both is left alone. Returns True
    when the message changed.
    """
    if not isinstance(message, dict):
        return False
    existing = message.get("tool_calls")
    if isinstance(existing, list) and existing:
        return False
    content = message.get("content")
    if not isinstance(content, str) or "<" not in content:
        return False
    calls, clean = app.parse_leaked_tool_calls(content)
    if not calls:
        calls, clean = app.parse_dsml_tool_calls(content)
    if not calls:
        return False
    message["content"] = clean
    message["tool_calls"] = [{
        "id": call["id"],
        "type": "function",
        "function": {"name": call["name"], "arguments": call["arguments"]},
    } for call in calls]
    return True


def could_be_leaked_call(tail):
    """True while `tail` (starting at "<") may still grow into printed markup."""
    # Only the opening tag up to its closing '>' (or 128 chars if unclosed) can
    # match; slicing before normalizing/lowercasing avoids O(N^2) work on large holds.
    gt = tail.find(">")
    head = tail[:gt + 1] if gt != -1 else tail[:128]
    low = app._normalize_dsml_bars(head).lower()
    m = app.LEAK_TAG_RE.match(low)
    if m and any(m.group(0).startswith(p) for p in app.LEAK_TAG_PREFIXES):
        return True
    if len(low) > 96 or ">" in low:
        return False
    return any(p.startswith(low) or low.startswith(p) for p in app.LEAK_TAG_PREFIXES)


def _split_at_call_close(text, start=0):
    """Split `text` after the first complete call-closing tag.

    Returns (prefix, rest), or (None, text) while no call has closed yet.
    Consecutive closing tags belong to the same block and are swallowed
    with it, so a trailing </calls> cannot later leak out as prose.
    """
    for match in app.LEAK_CLOSE_RE.finditer(text, start):
        if match.group("name").lower() not in app.CALL_CLOSE_TAGS:
            continue
        end = match.end()
        while True:
            nxt = end
            while nxt < len(text) and text[nxt] in " \t\r\n":
                nxt += 1
            closing = app.LEAK_CLOSE_RE.match(text, nxt)
            if not closing:
                break
            end = closing.end()
        return text[:end], text[end:]
    return None, text


def _first_call_candidate(text):
    """Index of the first "<" that may still become printed markup."""
    pos = text.find("<")
    while pos != -1:
        if app.could_be_leaked_call(text[pos:]):
            return pos
        pos = text.find("<", pos + 1)
    return None


class LeakedToolCallStreamFilter:
    """Hold back assistant text that may be a printed tool call.

    /v1/chat/completions forwards text the moment it arrives, so a call the
    model printed instead of emitting would already be on the wire before the
    stream ended and anything could parse it. Buffer the text instead: release
    it as soon as it is clearly prose, convert whatever is left at the end.

    feed(text) returns a list of ("text", str) and ("calls", [call, ...]).
    """

    MAX_HOLD = 262144

    def __init__(self):
        self.buf = ""
        self._confirmed = False
        self._close_pos = 0

    def _release_all(self):
        out, self.buf = self.buf, ""
        self._confirmed = False
        self._close_pos = 0
        return [("text", out)] if out else []

    def feed(self, text):
        if not text:
            return []
        self.buf += text
        out = []
        if not self._confirmed:
            idx = app._first_call_candidate(self.buf)
            if idx is None:
                return self._release_all()
            if idx:
                out.append(("text", self.buf[:idx]))
                self.buf = self.buf[idx:]
                self._close_pos = 0
            # Once the opening tag at index 0 is closed with '>', appending more
            # bytes cannot invalidate it as a candidate; skip prefix rescanning.
            if ">" in self.buf:
                self._confirmed = True
        if len(self.buf) > self.MAX_HOLD:
            out.extend(self._release_all())
            return out
        prefix, rest = app._split_at_call_close(self.buf, self._close_pos)
        if prefix is None:
            # Keep any trailing unclosed '<' inside the next scan window so a
            # closing tag of arbitrary length split across chunks is never missed.
            last_lt = self.buf.rfind("<", self._close_pos)
            if last_lt != -1 and ">" not in self.buf[last_lt:]:
                self._close_pos = last_lt
            else:
                self._close_pos = len(self.buf)
            return out
        calls, clean = app.parse_leaked_tool_calls(prefix)
        if not calls:
            calls, clean = app.parse_dsml_tool_calls(prefix)
        if not calls:
            return out
        self.buf = rest
        self._confirmed = False
        self._close_pos = 0
        out.append(("calls", calls))
        if clean:
            out.append(("text", clean))
        # Prose after the call can go out at once; only text that may still
        # grow into another call stays buffered.
        idx = app._first_call_candidate(self.buf)
        if idx is None:
            out.extend(self._release_all())
        elif idx:
            out.append(("text", self.buf[:idx]))
            self.buf = self.buf[idx:]
        if self.buf and ">" in self.buf:
            self._confirmed = True
        return out

    def flush(self):
        if not self.buf:
            return []
        buf, self.buf = self.buf, ""
        self._confirmed = False
        self._close_pos = 0
        calls, clean = app.parse_leaked_tool_calls(buf)
        if not calls:
            calls, clean = app.parse_dsml_tool_calls(buf)
        if not calls:
            return [("text", buf)]
        out = []
        if clean:
            out.append(("text", clean))
        out.append(("calls", calls))
        return out


def chat_chunk(model, delta, finish=None, chunk_id=None):
    """One Chat Completions streaming chunk."""
    if not chunk_id:
        chunk_id = f"chatcmpl-wb-{uuid.uuid4().hex[:16]}"
    return json.dumps({
        "id": chunk_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }, ensure_ascii=False)


def chat_text_chunk(model, text, chunk_id=None):
    return app.chat_chunk(model, {"content": text}, None, chunk_id)


def chat_tool_call_chunks(model, calls, chunk_id=None):
    """Deltas that hand recovered calls over as structured tool calls."""
    out = []
    for i, call in enumerate(calls):
        out.append(app.chat_chunk(model, {"tool_calls": [{
            "index": i,
            "id": call["id"],
            "type": "function",
            "function": {"name": call["name"], "arguments": call["arguments"]},
        }]}, None, chunk_id))
    return out


def chat_finish_chunk(model, reason, chunk_id=None):
    return app.chat_chunk(model, {}, reason, chunk_id)


def chat_usage_chunk(model, usage, chunk_id="chatcmpl-wb"):
    """The trailing usage frame of an include_usage stream.

    OpenAI puts usage on a final chunk with an empty choices list, after the
    finish chunk and before [DONE]. Strict downstream parsers (clients that
    validate the chunk contract, gateways that bill from the stream) ignore a
    usage block riding on a choice-bearing chunk, so the block is hoisted out
    of the upstream frame and re-emitted here in that shape.

    The spec allows ``choices: []`` there, but not every strict client accepts
    it: Google Antigravity aborts the whole turn with "no choices in chunk".
    A choice with an empty delta carries the same information and is accepted
    by both kinds of parser — the usage block still rides along unmodified.
    """
    app.normalize_usage_cache_aliases(usage)
    return json.dumps({
        "id": chunk_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": None}],
        "usage": usage,
    }, ensure_ascii=False)


def chat_stream_error_frame(message, code="upstream_stream_error"):
    """A terminal SSE error frame for a chat stream that died mid-body.

    `data: [DONE]` means the turn finished normally. Sending it after an
    upstream read error hid the failure from every client that treats it as
    the end of the answer (issue #549); send an error object instead and
    close the connection.
    """
    error_type = "invalid_request_error" if app._sse_error_status(code) == 400 else "upstream_error"
    payload = {"error": {"message": str(message), "type": error_type,
                         "param": None, "code": code}}
    return ("data: " + json.dumps(payload, ensure_ascii=False) + "\n\n").encode("utf-8")


def responses_stream_error_frame(message, code="upstream_stream_error"):
    """The Responses-API spelling of the same terminal error event."""
    payload = {"type": "error", "code": code, "message": str(message),
               "param": None, "sequence_number": 0}
    return ("event: error\ndata: " + json.dumps(payload, ensure_ascii=False)
            + "\n\n").encode("utf-8")


def translate_max_completion_tokens(obj):
    alias = obj.pop("max_completion_tokens", None)
    if alias is None:
        return
    if "max_tokens" in obj:
        return
    try:
        val = int(alias)
        if val > 0:
            obj["max_tokens"] = val
    except (TypeError, ValueError):
        pass
