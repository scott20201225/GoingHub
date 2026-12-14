package main

import (
	"bytes"
	"encoding/json"
	"reflect"
	"strings"
	"testing"
)

func protocolTestBody(t *testing.T, raw string) protocolObject {
	t.Helper()
	var m protocolObject
	if err := json.Unmarshal([]byte(raw), &m); err != nil {
		t.Fatal(err)
	}
	return m
}

func protocolTestPlan(t *testing.T, route, raw, model string) (nativePlan, protocolObject) {
	t.Helper()
	source := protocolTestBody(t, raw)
	before, _ := json.Marshal(source)
	p, err := deepProtocol(route, source, model, "fixture")
	if err != nil {
		t.Fatal(err)
	}
	after, _ := json.Marshal(source)
	if !bytes.Equal(before, after) {
		t.Fatal("converter mutated client request")
	}
	if p.Decision != "native" || p.Model != model || p.BilledModel != model || p.RouteKind != route || p.Upstream.Encoding != "identity" || p.Upstream.URL != "" || len(p.Upstream.Headers) > 0 {
		t.Fatal("unexpected transport plan")
	}
	if !json.Valid(p.Upstream.Body) || bytes.HasSuffix(p.Upstream.Body, []byte("\n")) {
		t.Fatal("invalid wire JSON")
	}
	out := protocolTestBody(t, string(p.Upstream.Body))
	if out["model"] != model || out["stream"] != true || chatMap(out["stream_options"])["include_usage"] != true {
		t.Fatal(out)
	}
	return p, out
}

func TestDeepProtocolChat(t *testing.T) {
	p, out := protocolTestPlan(t, "chat", `{"model":"alias","messages":[{"role":"user","content":"你好 <&>"}],"max_completion_tokens":8,"temperature":0,"top_p":0.5,"stop":"end","context_length":4096,"stream_options":{"include_usage":false}}`, "gpt-6-astra")
	if p.EchoModel != "alias" || p.Stream || p.Effort != "high" || p.Plan["include_usage"] != false {
		t.Fatal("incorrect echo, effort or streaming")
	}
	if !bytes.Contains(p.Upstream.Body, []byte("你好 <&>")) {
		t.Fatal("wire text escaped")
	}
	expected := protocolTestBody(t, `{"model":"gpt-6-astra","messages":[{"role":"system","content":"fixture"},{"role":"user","content":"你好 <&>"}],"max_tokens":16,"temperature":0,"top_p":0.5,"stop":["end"],"context_length":4096,"stream":true,"stream_options":{"include_usage":true}}`)
	if !reflect.DeepEqual(out, expected) {
		t.Fatal(out)
	}
	_, out = protocolTestPlan(t, "chat", `{"messages":[{"role":"developer","content":"mine"},{"role":"user","content":"hi"}],"max_tokens":41,"max_completion_tokens":70,"thinking":{"type":"disabled"}}`, "deepseek-v4.1-flash")
	msgs := chatList(out["messages"])
	if len(msgs) != 2 || chatMap(msgs[0])["role"] != "system" || chatMap(msgs[0])["content"] != "mine" || out["max_tokens"] != float64(41) || out["reasoning_effort"] != nil {
		t.Fatal(out)
	}
}

