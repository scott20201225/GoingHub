package main

import (
	"bytes"
	"database/sql"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
	"testing/iotest"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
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
	for _, suffix := range []string{
		"",
		"data: {",
		"event: error\ndata: {}\n\n",
		"data: null\n\n",
		"data: {broken}\n\n",
		`data: {"error":{"message":"private"}}` + "\n\n",
		`data: {"code":11103}` + "\n\n",
		`data: {"choices":[{"finish_reason":"error"}]}` + "\n\n",
		`data: {"choices":[{"finish_reason":"abort"}]}` + "\n\n",
		`data: {"choices":[{"finish_reason":"aborted"}]}` + "\n\n",
		`data: {"choices":[{"finish_reason":"ABORT"}]}` + "\n\n",
		`data: {"choices":[{"finish_reason":"network_error"}]}` + "\n\n",
	} {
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
	for _, tc := range []struct {
		raw  string
		want int
	}{
		{`{"prompt_tokens_details":{"cached_tokens":8},"prompt_cache_hit_tokens":9,"completion_tokens_details":{"cached_tokens":0}}`, 8},
		{`{"prompt_cache_hit_tokens":0,"cache_read_input_tokens":"7","cached_tokens":6}`, 7},
		{`{"cached_tokens":0,"input_tokens_details":{"cached_tokens":"3"},"completion_tokens_details":{"cached_tokens":5}}`, 3},
		{`{"cached_tokens":-1,"completion_tokens_details":{"cached_tokens":5}}`, 5},
		{`{"cached_tokens":"NaN","prompt_cache_write_tokens":4}`, 0},
	} {
		u := chatTestObject(t, []byte(tc.raw))
		if msgUsage(u)["cache_read_input_tokens"] != tc.want || chatMap(responseUsage(u)["input_tokens_details"])["cached_tokens"] != float64(tc.want) {
			t.Fatalf("cache alias mismatch for %s", tc.raw)
		}
	}
	partial := map[string]any{"prompt_tokens": 484040.0, "completion_tokens": 2.0, "cached_tokens": 483840.0, "credit": 0.72}
	got := estimateChatUsage(partial, chatTokenEstimate{other: 2}, chatTokenEstimate{})
	if got["total_tokens"] != 484042.0 || chatCachedTokens(got) != 483840 || got["credit"] != 0.72 {
		t.Fatalf("partial usage lost during estimation: %v", got)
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

func TestNativeErrorFinishReasonTrailingUsage(t *testing.T) {
	t.Run("split_trailing_usage", func(t *testing.T) {
		for _, reason := range []string{"abort", "aborted", "error", "network_error"} {
			input := `data: {"choices":[{"index":0,"delta":{"reasoning_content":"think","tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"lookup","arguments":"{"}}]}}]}

data: {"choices":[{"index":0,"delta":{},"finish_reason":"` + reason + `"}]}

data: {"choices":[],"usage":{"prompt_tokens":100,"completion_tokens":20,"total_tokens":120,"credit":0.42}}

data: [DONE]

`
			for _, route := range []string{"chat", "responses", "messages"} {
				for _, stream := range []bool{false, true} {
					name := reason + "/" + route
					if stream {
						name += "/stream"
					} else {
						name += "/nonstream"
					}
					t.Run(name, func(t *testing.T) {
						var live bytes.Buffer
						res, err := translateNative(nativePlan{RouteKind: route, Stream: stream}, strings.NewReader(input), func(frame []byte) error {
							live.Write(frame)
							return nil
						})
						if err == nil || len(res.Final) != 0 {
							t.Fatalf("expected error with empty final: err=%v final=%s", err, res.Final)
						}
						if res.Usage["total_tokens"] != float64(120) || res.Usage["credit"] != 0.42 {
							t.Fatalf("unexpected usage: %v", res.Usage)
						}
						if !stream && live.Len() != 0 {
							t.Fatalf("unexpected live output in nonstream mode: %s", live.String())
						}
						for _, bad := range []string{"[DONE]", `"finish_reason":"abort"`, `"finish_reason":"` + reason + `"`, "response.completed", "message_stop", "message_delta"} {
							if strings.Contains(live.String(), bad) {
								t.Fatalf("unexpected %s in live frames: %s", bad, live.String())
							}
						}
					})
				}
			}
		}
	})

	t.Run("eof_after_abort", func(t *testing.T) {
		noUsage := "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"part\"}}]}\n\n" +
			"data: {\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"abort\"}]}\n\n"
		var live bytes.Buffer
		res, err := translateNative(nativePlan{RouteKind: "chat", Stream: true}, strings.NewReader(noUsage), func(frame []byte) error {
			live.Write(frame)
			return nil
		})
		if err == nil || !strings.Contains(err.Error(), "abort") || len(res.Final) != 0 {
			t.Fatalf("expected abort error without final: err=%v final=%s", err, res.Final)
		}
		if strings.Contains(live.String(), "[DONE]") || strings.Contains(live.String(), `"finish_reason":"abort"`) {
			t.Fatalf("unexpected terminal frame: %s", live.String())
		}

		inlineUsage := "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"part\"}}]}\n\n" +
			"data: {\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"abort\"}],\"usage\":{\"total_tokens\":88,\"credit\":0.15}}\n\n"
		res, err = translateNative(nativePlan{RouteKind: "chat", Stream: false}, strings.NewReader(inlineUsage), nil)
		if err == nil || !strings.Contains(err.Error(), "abort") || len(res.Final) != 0 {
			t.Fatalf("expected abort error without final: err=%v final=%s", err, res.Final)
		}
		if res.Usage["total_tokens"] != float64(88) || res.Usage["credit"] != 0.15 {
			t.Fatalf("lost inline usage on EOF: %v", res.Usage)
		}
	})

	t.Run("bounded_drain", func(t *testing.T) {
		input := strings.Join([]string{
			`data: {"choices":[{"index":0,"delta":{"content":"part"}}]}`,
			`data: {"choices":[{"index":0,"delta":{},"finish_reason":"abort"}]}`,
			`data: {"choices":[{"index":0,"delta":{"content":"ignored-1"}}]}`,
			`data: {"choices":[{"index":0,"delta":{"content":"ignored-2"}}]}`,
			`data: {"choices":[],"usage":{"total_tokens":10}}`,
			`data: {"choices":[],"usage":{"total_tokens":50}}`,
			`data: {"choices":[],"usage":{"total_tokens":999}}`,
			`data: [DONE]`,
		}, "\n\n") + "\n\n"
		consumed := 0
		usage, err := readChatSSE(strings.NewReader(input), func(map[string]any) error {
			consumed++
			return nil
		})
		if err == nil || !strings.Contains(err.Error(), "abort") {
			t.Fatalf("expected abort error, got %v", err)
		}
		if consumed != 1 {
			t.Fatalf("consume called %d times, want 1", consumed)
		}
		if usage["total_tokens"] != float64(50) {
			t.Fatalf("expected bounded drain at 4 frames (total_tokens=50), got %v", usage)
		}
	})

	t.Run("non_error_finish_reasons_succeed", func(t *testing.T) {
		for _, reason := range []string{"stop", "length", "tool_calls", "content_filter"} {
			input := chatTestSSE("up", reason, `{"role":"assistant","content":"ok"}`)
			for _, route := range []string{"chat", "responses", "messages"} {
				for _, stream := range []bool{false, true} {
					res, err := translateNative(nativePlan{RouteKind: route, Stream: stream}, strings.NewReader(input), func([]byte) error { return nil })
					if err != nil || len(res.Final) == 0 || res.Usage["total_tokens"] != float64(35) {
						t.Fatalf("reason=%s route=%s stream=%v failed: err=%v final=%q usage=%v", reason, route, stream, err, res.Final, res.Usage)
					}
				}
			}
		}
	})
}

func TestDeepRequestAbortFinishSettlesWithoutBlocking(t *testing.T) {
	for _, tc := range []struct {
		name   string
		stream bool
		body   string
		first  string
	}{
		{
			name:   "stream",
			stream: true,
			body:   `{"model":"demo","stream":true,"messages":[{"role":"user","content":"hi"}]}`,
			first: "data: {\"choices\":[{\"index\":0,\"delta\":{\"reasoning_content\":\"thinking\"}}]}\n\n" +
				"data: {\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"abort\"}]}\n\n" +
				"data: {\"choices\":[],\"usage\":{\"prompt_tokens\":100,\"completion_tokens\":20,\"total_tokens\":120,\"credit\":0.42}}\n\n" +
				"data: [DONE]\n\n",
		},
		{
			name:   "nonstream",
			stream: false,
			body:   `{"model":"demo","stream":false,"messages":[{"role":"user","content":"hi"}]}`,
			first: "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"partial\"}}]}\n\n" +
				"data: {\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"abort\"}]}\n\n" +
				"data: {\"choices\":[],\"usage\":{\"prompt_tokens\":100,\"completion_tokens\":20,\"total_tokens\":120,\"credit\":0.42}}\n\n" +
				"data: [DONE]\n\n",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var calls atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				n := calls.Add(1)
				w.Header().Set("Content-Type", "text/event-stream")
				if n == 1 {
					io.WriteString(w, tc.first)
					return
				}
				io.WriteString(w, "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"ok\"},\"finish_reason\":\"stop\"}],\"usage\":{\"prompt_tokens\":33046,\"completion_tokens\":2,\"total_tokens\":33048,\"credit\":0.07,\"cached_tokens\":32768,\"completion_tokens_details\":{\"cached_tokens\":0}}}\n\ndata: [DONE]\n\n")
			}))
			defer server.Close()

			g := newGateway(bootstrap{Token: "local", Epoch: "test", Internal: "http://127.0.0.1:1", NativeRoutes: []string{"chat"}})
			defer g.transport.CloseIdleConnections()
			defer g.upstream.CloseIdleConnections()

			dbFile := mediaDB(t)
			g.deep = mediaEngine(t, dbFile, "test")
			g.deep.standalone = true
			file := filepath.Join(t.TempDir(), "settings.json")
			p := &deepPolicy{Settings: file, Default: "cn"}
			p.Digest = saveAuthority(t, file, map[string]int{"limit": 4, "account": 4})
			p.Limit, p.AccountLimit, p.WaitMS = 4, 4, 5000
			p.Keys = []dispatch.Key{{Enabled: true, Secret: "synthetic", ID: "key"}}
			p.Accounts = []dispatch.Account{
				{Enabled: true, UID: "account-1", Realm: "cn", URL: server.URL, Headers: map[string]string{"Authorization": "Bearer mock-1"}},
				{Enabled: true, UID: "account-2", Realm: "cn", URL: server.URL, Headers: map[string]string{"Authorization": "Bearer mock-2"}},
			}
			if !g.deep.install(p) {
				t.Fatal("install")
			}

			req1 := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(tc.body))
			req1.Header.Set("Authorization", "Bearer synthetic")
			rec1 := httptest.NewRecorder()
			g.deepRequest(rec1, req1, "chat")

			if tc.stream {
				got := rec1.Body.String()
				if !strings.Contains(got, `"upstream_error"`) {
					t.Fatalf("missing SSE upstream_error frame: %s", got)
				}
				if strings.Contains(got, "[DONE]") || strings.Contains(got, `"finish_reason":"abort"`) {
					t.Fatalf("unexpected completion marker in SSE body: %s", got)
				}
			} else {
				if rec1.Code != 502 {
					t.Fatalf("expected HTTP 502 for aborted nonstream chat, got %d: %s", rec1.Code, rec1.Body.String())
				}
				errObj := chatTestObject(t, rec1.Body.Bytes())
				if chatMap(errObj["error"]) == nil {
					t.Fatalf("expected JSON error body, got %v", errObj)
				}
			}

			db, err := sql.Open("sqlite", dbFile)
			if err != nil {
				t.Fatal(err)
			}
			var outcome string
			var totalTokens int64
			var credit float64
			var rawBytes []byte
			err = db.QueryRow("SELECT outcome, total_tokens, credit, raw FROM events ORDER BY id ASC LIMIT 1").Scan(&outcome, &totalTokens, &credit, &rawBytes)
			db.Close()
			if err != nil {
				t.Fatalf("failed reading ledger event: %v", err)
			}
			raw := chatTestObject(t, rawBytes)
			if outcome != "upstream_aborted" || totalTokens != 120 || credit != 0.42 || raw["status"] != float64(502) {
				t.Fatalf("unexpected ledger row: outcome=%q total_tokens=%d credit=%v raw=%v", outcome, totalTokens, credit, raw)
			}

			pending, unresolved, err := g.deep.store.Counts()
			if err != nil || pending != 0 || unresolved != 0 {
				t.Fatalf("unexpected ledger counts: pending=%d unresolved=%d err=%v", pending, unresolved, err)
			}

			statusRec := httptest.NewRecorder()
			statusReq := httptest.NewRequest("GET", "/status", nil)
			statusReq.Header.Set(tokenHeader, g.cfg.Token)
			statusReq.Header.Set(epochHeader, g.cfg.Epoch)
			g.admin(statusRec, statusReq)
			if statusRec.Code != 200 {
				t.Fatalf("status HTTP %d", statusRec.Code)
			}
			statusFields := chatTestObject(t, statusRec.Body.Bytes())
			if statusFields["deep_blocked"] != false {
				t.Fatalf("gateway blocked after abort: %v", statusFields)
			}

			req2 := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(tc.body))
			req2.Header.Set("Authorization", "Bearer synthetic")
			rec2 := httptest.NewRecorder()
			g.deepRequest(rec2, req2, "chat")
			if rec2.Code != 200 || !strings.Contains(rec2.Body.String(), "ok") {
				t.Fatalf("subsequent normal request failed: code=%d body=%s", rec2.Code, rec2.Body.String())
			}
			db, err = sql.Open("sqlite", dbFile)
			if err != nil {
				t.Fatal(err)
			}
			defer db.Close()
			var cached, aggregated int64
			err = db.QueryRow(`SELECT e.cached_tokens, e.credit, e.raw, a.cached_tokens
                FROM events e JOIN account_totals a USING(account,model)
                WHERE e.outcome='completed'`).Scan(&cached, &credit, &rawBytes, &aggregated)
			if err != nil {
				t.Fatal(err)
			}
			raw = chatTestObject(t, rawBytes)
			if cached != 32768 || aggregated != cached || raw["cached_tokens"] != float64(cached) || credit != 0.07 {
				t.Fatalf("cached=%d aggregate=%d credit=%v raw=%v", cached, aggregated, credit, raw)
			}
			if !tc.stream {
				usage := chatMap(chatTestObject(t, rec2.Body.Bytes())["usage"])
				if usage["cached_tokens"] != float64(cached) || usage["credit"] != credit {
					t.Fatalf("response and ledger differ: %v", usage)
				}
			}
			// Include both the aborted request (0.42) and the cache hit (0.07).
			if _, charged, err := g.deep.store.Quota("key", 0); err != nil || charged != 0.49 {
				t.Fatalf("quota credit=%v err=%v", charged, err)
			}
			if calls.Load() != 2 {
				t.Fatalf("expected 2 upstream calls, got %d", calls.Load())
			}
		})
	}
}

