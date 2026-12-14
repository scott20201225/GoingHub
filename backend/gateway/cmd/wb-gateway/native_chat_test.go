package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"os"
	"reflect"
	"strings"
	"testing"
	"testing/iotest"
)

func chatTestSSE(id, finish string, deltas ...string) string {
	var b strings.Builder
	b.WriteString(": heartbeat\r\n\r\n")
	for _, d := range deltas {
		b.WriteString(`data: {"id":"` + id + `","object":"chat.completion.chunk","model":"upstream-sg","choices":[{"index":0,"delta":` + d + `}]}` + "\r\n\r\n")
	}
	b.WriteString(`data: {"choices":[{"index":0,"delta":{},"finish_reason":"` + finish + `"}],"usage":{"prompt_tokens":30,"completion_tokens":5,"total_tokens":35,"credit":0.004,"prompt_tokens_details":{"cached_tokens":8},"completion_tokens_details":{"reasoning_tokens":2},"cached_tokens":0}}` + "\r\n\r\ndata: [DONE]\r\n\r\n")
	return b.String()
}

func chatTestObject(t *testing.T, b []byte) map[string]any {
	t.Helper()
	var obj map[string]any
	if err := json.Unmarshal(b, &obj); err != nil {
		t.Fatal(err)
	}
	return obj
}

func TestNativeChatGolden(t *testing.T) {
	data, err := os.ReadFile("../../../tests/hybrid/fixtures/golden_bodies.json")
	if err != nil {
		t.Fatal(err)
	}
	expected := chatTestObject(t, data)
	tools := []string{
		`{}`, `{"role":"assistant","content":"你好世界😀 "}`,
		`{"tool_calls":[{"index":0,"id":"call_mock_0","type":"function","function":{"name":"get_weather","arguments":"{\"ci"}}]}`,
		`{"tool_calls":[{"index":1,"id":"call_mock_1","type":"function","function":{"name":"get_time","arguments":"{\"tz\""}}]}`,
		`{"tool_calls":[{"index":0,"function":{"arguments":"ty\":\"上海\"}"}}]}`,
		`{"tool_calls":[{"index":1,"function":{"arguments":":\"Asia/Shanghai\"}"}}]}`,
	}
	wantUsage := chatTestObject(t, []byte(`{"prompt_tokens":30,"completion_tokens":5,"total_tokens":35,"credit":0.004,"prompt_tokens_details":{"cached_tokens":8},"completion_tokens_details":{"reasoning_tokens":2},"cached_tokens":8,"cache_read_input_tokens":8,"prompt_cache_hit_tokens":8}`))
	for _, tc := range []struct {
		name   string
		stream bool
		input  string
	}{
		{"chat_nonstream_short", false, chatTestSSE("up-1", "stop", `{"role":"assistant","content":"hello-nonstream"}`)},
		{"chat_stream_short", true, chatTestSSE("up-2", "stop", `{"role":"assistant","content":"hello-stream"}`)},
		{"chat_stream_tools_utf8_crlf", true, chatTestSSE("up-3", "tool_calls", tools...)},
		{"chat_nonstream_tools_utf8_crlf", false, chatTestSSE("up-4", "tool_calls", tools...)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := nativePlan{RouteKind: "chat", Model: "internal", EchoModel: "deepseek-v4.1-flash", Stream: tc.stream}
			var live bytes.Buffer
			res, err := translateNative(p, iotest.OneByteReader(strings.NewReader(tc.input)), func(b []byte) error {
				if !tc.stream || !bytes.HasSuffix(b, []byte("\n\n")) || bytes.Contains(b, []byte("[DONE]")) {
					t.Fatalf("unexpected live bytes %s", b)
				}
				live.Write(b)
				return nil
			})
			if err != nil || !reflect.DeepEqual(res.Usage, wantUsage) {
				t.Fatalf("usage %v err %v", res.Usage, err)
			}
			var id string
			normalize := func(obj map[string]any) {
				for _, k := range []string{"created", "elapsed_ms", "first_chunk_at"} {
					if _, ok := obj[k].(float64); ok {
						obj[k] = "<TS>"
					}
				}
				if tc.stream {
					if id == "" {
						id = chatString(obj["id"])
					}
					if !strings.HasPrefix(id, "chatcmpl-wb-") || obj["id"] != id {
						t.Fatalf("inconsistent id %v", obj)
					}
					obj["id"] = "<chatcmpl_0>"
				}
				if u, ok := obj["usage"]; ok {
					if !reflect.DeepEqual(u, wantUsage) {
						t.Fatalf("wrong usage %v", u)
					}
					obj["usage"] = "$usage"
				}
			}
			var got any
			if tc.stream {
				if !strings.HasPrefix(res.ContentType, "text/event-stream") || bytes.Count(res.Final, []byte("\n\n")) != 3 || !bytes.HasSuffix(res.Final, []byte("data: [DONE]\n\n")) {
					t.Fatalf("terminal frames %s", res.Final)
				}
				var events []any
				for _, frame := range strings.Split(strings.TrimSuffix(live.String()+string(res.Final), "\n\n"), "\n\n") {
					payload, ok := strings.CutPrefix(frame, "data: ")
					if !ok {
						t.Fatalf("bad frame %q", frame)
					}
					event := map[string]any{"event": "message"}
					if payload == "[DONE]" {
						event["done"] = true
					} else {
						obj := chatTestObject(t, []byte(payload))
						normalize(obj)
						event["data"] = obj
					}
					events = append(events, event)
				}
				got = events
			} else {
				if !strings.HasPrefix(res.ContentType, "application/json") {
					t.Fatal(res.ContentType)
				}
				obj := chatTestObject(t, res.Final)
				normalize(obj)
				got = obj
			}
			if !reflect.DeepEqual(got, expected[tc.name]) {
				t.Fatalf("got %#v\nwant %#v", got, expected[tc.name])
			}
		})
	}
}

