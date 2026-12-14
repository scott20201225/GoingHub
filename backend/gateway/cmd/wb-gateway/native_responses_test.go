package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"reflect"
	"strings"
	"testing"
	"testing/iotest"
)

const responseTestUsage = "data: " + `{"choices":[],"usage":{"prompt_tokens":11,"completion_tokens":7,"total_tokens":18,"prompt_tokens_details":{"cached_tokens":3},"completion_tokens_details":{"reasoning_tokens":2},"credit":0.5}}` + "\r\n\r\ndata: [DONE]\r\n\r\n"

func responseTestInput(finish string, deltas ...responseObject) string {
	var b strings.Builder
	b.WriteString(": pre-comment\r\n\r\n")
	for _, d := range deltas {
		raw, _ := json.Marshal(d)
		fmt.Fprintf(&b, "data: {\"choices\":[{\"index\":0,\"delta\":%s}]}\r\n\r\n", raw)
	}
	fmt.Fprintf(&b, "data: {\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":%q}]}\r\n\r\n", finish)
	return b.String() + responseTestUsage
}

func responseTestCall(index int, id, name, args string) responseObject {
	return responseObject{"tool_calls": []any{responseObject{"index": index, "id": id, "function": responseObject{"name": name, "arguments": args}}}}
}

func responseTestFrame(t *testing.T, b []byte, seq int) responseObject {
	t.Helper()
	lines := strings.Split(string(b), "\n")
	if len(lines) != 4 || lines[2] != "" || lines[3] != "" || !strings.HasPrefix(lines[1], "data: ") {
		t.Fatalf("bad SSE frame %q", b)
	}
	var data responseObject
	if err := json.Unmarshal([]byte(lines[1][6:]), &data); err != nil {
		t.Fatal(err)
	}
	if lines[0] != "event: "+responseString(data["type"]) || data["sequence_number"] != float64(seq) {
		t.Fatalf("bad frame %d: %s", seq, b)
	}
	return responseObject{"event": data["type"], "data": data}
}