func TestStreamToolCallTracker(t *testing.T) {
	var okTracker streamToolCallTracker
	okTracker.observe(map[string]any{"choices": []any{map[string]any{"delta": map[string]any{
		"tool_calls": []any{map[string]any{"index": float64(0), "function": map[string]any{"name": "read", "arguments": `{"p":`}}},
	}}}})
	okTracker.observe(map[string]any{"choices": []any{map[string]any{"delta": map[string]any{
		"tool_calls": []any{map[string]any{"index": float64(0), "function": map[string]any{"arguments": `"a"}`}}},
	}}}})
	if bad, name := okTracker.truncated(); bad {
		t.Fatalf("expected valid tool call, got truncated=%s", name)
	}

	var badTracker streamToolCallTracker
	badTracker.observe(map[string]any{"choices": []any{map[string]any{"delta": map[string]any{
		"tool_calls": []any{map[string]any{"index": float64(0), "function": map[string]any{"name": "write", "arguments": `{"p":"a`}}},
	}}}})
	if bad, name := badTracker.truncated(); !bad || name != "write" {
		t.Fatalf("expected truncated write tool call, got bad=%v name=%q", bad, name)
	}

	// Index-less id + continuation deltas without index/id must stay merged.
	var idTracker streamToolCallTracker
	idTracker.observe(map[string]any{"choices": []any{map[string]any{"delta": map[string]any{
		"tool_calls": []any{map[string]any{"id": "call_1", "function": map[string]any{"name": "lookup", "arguments": `{"q":`}}},
	}}}})
	idTracker.observe(map[string]any{"choices": []any{map[string]any{"delta": map[string]any{
		"tool_calls": []any{map[string]any{"function": map[string]any{"arguments": `"hi"}`}}},
	}}}})
	if bad, name := idTracker.truncated(); bad {
		t.Fatalf("expected index-less continuation merged cleanly, got truncated=%s", name)
	}

	// Starting at index=1 followed by index-less/id-less continuation must not collide with anon keys.
	var idx1Tracker streamToolCallTracker
	idx1Tracker.observe(map[string]any{"choices": []any{map[string]any{"delta": map[string]any{
		"tool_calls": []any{map[string]any{"index": float64(1), "id": "c1", "function": map[string]any{"name": "run", "arguments": `{"a":`}}},
	}}}})
	idx1Tracker.observe(map[string]any{"choices": []any{map[string]any{"delta": map[string]any{
		"tool_calls": []any{map[string]any{"function": map[string]any{"arguments": `1}`}}},
	}}}})
	if bad, name := idx1Tracker.truncated(); bad {
		t.Fatalf("expected index=1 continuation merged cleanly, got truncated=%s", name)
	}
}