func TestNativeChatReasoning(t *testing.T) {
	input := chatTestSSE("up", "stop", `{"reasoning_content":"think","role":"assistant","extra_fields":{},"refusal":null}`, `{"reasoning_content":"!","content":"ok","function_call":{"name":"","arguments":""},"tool_calls":[]}`)
	p := nativePlan{RouteKind: "chat", Model: "echo", Stream: true, Plan: map[string]any{"include_usage": false}}
	var live bytes.Buffer
	res, err := translateNative(p, strings.NewReader(input), func(b []byte) error { live.Write(b); return nil })
	if err != nil || res.Usage["total_tokens"] != float64(35) || bytes.Contains(res.Final, []byte("usage")) || bytes.Count(res.Final, []byte("\n\n")) != 2 {
		t.Fatalf("%s %v", res.Final, err)
	}
	if bytes.Count(live.Bytes(), []byte("reasoning_content")) != 2 || !strings.Contains(live.String(), `"content":"ok"`) {
		t.Fatal(live.String())
	}
	for _, bad := range []string{"usage", "extra_fields", "refusal", "function_call", "tool_calls", "upstream-sg"} {
		if strings.Contains(live.String(), bad) {
			t.Fatal(live.String())
		}
	}
	p.Stream = false
	res, err = translateNative(p, strings.NewReader(input), nil)
	if err != nil {
		t.Fatal(err)
	}
	body := chatTestObject(t, res.Final)
	choice := chatMap(chatList(body["choices"])[0])
	msg := chatMap(choice["message"])
	if body["model"] != "echo" || msg["content"] != "ok" || msg["reasoning_content"] != "think!" || choice["finish_reason"] != "stop" || msg["tool_calls"] != nil {
		t.Fatal(body)
	}
}

func TestNativeChatToolFragments(t *testing.T) {
	input := chatTestSSE("up", "length",
		`{"tool_calls":[{"index":2,"function":{"name":"fi","arguments":"{"}},{"index":0,"function":{"name":"bad","arguments":"{"}}]}`,
		`{"tool_calls":[{"index":2,"id":"late","function":{"name":"nd","arguments":"}"}}]}`)
	res, err := translateNative(nativePlan{RouteKind: "chat"}, strings.NewReader(input), nil)
	if err != nil {
		t.Fatal(err)
	}
	choice := chatMap(chatList(chatTestObject(t, res.Final)["choices"])[0])
	calls := chatList(chatMap(choice["message"])["tool_calls"])
	if choice["finish_reason"] != "length" || len(calls) != 1 || chatMap(calls[0])["id"] != "late" || chatMap(chatMap(calls[0])["function"])["name"] != "find" {
		t.Fatal(choice)
	}
}

