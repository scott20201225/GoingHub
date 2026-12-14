"""T028–T030: two-turn tool conversations on disposable loopback gateways."""
from contextlib import closing
import http.client
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

if __package__:
    from .run_matrix import _normalize_value, _parse_sse_events
    from .test_compatibility import AUTH, MODEL, sandbox
else:
    from run_matrix import _normalize_value, _parse_sse_events
    from test_compatibility import AUTH, MODEL, sandbox

PATHS = {"chat": "/v1/chat/completions", "responses": "/v1/responses", "messages": "/v1/messages"}
CALLS = [("call_mock_0", "get_weather", {"city": "上海"}),
         ("call_mock_1", "get_time", {"tz": "Asia/Shanghai"})]
RESULTS = ["sunny 22°C", "14:30 CST"]
FIRST = {"role": "user", "content": "[mock:tools] check weather and local time"}
NEXT = {"role": "user", "content": "[mock:short:text=combined] summarize both results"}


def payload(route, history, stream):
    body = dict(model=MODEL, stream=stream)
    tools = [dict(name=name, parameters=dict(type="object", properties={k: {"type": "string"} for k in args}))
             for _, name, args in CALLS]
    if route == "chat":
        return dict(body, messages=history, tools=[dict(type="function", function=t) for t in tools])
    if route == "responses":
        return dict(body, input=history, tools=[dict(t, type="function") for t in tools])
    return dict(body, messages=history, max_tokens=256,
                tools=[dict(name=t["name"], input_schema=t["parameters"]) for t in tools])


def post(gw, route, body):
    with closing(http.client.HTTPConnection(gw.host, gw.port, timeout=12)) as conn:
        conn.request("POST", PATHS[route], json.dumps(body).encode(),
                     {"Content-Type": "application/json", **AUTH})
        with conn.getresponse() as response:
            raw = response.read()
            mime = response.headers.get_content_type()
            if response.status != 200:
                raise AssertionError((response.status, raw))
            if body["stream"]:
                if mime != "text/event-stream":
                    raise AssertionError(mime)
                return _parse_sse_events(raw)
            if mime != "application/json":
                raise AssertionError(mime)
            return json.loads(raw)


def chat_message(events):
    calls = {}
    text = []
    for event in events:
        if event.get("done"):
            continue
        for choice in event["data"]["choices"]:
            delta = choice["delta"]
            text.append(delta.get("content", ""))
            for part in delta.get("tool_calls", []):
                tool = calls.setdefault(part["index"], dict(type="function", function=dict(name="", arguments="")))
                if part.get("id"):
                    tool["id"] = part["id"]
                for key in ("name", "arguments"):
                    tool["function"][key] += part["function"].get(key, "")
    return dict(role="assistant", content="".join(text), tool_calls=list(calls.values()))


def message_blocks(events):
    blocks, fragments = {}, {}
    for event in events:
        data = event["data"]
        idx = data.get("index")
        if event["event"] == "content_block_start":
            blocks[idx] = dict(data["content_block"])
        elif event["event"] == "content_block_delta":
            delta = data["delta"]
            if delta["type"] == "text_delta":
                blocks[idx]["text"] += delta["text"]
            elif delta["type"] == "input_json_delta":
                fragments[idx] = fragments.get(idx, "") + delta["partial_json"]
        elif event["event"] == "content_block_stop" and idx in fragments:
            blocks[idx]["input"] = json.loads(fragments.pop(idx))
    if fragments:
        raise AssertionError("unclosed tool block")
    return list(blocks.values())


def chat_calls(message):
    return [(t["id"], t["function"]["name"], json.loads(t["function"]["arguments"]))
            for t in message["tool_calls"]]


