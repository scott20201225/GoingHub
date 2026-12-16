package main

import (
	"encoding/json"
	"errors"
	"os"
	"reflect"
	"strings"
	"testing"
	"testing/iotest"
)

func msgTestInput(id, finish string, deltas ...string) string {
	var b strings.Builder
	b.WriteString(": pre-comment\r\n\r\n")
	for _, d := range deltas {
		b.WriteString(`data: {"id":"` + id + `","model":"private-sg","choices":[{"index":0,"delta":` + d + `}]}` + "\r\n\r\n")
	}
	b.WriteString(`data: {"choices":[{"index":0,"delta":{},"finish_reason":"` + finish + `"}],"usage":{"prompt_tokens":20,"completion_tokens":7,"total_tokens":27,"credit":0.0123,"prompt_tokens_details":{"cached_tokens":6},"completion_tokens_details":{"reasoning_tokens":3}}}` + "\r\n\r\ndata: [DONE]\r\n\r\n")
	return b.String()
}

func msgTestEvents(t *testing.T, raw string) []msgObject {
	t.Helper()
	var events []msgObject
	if !strings.HasSuffix(raw, "\n\n") {
		t.Fatalf("incomplete SSE %q", raw)
	}
	for _, frame := range strings.Split(strings.TrimSuffix(raw, "\n\n"), "\n\n") {
		name, line, ok := strings.Cut(frame, "\n")
		var data msgObject
		if !ok || !strings.HasPrefix(name, "event: ") || !strings.HasPrefix(line, "data: ") || json.Unmarshal([]byte(line[6:]), &data) != nil || data["type"] != name[7:] {
			t.Fatalf("bad SSE %q", frame)
		}
		events = append(events, msgObject{"event": name[7:], "data": data})
	}
	return events
}