func TestCleanChatDeltaOmitsOnlyEmptyFunctionNames(t *testing.T) {
	delta := map[string]any{
		"tool_calls": []any{
			map[string]any{"index": float64(0), "function": map[string]any{"name": "", "arguments": `{"city":`}},
			map[string]any{"index": float64(1), "id": "call_1", "type": "function", "function": map[string]any{"name": "get_weather", "arguments": ""}},
			map[string]any{"index": float64(2), "function": map[string]any{"arguments": "}"}},
		},
	}
	cleanChatDelta(delta)
	calls := chatList(delta["tool_calls"])
	if len(calls) != 3 {
		t.Fatalf("expected 3 tool calls preserved, got %d", len(calls))
	}
	fn0 := chatMap(chatMap(calls[0])["function"])
	if _, exists := fn0["name"]; exists {
		t.Fatalf("expected empty function.name removed, got %#v", fn0)
	}
	if fn0["arguments"] != `{"city":` {
		t.Fatalf("expected arguments preserved, got %#v", fn0)
	}
	fn1 := chatMap(chatMap(calls[1])["function"])
	if fn1["name"] != "get_weather" {
		t.Fatalf("expected non-empty function.name preserved, got %#v", fn1)
	}
	fn2 := chatMap(chatMap(calls[2])["function"])
	if fn2["arguments"] != "}" {
		t.Fatalf("expected omitted name entry intact, got %#v", fn2)
	}

	emptyDelta := map[string]any{"tool_calls": []any{}}
	cleanChatDelta(emptyDelta)
	if _, exists := emptyDelta["tool_calls"]; exists {
		t.Fatalf("expected empty tool_calls array deleted, got %#v", emptyDelta)
	}
}