func runResponseTest(t *testing.T, p nativePlan, input string) (responseObject, []any) {
	t.Helper()
	var events []any
	result, err := translateResponses(p, iotest.OneByteReader(strings.NewReader(input)), func(b []byte) error {
		frame := responseTestFrame(t, b, len(events)+1)
		if !p.Stream || frame["event"] == "response.completed" || frame["event"] == "response.failed" {
			t.Fatalf("premature output %s", b)
		}
		events = append(events, frame)
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	if result.Usage["credit"] != 0.5 || result.Usage["total_tokens"] != float64(18) {
		t.Fatalf("lost upstream usage %#v", result.Usage)
	}
	if p.Stream {
		if !strings.HasPrefix(result.ContentType, "text/event-stream") {
			t.Fatal(result.ContentType)
		}
		last := responseTestFrame(t, result.Final, len(events)+1)
		if last["event"] != "response.completed" && last["event"] != "response.failed" {
			t.Fatal(last)
		}
		return last["data"].(responseObject)["response"].(responseObject), append(events, last)
	}
	if !strings.HasPrefix(result.ContentType, "application/json") {
		t.Fatal(result.ContentType)
	}
	var obj responseObject
	if err := json.Unmarshal(result.Final, &obj); err != nil {
		t.Fatal(err)
	}
	return obj, nil
}

func TestResponsesGolden(t *testing.T) {
	raw, err := os.ReadFile("../../../tests/hybrid/fixtures/golden_bodies.json")
	if err != nil {
		t.Fatal(err)
	}
	var golden responseObject
	if err = json.Unmarshal(raw, &golden); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name   string
		stream bool
		input  string
	}{
		{"responses_nonstream_text", false, responseTestInput("stop", responseObject{"content": "resp-ok"})},
		{"responses_stream_reasoning_and_tools", true, responseTestInput("tool_calls", responseObject{}, responseObject{"content": "你好世界😀 "},
			responseTestCall(0, "call_mock_0", "get_weather", "{\"ci"), responseTestCall(1, "call_mock_1", "get_time", "{\"tz\""),
			responseTestCall(0, "", "", "ty\":\"上海\"}"), responseTestCall(1, "", "", ":\"Asia/Shanghai\"}"))},
	} {
		t.Run(tc.name, func(t *testing.T) {
			body, events := runResponseTest(t, nativePlan{RouteKind: "responses", Stream: tc.stream, Model: "upstream", EchoModel: "deepseek-v4.1-flash"}, tc.input)
			var expectedUsage responseObject
			if err := json.Unmarshal([]byte("{\"input_tokens\":11,\"output_tokens\":7,\"total_tokens\":18,\"input_tokens_details\":{\"cached_tokens\":3},\"output_tokens_details\":{\"reasoning_tokens\":2}}"), &expectedUsage); err != nil {
				t.Fatal(err)
			}
			if !reflect.DeepEqual(body["usage"], expectedUsage) {
				t.Fatal(body["usage"])
			}
			body["usage"] = "$usage"
			// Bind generated IDs by output position and require every reference to match.
			ids := map[string]string{body["id"].(string): "<resp_0>"}
			for i, v := range body["output"].([]any) {
				id := v.(responseObject)["id"].(string)
				prefix, _, _ := strings.Cut(id, "_")
				ids[id] = fmt.Sprintf("<%s_%d>", prefix, i+1)
			}
			var normalize func(any)
			normalize = func(value any) {
				switch v := value.(type) {
				case []any:
					for _, item := range v {
						normalize(item)
					}
				case responseObject:
					for k, item := range v {
						switch k {
						case "created_at":
							if item.(float64) <= 0 {
								t.Fatal(item)
							}
							v[k] = "<TS>"
						case "id", "item_id":
							if id, ok := ids[item.(string)]; ok {
								v[k] = id
							}
						default:
							normalize(item)
						}
					}
				}
			}
			var got any = body
			if tc.stream {
				got = events
			}
			normalize(got)
			if !reflect.DeepEqual(got, golden[tc.name]) {
				b, _ := json.Marshal(got)
				t.Fatalf("frozen response mismatch: %s", b)
			}
		})
	}
}

func TestResponsesReasoningCustom(t *testing.T) {
	input := responseTestInput("stop", responseObject{"reasoning_content": "think"}, responseObject{"reasoning_content": "!"}, responseObject{"content": "ok"},
		responseTestCall(1, "c", "edit", "{\"input\":\"a"), responseTestCall(1, "", "", "b\"}"))
	for _, stream := range []bool{true, false} {
		p := nativePlan{Stream: stream, Model: "local", Plan: responseObject{"custom_names": responseObject{"edit": true}, "response_meta": responseObject{"parallel_tool_calls": false, "tool_choice": "required", "tools": []any{"edit"}}}}
		body, events := runResponseTest(t, p, input)
		if body["model"] != "local" || body["parallel_tool_calls"] != false || body["tool_choice"] != "required" || body["tools"].([]any)[0] != "edit" {
			t.Fatal(body)
		}
		out := body["output"].([]any)
		if len(out) != 3 || out[0].(responseObject)["summary"].([]any)[0].(responseObject)["text"] != "think!" {
			t.Fatal(out)
		}
		toolIndex := 1
		if stream {
			toolIndex = 2
			var names []string
			for _, event := range events {
				names = append(names, strings.TrimPrefix(event.(responseObject)["event"].(string), "response."))
			}
			want := "created in_progress output_item.added reasoning_summary_part.added reasoning_summary_text.delta reasoning_summary_text.delta reasoning_summary_text.done reasoning_summary_part.done output_item.done output_item.added content_part.added output_text.delta output_item.added custom_tool_call_input.delta custom_tool_call_input.delta custom_tool_call_input.done output_item.done output_text.done content_part.done output_item.done completed"
			if strings.Join(names, " ") != want {
				t.Fatal(names)
			}
		}
		tool := out[toolIndex].(responseObject)
		if tool["input"] != "ab" || tool["type"] != "custom_tool_call" || tool["call_id"] != "c" {
			t.Fatal(tool)
		}
	}
}

func TestResponsesLength(t *testing.T) {
	for _, stream := range []bool{true, false} {
		body, events := runResponseTest(t, nativePlan{Stream: stream}, responseTestInput("length", responseTestCall(3, "bad", "bad", "{"), responseTestCall(0, "good", "ok", "{}")))
		out := body["output"].([]any)
		if body["status"] != "incomplete" || body["incomplete_details"].(responseObject)["reason"] != "max_output_tokens" || len(out) != 1 || out[0].(responseObject)["call_id"] != "good" {
			t.Fatal(body)
		}
		for _, e := range events {
			data := e.(responseObject)["data"].(responseObject)
			if data["type"] == "response.function_call_arguments.done" && data["call_id"] == "bad" {
				t.Fatal(data)
			}
		}
	}
}

func TestResponsesFailures(t *testing.T) {
	input := responseTestInput("stop", responseObject{"reasoning_content": "only"})
	body, events := runResponseTest(t, nativePlan{Stream: true}, input)
	if body["status"] != "failed" || events[len(events)-1].(responseObject)["event"] != "response.failed" {
		t.Fatal(body)
	}
	for _, src := range []string{input, "data: {\"error\":{\"message\":\"bad\"}}\n\n", "data: {\"choices\":[{\"delta\":{\"content\":\"x\"}}]}\n\n"} {
		result, err := translateResponses(nativePlan{}, strings.NewReader(src), nil)
		if err == nil || len(result.Final) != 0 {
			t.Fatalf("expected error without final, got %v %s", err, result.Final)
		}
	}
	stop := errors.New("closed")
	writes := 0
	result, err := translateResponses(nativePlan{Stream: true}, strings.NewReader(input), func([]byte) error {
		writes++
		if writes == 4 {
			return stop
		}
		return nil
	})
	if !errors.Is(err, stop) || writes != 4 || len(result.Final) != 0 {
		t.Fatalf("writes=%d err=%v final=%s", writes, err, result.Final)
	}
}

func TestResponsesMissingUsageAndEarlyFailure(t *testing.T) {
	input := strings.Replace(responseTestInput("stop", responseObject{"content": "你好"}), responseTestUsage, "data: [DONE]\n\n", 1)
	for _, stream := range []bool{false, true} {
		p := nativePlan{Stream: stream, Plan: responseObject{"response_meta": responseObject{"input": "世界"}}}
		result, err := translateResponses(p, strings.NewReader(input), func([]byte) error { return nil })
		want := float64(4)
		if stream {
			want = 6
		}
		if err != nil || result.Usage["total_tokens"] != want {
			t.Fatalf("stream=%v err=%v usage=%v", stream, err, result.Usage)
		}
	}
	result, err := translateResponses(nativePlan{Stream: true}, strings.NewReader("data: {\"error\":{\"message\":\"bad\"}}\n\n"), func([]byte) error {
		t.Fatal("early failure should remain retryable")
		return nil
	})
	if err == nil || len(result.Final) != 0 {
		t.Fatal("unexpected success on upstream error")
	}
}

func TestResponsesPrintedAndLegacyCalls(t *testing.T) {
	for _, stream := range []bool{false, true} {
		body, events := runResponseTest(t, nativePlan{Stream: stream}, responseTestInput("stop", responseObject{"reasoning_content": "check"}, responseObject{"content": "before <"}, responseObject{"content": printedWeather[1:]}))
		if strings.Contains(chatString(body["output_text"]), "DSML") {
			t.Fatal(body)
		}
		calls := 0
		for _, v := range chatList(body["output"]) {
			item := chatMap(v)
			if item["type"] == "function_call" {
				calls++
				if item["name"] != "weather" || chatTestObject(t, []byte(chatString(item["arguments"])))["city"] != "上海" {
					t.Fatal(item)
				}
			}
		}
		if calls != 1 {
			t.Fatal(body)
		}
		for _, v := range events {
			data := chatMap(chatMap(v)["data"])
			if data["type"] == "response.output_text.delta" && strings.Contains(chatString(data["delta"]), "DSML") {
				t.Fatal(data)
			}
		}
	}
	body, _ := runResponseTest(t, nativePlan{}, responseTestInput("function_call",
		responseObject{"function_call": responseObject{"name": "search", "arguments": "{"}},
		responseObject{"function_call": responseObject{"name": "search", "arguments": "}"}}))
	item := chatMap(chatList(body["output"])[0])
	if item["name"] != "search" || item["arguments"] != "{}" {
		t.Fatal(item)
	}
}