def replay(route, first, stream):
    """Reconstruct from each engine's wire IDs, never from normalized placeholders."""
    if route == "chat":
        message = chat_message(first) if stream else first["choices"][0]["message"]
        calls = chat_calls(message)
        outputs = [dict(role="tool", tool_call_id=cid, content=result)
                   for (cid, _, _), result in zip(calls, RESULTS)]
        history = [FIRST, message, *outputs, NEXT]
    elif route == "responses":
        items = (first[-1]["data"]["response"] if stream else first)["output"]
        calls = [(t["call_id"], t["name"], json.loads(t["arguments"]))
                 for t in items if t["type"] == "function_call"]
        outputs = [dict(type="function_call_output", call_id=cid, output=result)
                   for (cid, _, _), result in zip(calls, RESULTS)]
        history = [FIRST, *items, *outputs, NEXT]
    else:
        blocks = message_blocks(first) if stream else first["content"]
        calls = [(t["id"], t["name"], t["input"]) for t in blocks if t["type"] == "tool_use"]
        outputs = [dict(type="tool_result", tool_use_id=cid, content=result)
                   for (cid, _, _), result in zip(calls, RESULTS)]
        history = [FIRST, dict(role="assistant", content=blocks),
                   dict(role="user", content=[*outputs, dict(type="text", text=NEXT["content"])])]
    if calls != CALLS:
        raise AssertionError(calls)
    return history


def normalized(reply):
    # Traverse keys in a consistent order when assigning volatile ID placeholders.
    return _normalize_value(json.loads(json.dumps(reply, sort_keys=True)), {})