func msgTestRun(t *testing.T, stream bool, input string) any {
	t.Helper()
	plan := nativePlan{RouteKind: "messages", Stream: stream, Model: "internal", EchoModel: "deepseek-v4.1-flash"}
	var events []msgObject
	r, err := translateMessages(plan, iotest.OneByteReader(strings.NewReader(input)), func(b []byte) error {
		if !stream {
			t.Fatal("nonstream emitted before commit")
		}
		frames := msgTestEvents(t, string(b))
		for _, e := range frames {
			if e["event"] == "message_delta" || e["event"] == "message_stop" {
				t.Fatal("terminal event emitted before commit")
			}
		}
		events = append(events, frames...)
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	if r.Usage["credit"] != 0.0123 || chatMap(r.Usage["completion_tokens_details"])["reasoning_tokens"] != float64(3) || r.Usage["prompt_tokens"] != float64(20) {
		t.Fatalf("lost raw usage %#v", r.Usage)
	}
	if !stream {
		var out msgObject
		if r.ContentType != "application/json; charset=utf-8" || json.Unmarshal(r.Final, &out) != nil {
			t.Fatalf("bad JSON response %s", r.Final)
		}
		return out
	}
	end := msgTestEvents(t, string(r.Final))
	if r.ContentType != "text/event-stream; charset=utf-8" || len(end) != 2 || end[0]["event"] != "message_delta" || end[1]["event"] != "message_stop" {
		t.Fatalf("bad terminal events %s", r.Final)
	}
	return append(events, end...)
}

func TestMessagesGolden(t *testing.T) {
	raw, err := os.ReadFile("../../../tests/hybrid/fixtures/golden_bodies.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixtures map[string]json.RawMessage
	if err = json.Unmarshal(raw, &fixtures); err != nil {
		t.Fatal(err)
	}
	cases := map[string]string{
		"messages_nonstream_reasoning": msgTestInput("up-8", "stop", `{"role":"assistant","reasoning_content":"step-1 think "}`, `{"content":"final answer."}`),
		"messages_stream_tools": msgTestInput("up-9", "tool_calls", `{}`, `{"role":"assistant","content":"你好世界😀 "}`,
			`{"tool_calls":[{"index":0,"id":"call_mock_0","function":{"name":"get_weather","arguments":"{\"ci"}}]}`,
			`{"tool_calls":[{"index":1,"id":"call_mock_1","function":{"name":"get_time","arguments":"{\"tz\""}}]}`,
			`{"tool_calls":[{"index":0,"function":{"arguments":"ty\":\"上海\"}"}}]}`,
			`{"tool_calls":[{"index":1,"function":{"arguments":":\"Asia/Shanghai\"}"}}]}`),
	}
	for name, input := range cases {
		t.Run(name, func(t *testing.T) {
			got, _ := json.Marshal(msgTestRun(t, name == "messages_stream_tools", input))
			want := strings.ReplaceAll(string(fixtures[name]), "<msg_0>", "msg_up")
			want = strings.ReplaceAll(want, `"$usage"`, `{"input_tokens":14,"output_tokens":7,"cache_creation_input_tokens":0,"cache_read_input_tokens":6}`)
			var a, b any
			if json.Unmarshal(got, &a) != nil || json.Unmarshal([]byte(want), &b) != nil || !reflect.DeepEqual(a, b) {
				t.Fatalf("got %s\nwant %s", got, want)
			}
		})
	}
}

func TestMessagesThinkingStream(t *testing.T) {
	events := msgTestRun(t, true, msgTestInput("msg_x", "length", `{"reasoning_content":"a"}`, `{"reasoning_content":"b","content":"c"}`)).([]msgObject)
	var names []string
	for _, e := range events {
		names = append(names, chatString(e["event"]))
	}
	if strings.Join(names, " ") != "message_start content_block_start content_block_delta content_block_delta content_block_stop content_block_start content_block_delta content_block_stop message_delta message_stop" {
		t.Fatal(names)
	}
	for i, want := range map[int]string{2: "a", 3: "b", 6: "c"} {
		data := chatMap(events[i]["data"])
		key, index := "thinking", 0
		if i == 6 {
			key, index = "text", 1
		}
		d := chatMap(data["delta"])
		if d[key] != want || d["type"] != key+"_delta" || data["index"] != float64(index) {
			t.Fatal(data)
		}
	}
	if chatMap(chatMap(events[8]["data"])["delta"])["stop_reason"] != "max_tokens" {
		t.Fatal(events[8])
	}
}

func TestMessagesAggregateTools(t *testing.T) {
	result := msgTestRun(t, false, msgTestInput("msg_x", "stop",
		`{"tool_calls":[{"index":3,"id":"b","function":{"name":"list","arguments":"[1]"}},{"index":0,"function":{"name":"get_","arguments":"{\"x\":"}}]}`,
		`{"tool_calls":[{"index":0,"id":"a","function":{"name":"city","arguments":"2}"}},{"index":1,"function":{}}]}`)).(msgObject)
	raw, _ := json.Marshal(result["content"])
	if result["id"] != "msg_x" || result["stop_reason"] != "tool_use" || string(raw) != `[{"id":"a","input":{"x":2},"name":"get_city","type":"tool_use"},{"id":"b","input":{"value":[1]},"name":"list","type":"tool_use"}]` {
		t.Fatal(result)
	}
	partial := `{"tool_calls":[{"index":0,"function":{"name":"f","arguments":"{"}}]}`
	limited := msgTestRun(t, false, msgTestInput("x", "length", partial)).(msgObject)
	if len(chatList(limited["content"])) != 0 || limited["stop_reason"] != "max_tokens" {
		t.Fatal(limited)
	}
}

func TestMessagesFailure(t *testing.T) {
	input := msgTestInput("x", "stop", `{"content":"x"}`)
	for _, stream := range []bool{false, true} {
		for _, suffix := range []string{"", "data: {\"error\":{\"message\":\"fail\",\"code\":500}}\n\ndata: [DONE]\n\n"} {
			src := strings.Split(input, "data: [DONE]")[0] + suffix
			result, err := translateMessages(nativePlan{Stream: stream}, strings.NewReader(src), func(b []byte) error {
				if !stream || strings.Contains(string(b), "event: message_") && !strings.Contains(string(b), "event: message_start") {
					t.Fatal(string(b))
				}
				return nil
			})
			if err == nil || len(result.Final) != 0 {
				t.Fatalf("accepted failed stream %v %s", err, result.Final)
			}
		}
	}
	failed := errors.New("closed")
	calls := 0
	result, err := translateMessages(nativePlan{Stream: true}, strings.NewReader(input), func([]byte) error { calls++; return failed })
	if !errors.Is(err, failed) || calls != 1 || len(result.Final) != 0 {
		t.Fatalf("write failure %v %d", err, calls)
	}
}

func TestMessagesUsageAliases(t *testing.T) {
	raw := msgObject{"prompt_tokens": "8", "prompt_cache_write_tokens": 3.0, "cached_tokens": 6.0, "service_tier": "priority"}
	u := msgUsage(raw)
	if u["input_tokens"] != 0 || u["cache_read_input_tokens"] != 6 || u["cache_creation_input_tokens"] != 3 || u["service_tier"] != "priority" {
		t.Fatal(u)
	}
	raw["prompt_cache_hit_tokens"] = 0.0
	if u := msgUsage(raw); u["cache_read_input_tokens"] != 6 || u["input_tokens"] != 0 {
		t.Fatal(u)
	}
	raw["cached_tokens"] = 0.0
	if msgUsage(raw)["input_tokens"] != 5 {
		t.Fatal(msgUsage(raw))
	}
}

func TestMessagesMissingUsage(t *testing.T) {
	input := "data: " + `{"choices":[{"delta":{"reasoning_content":"abcd","content":"hello"},"finish_reason":"content_filter"}]}` + "\n\ndata: [DONE]\n\n"
	result, err := translateMessages(nativePlan{Model: "public"}, strings.NewReader(input), nil)
	var out msgObject
	if err != nil || json.Unmarshal(result.Final, &out) != nil || out["model"] != "public" || out["stop_reason"] != "refusal" || chatMap(out["usage"])["output_tokens"] != float64(2) || chatMap(result.Usage["completion_tokens_details"])["reasoning_tokens"] != float64(1) {
		t.Fatalf("fallback %v %s %#v", err, result.Final, result.Usage)
	}
}

func TestMessagesSeparateUsage(t *testing.T) {
	input := "data: " + `{"id":"abc","choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}]}` + "\n\ndata: " + `{"choices":[],"usage":{"prompt_tokens":11,"completion_tokens":2,"total_tokens":13,"prompt_cache_hit_tokens":3,"prompt_cache_write_tokens":1}}` + "\n\ndata: [DONE]\n\n"
	result, err := translateMessages(nativePlan{Stream: true}, strings.NewReader(input), func([]byte) error { return nil })
	if err != nil {
		t.Fatal(err)
	}
	end := msgTestEvents(t, string(result.Final))
	usage := chatMap(chatMap(end[0]["data"])["usage"])
	if usage["input_tokens"] != float64(7) || usage["output_tokens"] != float64(2) || usage["cache_read_input_tokens"] != float64(3) || usage["cache_creation_input_tokens"] != float64(1) || result.Usage["total_tokens"] != float64(13) {
		t.Fatal(result, usage)
	}
}

func TestMessagesPrintedToolAndTruncatedArguments(t *testing.T) {
	raw, _ := json.Marshal(msgObject{"content": printedWeather, "reasoning_content": "check"})
	body := chatMap(msgTestRun(t, false, msgTestInput("id", "stop", string(raw))))
	content := chatList(body["content"])
	if body["stop_reason"] != "tool_use" || len(content) != 2 || chatMap(content[0])["type"] != "thinking" {
		t.Fatal(body)
	}
	tool := chatMap(content[1])
	if tool["name"] != "weather" || chatMap(tool["input"])["city"] != "上海" {
		t.Fatal(tool)
	}
	body = chatMap(msgTestRun(t, false, msgTestInput("id", "length",
		`{"tool_calls":[{"index":0,"id":"bad","function":{"name":"unfinished","arguments":"{"}},{"index":1,"id":"ok","function":{"name":"complete","arguments":"{}"}}]}`)))
	content = chatList(body["content"])
	if body["stop_reason"] != "max_tokens" || len(content) != 1 || chatMap(content[0])["id"] != "ok" {
		t.Fatal(body)
	}
}