func TestDeepProtocolResponsesReplay(t *testing.T) {
	p, out := protocolTestPlan(t, "responses", `{
 "model":"public","stream":true,"instructions":"client instruction","store":false,
 "reasoning":{"effort":"xhigh"},"max_output_tokens":500,"parallel_tool_calls":false,
 "text":{"format":{"type":"json_schema","name":"result","schema":{"type":"object"},"strict":true}},
 "input":[
 {"role":"user","content":[{"type":"input_text","text":"one"},{"type":"input_text","text":"two"}]},
 {"type":"reasoning","summary":[{"type":"summary_text","text":"think"}]},
 {"type":"message","role":"assistant","content":[{"type":"output_text","text":"checking"}]},
 {"type":"function_call","id":"fc_1","call_id":"a","name":"weather","arguments":"{}"},
 {"type":"custom_tool_call","id":"ctc_2","call_id":"b","name":"patch","input":"raw\n文本"},
 {"type":"function_call_output","call_id":"a","output":"sunny"},
 {"type":"custom_tool_call_output","call_id":"b","output":"ok"},
 {"type":"additional_tools","tools":[{"type":"custom","name":"patch","format":{"type":"grammar","definition":"root"}}]},
 {"role":"user","content":"continue"}],
 "tools":[{"type":"function","name":"weather","parameters":{"properties":{"n":{"type":"int","minimum":"1"}},"required":["n",null]}}],
 "tool_choice":{"type":"function","name":"weather"}}`, "deepseek-v4.1-flash")
	if p.EchoModel != "public" || !p.Stream || p.Effort != "high" || chatMap(p.Plan["custom_names"])["patch"] != true {
		t.Fatal("incorrect plan")
	}
	meta := chatMap(p.Plan["response_meta"])
	if meta["parallel_tool_calls"] != false || chatMap(meta["tool_choice"])["name"] != "weather" || len(chatList(meta["tools"])) != 2 {
		t.Fatal(meta)
	}
	if out["tool_choice"] != "weather" || out["max_tokens"] != float64(500) || chatMap(out["response_format"])["type"] != "json_schema" {
		t.Fatal(out)
	}
	msgs := chatList(out["messages"])
	if len(msgs) != 6 || chatMap(msgs[0])["content"] != "client instruction" || chatMap(msgs[1])["content"] != "one\ntwo" || chatMap(msgs[3])["tool_call_id"] != "a" || chatMap(msgs[4])["tool_call_id"] != "b" {
		t.Fatal(msgs)
	}
	a := chatMap(msgs[2])
	if a["content"] != "checking" || a["reasoning_content"] != "think" || a["reasoning"] != "think" {
		t.Fatal(a)
	}
	calls := chatList(a["tool_calls"])
	if len(calls) != 2 || chatMap(calls[0])["id"] != "a" || chatMap(calls[1])["id"] != "b" {
		t.Fatal(calls)
	}
	if protocolTestBody(t, chatString(chatMap(chatMap(calls[1])["function"])["arguments"]))["input"] != "raw\n文本" {
		t.Fatal(calls)
	}
	tools := chatList(out["tools"])
	schema := chatMap(chatMap(chatMap(tools[0])["function"])["parameters"])
	n := chatMap(chatMap(schema["properties"])["n"])
	if n["type"] != "integer" || n["minimum"] != float64(1) || len(chatList(schema["required"])) != 1 {
		t.Fatal(schema)
	}
	if !strings.Contains(chatString(chatMap(chatMap(tools[1])["function"])["description"]), "Grammar:\nroot") {
		t.Fatal(tools)
	}
}