func TestReadChatSSE(t *testing.T) {
	input := ": ping\n\nevent: message\ndata: {\"choices\":\ndata: [{\"delta\":{\"content\":\"" + strings.Repeat("好", 30000) + "\"}}]}\n\n" +
		`data: {"choices":[],"usage":{"total_tokens":42}}` + "\n\n" + `data: {"usage":{"total_tokens":3}}` + "\n\ndata: [DONE]\n\n"
	count := 0
	usage, err := readChatSSE(strings.NewReader(input), func(m map[string]any) error { count++; return nil })
	if err != nil || count != 3 || usage["total_tokens"] != float64(42) {
		t.Fatalf("%d %v %v", count, usage, err)
	}
}

func TestNativeChatFailures(t *testing.T) {
	partial := strings.Split(chatTestSSE("up", "stop", `{"content":"part"}`), "data: [DONE]")[0]
	for _, suffix := range []string{"", "data: {", "event: error\ndata: {}\n\n", "data: null\n\n", "data: {broken}\n\n", `data: {"error":{"message":"private"}}` + "\n\n", `data: {"code":11103}` + "\n\n", `data: {"choices":[{"finish_reason":"error"}]}` + "\n\n"} {
		for _, stream := range []bool{false, true} {
			input := partial + suffix
			if suffix != "" {
				input += "data: [DONE]\n\n"
			}
			res, err := translateNative(nativePlan{RouteKind: "chat", Stream: stream}, strings.NewReader(input), func([]byte) error { return nil })
			if err == nil || strings.Contains(err.Error(), "private") || len(res.Final) != 0 || res.Usage["total_tokens"] != float64(35) {
				t.Fatalf("suffix %q err %v result %v", suffix, err, res)
			}
		}
	}
	sentinel := errors.New("cancelled")
	res, err := translateNative(nativePlan{RouteKind: "chat", Stream: true}, strings.NewReader(partial), func([]byte) error { return sentinel })
	if !errors.Is(err, sentinel) || len(res.Final) != 0 {
		t.Fatal(err)
	}
	_, err = readChatSSE(io.MultiReader(strings.NewReader(partial), iotest.ErrReader(sentinel)), func(map[string]any) error { return nil })
	if !errors.Is(err, sentinel) {
		t.Fatal(err)
	}
	if _, err := translateNative(nativePlan{RouteKind: "unknown"}, nil, nil); err == nil {
		t.Fatal("unknown route accepted")
	}
}

func TestNativeChatMissingUsage(t *testing.T) {
	input := `data: {"choices":[{"delta":{"reasoning_content":"思考","content":"abcdefgh"},"finish_reason":"stop"}]}` + "\n\ndata: [DONE]\n\n"
	for _, stream := range []bool{false, true} {
		res, err := translateNative(nativePlan{RouteKind: "chat", Stream: stream}, strings.NewReader(input), func([]byte) error { return nil })
		if err != nil {
			t.Fatal(err)
		}
		reasoning := chatMap(res.Usage["completion_tokens_details"])["reasoning_tokens"]
		if stream {
			if bytes.Contains(res.Final, []byte("usage")) || reasoning != float64(0) || res.Usage["completion_tokens"] != float64(4) {
				t.Fatal(res)
			}
		} else if !reflect.DeepEqual(chatTestObject(t, res.Final)["usage"], res.Usage) || reasoning != float64(3) || res.Usage["completion_tokens"] != float64(5) {
			t.Fatal(res)
		}
	}
}

func TestNativeChatUsageOnlyTail(t *testing.T) {
	input := `data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}

data: {"choices":[],"usage":{"total_tokens":10,"cached_tokens":0,"input_tokens_details":{"cached_tokens":"3"}}}

data: [DONE]

`
	var live bytes.Buffer
	res, err := translateNative(nativePlan{RouteKind: "chat", Stream: true, Plan: map[string]any{"include_usage": true}}, strings.NewReader(input), func(b []byte) error { live.Write(b); return nil })
	if err != nil || bytes.Count(live.Bytes(), []byte("\n\n")) != 1 || bytes.Count(res.Final, []byte(`"usage":`)) != 1 || res.Usage["cache_read_input_tokens"] != float64(3) {
		t.Fatalf("%v %s %s", err, live.String(), res.Final)
	}
}