class ToolHistory(unittest.TestCase):
    def check_ledger(self, gw, calls, native, outcomes):
        db = Path(gw.usage_dir) / "ledger.sqlite3"
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as cx:
            rows = [json.loads(raw) for raw, in cx.execute("SELECT raw FROM events ORDER BY id")]
            self.assertEqual(cx.execute("SELECT count(*) FROM extra WHERE name IN "
                                        "('hybrid_intent','hybrid_unresolved')").fetchone(), (0,))
        self.assertEqual([r["outcome"] for r in rows], outcomes)
        self.assertEqual(len(calls), len(rows))
        if native:
            self.assertEqual(len({row["request_id"] for row in rows}), len(rows))
        for row, call in zip(rows, calls):
            if native:
                self.assertEqual(row["gateway_event_id"], row["request_id"] + ":0")
            for key in ("model", "account", "prompt_tokens", "completion_tokens",
                        "reasoning_tokens", "cached_tokens", "total_tokens"):
                self.assertEqual(row.get(key, 0), call[key], key)
            self.assertGreater(call["credit"], 0)
            self.assertAlmostEqual(row["credit"], call["credit"], places=12)

    def check_hits(self, before, after, route, count):
        self.assertEqual(before["generation"], after["generation"])
        for bucket, expected in (("native", count), ("delegate", 0), ("rejected", 0)):
            self.assertEqual(after["hits"][bucket][route] - before["hits"][bucket][route], expected)
        self.assertEqual((after["inflight"], after["pending_settlements"], after["unresolved"]), (0, 0, 0))

    def conversations(self, engine):
        observed = {}
        with sandbox(engine, native=list(PATHS)) as (gw, up), gw:
            before = gw.hybrid_status()
            dispatch = up._dispatch_chat
            sent = []

            async def capture(reader, writer, body, *args):
                sent.append(body["messages"])
                await dispatch(reader, writer, body, *args)

            with patch.object(up, "_dispatch_chat", capture):
                for route in PATHS:
                    for stream in (True, False):
                        first = post(gw, route, payload(route, [FIRST], stream))
                        history = replay(route, first, stream)
                        last = post(gw, route, payload(route, history, not stream))
                        messages = sent[-1]
                        assistant, = [m for m in messages if m.get("tool_calls")]
                        self.assertEqual(chat_calls(assistant), CALLS)
                        results = [(m["tool_call_id"], m["content"]) for m in messages if m["role"] == "tool"]
                        self.assertEqual(results, [(call[0], result) for call, result in zip(CALLS, RESULTS)])
                        self.assertIn("combined", json.dumps(last))
                        observed[route, stream] = (normalized(first), normalized(last), messages)
            calls = up.state.snapshot()["calls"]
            self.assertEqual([c["mode"] for c in calls], ["tools", "short"] * 6)
            self.check_ledger(gw, calls, engine == "go", ["completed"] * 12)
            if engine == "go":
                after = gw.hybrid_status()
                for route in PATHS:
                    self.check_hits(before, after, route, 4)
        return observed

    def test_t028_two_turn_parity(self):
        reference = self.conversations("python")
        native = self.conversations("go")
        for case in reference:
            with self.subTest(route=case[0], first_stream=case[1]):
                self.assertEqual(reference[case], native[case])

    def test_multimodal_thinking(self):
        # A synthetic single-pixel PNG. No URL fetch or file upload.
        pixel = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
                 "/x8AAwMCAO+jRZkAAAAASUVORK5CYII=")
        uri = "data:image/png;base64," + pixel
        images = {
            "chat": dict(type="image_url", image_url={"url": uri}),
            "responses": dict(type="input_image", image_url=uri),
            "messages": dict(type="image", source=dict(type="base64", media_type="image/png", data=pixel)),
        }
        reference = {}
        for engine in ("python", "go"):
            with sandbox(engine, native=list(PATHS)) as (gw, up), gw:
                before = gw.hybrid_status()
                dispatch = up._dispatch_chat
                observed = []

                async def capture(reader, writer, body, *args):
                    observed.append(body["messages"])
                    await dispatch(reader, writer, body, *args)

                with patch.object(up, "_dispatch_chat", capture):
                    for route, image in images.items():
                        text = dict(type="input_text" if route == "responses" else "text",
                                    text="[mock:reasoning] describe the pixel")
                        history = [dict(role="user", content=[text, image])]
                        for stream in (False, True):
                            with self.subTest(engine=engine, route=route, stream=stream):
                                reply = post(gw, route, payload(route, history, stream))
                                parts = observed[-1][-1]["content"]
                                self.assertEqual([part["type"] for part in parts], ["text", "image_url"])
                                self.assertEqual(parts[1]["image_url"]["url"], uri)
                                self.assertIn("step-1 think", json.dumps(reply))
                                self.assertIn("final answer.", json.dumps(reply))
                                pair = (normalized(reply), observed[-1])
                                if engine == "python":
                                    reference[route, stream] = pair
                                else:
                                    self.assertEqual(pair, reference[route, stream])
                calls = up.state.snapshot()["calls"]
                self.assertEqual([call["mode"] for call in calls], ["reasoning"] * 6)
                self.check_ledger(gw, calls, engine == "go", ["completed"] * 6)
                if engine == "go":
                    after = gw.hybrid_status()
                    for route in PATHS:
                        self.check_hits(before, after, route, 2)

    def test_t029_t030_truncated_followup(self):
        # Unlike a socket drop before usage, this EOF has authoritative billing.
        # A finish_reason without [DONE] must not publish a successful terminal.
        with sandbox("go", native=list(PATHS)) as (gw, up), gw:
            before = gw.hybrid_status()
            for route in PATHS:
                with self.subTest(route=route):
                    first = post(gw, route, payload(route, [FIRST], False))
                    history = replay(route, first, False)
                    text = "[mock:no_done:text=unfinished] summarize both results"
                    if route == "messages":
                        history[-1]["content"][-1]["text"] = text
                    else:
                        history[-1] = dict(role="user", content=text)
                    frames = post(gw, route, payload(route, history, True))
                    self.assertIn("unfinished", json.dumps(frames))
                    self.assertFalse(any(frame.get("done") for frame in frames))
                    self.assertFalse({"response.completed", "message_stop", "message_delta"} &
                                     {frame["event"] for frame in frames})
                    error = frames[-1]["data"]
                    if route == "chat":
                        self.assertEqual(error["error"]["type"], "upstream_error")
                        self.assertFalse(any(c.get("finish_reason") for frame in frames
                                             for c in frame["data"].get("choices", [])))
                    else:
                        self.assertEqual((frames[-1]["event"], error["type"]), ("error", "error"))
                        if route == "messages":
                            self.assertEqual(error["error"]["type"], "api_error")
                        else:
                            self.assertEqual(error["code"], "server_error")
            after = gw.hybrid_status()
            for route in PATHS:
                self.check_hits(before, after, route, 2)
            calls = up.state.snapshot()["calls"]
            self.assertEqual([c["mode"] for c in calls], ["tools", "no_done"] * len(PATHS))
            self.check_ledger(gw, calls, True, ["completed", "upstream_aborted"] * len(PATHS))


if __name__ == "__main__":
    unittest.main()