func TestDeepProtocolMessagesBlocks(t *testing.T) {
	p, out := protocolTestPlan(t, "messages", `{
 "system":[{"type":"text","text":"first"},{"type":"text","text":"second"}],
 "messages":[{"role":"user","content":"check"},
 {"role":"assistant","content":[{"type":"thinking","thinking":"private","signature":"secret"},{"type":"tool_use","id":"t","name":"read","input":{"x":1}}]},
 {"role":"user","content":[{"type":"tool_result","tool_use_id":"t","is_error":true,"content":[{"type":"text","text":"look"},{"type":"image","source":{"type":"base64","media_type":"image/png","data":"YWJj"}}]},{"type":"text","text":"again"}]}],
 "thinking":{"type":"enabled","budget_tokens":32000},"max_tokens":2048,"metadata":{"user_id":"test-user"},
 "tools":[{"name":"read","input_schema":{"type":"object"}}],"tool_choice":{"type":"tool","name":"read","disable_parallel_tool_use":true},"stop_sequences":["","end"]}`, "deepseek-v4-pro")
	if bytes.Contains(p.Upstream.Body, []byte("private")) || bytes.Contains(p.Upstream.Body, []byte("secret")) {
		t.Fatal("unsigned thinking leaked")
	}
	if p.Effort != "xhigh" || out["user"] != "test-user" || out["tool_choice"] != "read" || out["parallel_tool_calls"] != false || len(chatList(out["stop"])) != 1 {
		t.Fatal(out)
	}
	msgs := chatList(out["messages"])
	if len(msgs) != 5 || chatMap(msgs[0])["content"] != "first\nsecond" || chatMap(msgs[2])["reasoning"] != " " || chatMap(msgs[4])["content"] != "again" {
		t.Fatal(msgs)
	}
	result := chatMap(msgs[3])
	parts := chatList(result["content"])
	if result["role"] != "tool" || result["tool_call_id"] != "t" || len(parts) != 3 || chatMap(parts[0])["text"] != "error:" || chatMap(chatMap(parts[2])["image_url"])["url"] != "data:image/png;base64,YWJj" {
		t.Fatal(result)
	}
}

func TestDeepProtocolMultimodal(t *testing.T) {
	for route, raw := range map[string]string{
		"chat":      `{"messages":[{"role":"user","content":[{"type":"text","text":"hi"},{"type":"image_url","image_url":{"url":"data:image/png;base64,YWJj"}}]}]}`,
		"responses": `{"input":[{"role":"user","content":[{"type":"input_text","text":"hi"},{"type":"input_image","image_url":"data:image/png;base64,YWJj"}]}]}`,
		"messages":  `{"messages":[{"role":"user","content":[{"type":"text","text":"hi"},{"type":"image","source":{"type":"base64","media_type":"image/png","data":"YWJj"}}]}]}`,
	} {
		t.Run(route, func(t *testing.T) {
			_, out := protocolTestPlan(t, route, raw, "deepseek-v4.1-flash")
			expected := protocolTestBody(t, `{"model":"deepseek-v4.1-flash","messages":[{"role":"system","content":"fixture"},{"role":"user","content":[{"type":"text","text":"hi"},{"type":"image_url","image_url":{"url":"data:image/png;base64,YWJj"}}]}],"max_tokens":128000,"thinking":{"type":"enabled"},"reasoning_effort":"high","stream":true,"stream_options":{"include_usage":true}}`)
			if !reflect.DeepEqual(out, expected) {
				t.Fatal(out)
			}
		})
	}
}

func TestDeepProtocolReject(t *testing.T) {
	for _, tc := range []struct{ route, raw string }{
		{"responses", `{"input":"x","text":{"format":{"type":"json_schema","schema":{"not":{"$ref":"https://invalid"}}}}}`},
		{"chat", `{"messages":[{"role":"user","content":[{"type":"image_url","image_url":{"url":"data:image/png;base64,!!!"}}]}]}`},
		{"other", `{}`}, {"chat", `{"messages":[]}`}, {"chat", `{"messages":[{"role":"user","content":"sensitive"}],"upstream":"http://invalid"}`},
		{"chat", `{"messages":[{"role":"user","content":"x"}],"n":2}`},
		{"chat", `{"messages":[{"role":"user","content":"x"}],"stream":"false"}`},
		{"chat", `{"messages":[{"role":"user","content":"x"}],"max_tokens":-2}`},
		{"chat", `{"messages":[{"role":"user","content":[{"type":"image_url","image_url":{"url":"file:///x"}}]}]}`},
		{"responses", `{"input":"x","previous_response_id":"resp_1"}`},
		{"responses", `{"input":"x","tools":[{"type":"web_search"}]}`},
		{"responses", `{"input":"x","tools":[{"type":"namespace","name":"ns","tools":[]}]}`},
		{"responses", `{"input":[{"type":"compaction","encrypted_content":"sensitive"}]}`},
		{"responses", `{"input":"x","store":"true"}`},
		{"responses", `{"input":"x","tools":[{"type":"function","name":"x","parameters":{"$ref":"https://invalid"}}]}`},
		{"messages", `{"messages":[{"role":"user","content":[{"type":"document","source":{"type":"base64","data":"abc"}}]}]}`},
		{"messages", `{"messages":[{"role":"user","content":"x"}],"tools":[{"type":"web_search_20250305","name":"web_search"}]}`},
	} {
		plan, err := deepProtocol(tc.route, protocolTestBody(t, tc.raw), "mock", "fixture")
		if err == nil || len(plan.Upstream.Body) > 0 || strings.Contains(err.Error(), "sensitive") {
			t.Errorf("failed to reject %s", tc.raw)
		}
	}
}