func TestNativeToolErrorUsage(t *testing.T) {
	// A named error can carry the only usage report. Preserve it for finish,
	// without exposing an orphaned tool as a completed result.
	const input = `data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"lookup","arguments":"{"}}]}}]}

event: error
data: {"message":"private failure","usage":{"total_tokens":17,"credit":0.005}}

data: [DONE]

`
	for _, route := range []string{"chat", "responses", "messages"} {
		t.Run(route, func(t *testing.T) {
			for _, stream := range []bool{false, true} {
				var live bytes.Buffer
				result, err := translateNative(nativePlan{RouteKind: route, Stream: stream}, strings.NewReader(input), func(frame []byte) error {
					live.Write(frame)
					return nil
				})
				if err == nil || len(result.Final) != 0 || strings.Contains(err.Error(), "private") {
					t.Fatalf("stream=%v error=%v final=%s", stream, err, result.Final)
				}
				if result.Usage["total_tokens"] != float64(17) || result.Usage["credit"] != 0.005 {
					t.Errorf("stream=%v missing error usage: %v", stream, result.Usage)
				}
				if stream != strings.Contains(live.String(), "call_1") {
					t.Fatalf("stream=%v live=%s", stream, live.String())
				}
				for _, bad := range []string{"private", "[DONE]", "response.completed", "response.output_item.done", "message_stop", "message_delta"} {
					if strings.Contains(live.String(), bad) {
						t.Fatalf("unexpected %s: %s", bad, live.String())
					}
				}
			}
		})
	}
}

const printedWeather = `<｜｜DSML｜｜ calls><｜｜DSML｜｜ invoke name="weather"><｜｜DSML｜｜ parameter name="city" string="true"> 上海 </｜｜DSML｜｜ parameter></｜｜DSML｜｜ invoke></｜｜DSML｜｜ calls>`

func TestNativeChatPrintedCalls(t *testing.T) {
	for _, block := range []string{printedWeather, strings.ReplaceAll(printedWeather, "｜｜", "|"),
		`<run_code><parameter name="city">上海</｜｜DSML｜｜ parameter></run_code></invoke></｜｜DSML｜｜ calls>`} {
		name := "weather"
		if strings.HasPrefix(block, "<run_code>") {
			name = "run_code"
		}
		var parts []responseObject
		for _, c := range "start " + block + " end" {
			parts = append(parts, responseObject{"content": string(c)})
		}
		for _, stream := range []bool{false, true} {
			var text string
			var calls []any
			var finish string
			res, err := translateNative(nativePlan{RouteKind: "chat", Stream: stream}, strings.NewReader(responseTestInput("stop", parts...)), func(frame []byte) error {
				if !stream {
					t.Fatal("premature nonstream output")
				}
				chunk := chatTestObject(t, bytes.TrimPrefix(frame, []byte("data: ")))
				d := chatMap(chatMap(chatList(chunk["choices"])[0])["delta"])
				text += chatString(d["content"])
				calls = append(calls, chatList(d["tool_calls"])...)
				return nil
			})
			if err != nil {
				t.Fatal(err)
			}
			if stream {
				line, _, _ := bytes.Cut(res.Final, []byte("\n"))
				chunk := chatTestObject(t, bytes.TrimPrefix(line, []byte("data: ")))
				finish = chatString(chatMap(chatList(chunk["choices"])[0])["finish_reason"])
			} else {
				choice := chatMap(chatList(chatTestObject(t, res.Final)["choices"])[0])
				msg := chatMap(choice["message"])
				text, finish, calls = chatString(msg["content"]), chatString(choice["finish_reason"]), chatList(msg["tool_calls"])
			}
			if text != "start  end" || len(calls) != 1 || finish != "tool_calls" {
				t.Fatalf("stream=%v text=%q calls=%v finish=%s", stream, text, calls, finish)
			}
			tc := chatMap(calls[0])
			fn := chatMap(tc["function"])
			if fn["name"] != name || chatTestObject(t, []byte(chatString(fn["arguments"])))["city"] != "上海" || !strings.HasPrefix(chatString(tc["id"]), "call_") {
				t.Fatal(tc)
			}
		}
	}
}

func TestNativeChatPrintedCallBoundaries(t *testing.T) {
	for _, text := range []string{"1 < 2", "<div>example</div>", "<|other|>", strings.TrimSuffix(printedWeather, "</｜｜DSML｜｜ calls>"),
		strings.Replace(printedWeather, "</｜｜DSML｜｜ parameter>", "", 1)} {
		calls := chatTools{}
		if got := recoverPrintedCalls(text, calls); got != text || len(calls) != 0 {
			t.Fatalf("text=%q calls=%v", got, calls)
		}
	}
	calls := chatTools{0: &chatTool{kind: "function"}}
	if got := recoverPrintedCalls(printedWeather, calls); got != printedWeather || len(calls) != 1 {
		t.Fatal("structured call lost precedence")
	}
}