func TestDeepProtocolTranslation(t *testing.T) {
	const src = `data: {"choices":[{"index":0,"delta":{"role":"assistant","content":"hello"},"finish_reason":"stop"}]}

data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}

`
	for route, terminal := range map[string]string{"chat": "data: [DONE]", "responses": "event: response.completed", "messages": "event: message_stop"} {
		t.Run(route, func(t *testing.T) {
			for _, stream := range []string{"true", "false"} {
				input := `"messages":[{"role":"user","content":"hi"}]`
				if route == "responses" {
					input = `"input":"hi","parallel_tool_calls":false`
				}
				p, _ := protocolTestPlan(t, route, `{"model":"alias","stream":`+stream+`,`+input+`}`, "deepseek-v4-pro")
				var emitted bytes.Buffer
				emit := func(b []byte) error { _, err := emitted.Write(b); return err }
				res, err := translateNative(p, strings.NewReader(src+"data: [DONE]\n\n"), emit)
				if err != nil || res.Usage["total_tokens"] != float64(5) {
					t.Fatalf("usage=%v err=%v", res.Usage, err)
				}
				final := string(res.Final)
				if stream == "true" {
					if emitted.Len() == 0 || strings.Contains(emitted.String(), terminal) || !strings.Contains(final, terminal) {
						t.Fatalf("terminal %s", final)
					}
				} else {
					m := protocolTestBody(t, final)
					if emitted.Len() != 0 || m["model"] != "alias" || (route == "responses" && m["parallel_tool_calls"] != false) {
						t.Fatal(m)
					}
				}
				for _, s := range []string{`"model":"alias"`, "hello"} {
					if !strings.Contains(emitted.String()+final, s) {
						t.Fatalf("missing %s", s)
					}
				}
				bad, err := translateNative(p, strings.NewReader(src), emit)
				if err == nil || len(bad.Final) != 0 {
					t.Fatal("accepted truncated stream")
				}
			}
		})
	}
}

func TestDeepProtocolHistory(t *testing.T) {
	_, out := protocolTestPlan(t, "chat", `{"messages":[
 {"role":"user","content":"start"},
 {"role":"tool","tool_call_id":"b","content":"second"},
 {"role":"assistant","reasoning_content":"thought","tool_calls":[{"id":"a","type":"function","function":{"name":"read","arguments":"{}"}}]},
 {"role":"assistant","tool_calls":[{"id":"b","type":"function","function":{"name":"read","arguments":"{}"}},{"id":"missing","type":"function","function":{"name":"read","arguments":"{}"}}]},
 {"role":"tool","tool_call_id":"orphan","content":"discard"},
 {"role":"tool","tool_call_id":"a","content":"first"},
 {"role":"user","content":"next"}]}`, "kimi-k2.5")
	msgs := chatList(out["messages"])
	if len(msgs) != 6 || len(chatList(chatMap(msgs[2])["tool_calls"])) != 2 || chatMap(msgs[2])["reasoning"] != "thought" || chatMap(msgs[3])["tool_call_id"] != "b" || chatMap(msgs[4])["tool_call_id"] != "a" || chatMap(msgs[5])["content"] != "next" {
		t.Fatal(msgs)
	}
}
