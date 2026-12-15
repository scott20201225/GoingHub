package main

import (
	"bytes"
	"encoding/json"
	"testing"
)

func TestDeepProtocolPolicy(t *testing.T) {
	const model = "deepseek-v4.1-flash"
	policy := &deepPolicy{Prompt: "gateway", AppendPrompt: true, EffortAliases: map[string]string{"audit": "low", "high": "max"}, ModelEfforts: map[string]string{model: "max"}}
	for _, tc := range []struct{ route, raw string }{
		{"chat", `{"messages":[{"role":"system","content":"A"},{"role":"developer","content":"B"},{"role":"user","content":"C"}],"reasoning":{"effort":"AUDIT"},"modalities":["text"],"user":"client"}`},
		{"responses", `{"instructions":"A","input":[{"role":"developer","content":"B"},{"role":"user","content":"C"}],"background":false,"max_tool_calls":2,"reasoning":{"effort":"audit"},"safety_identifier":"local","user":"client"}`},
		{"messages", `{"system":"A","messages":[{"role":"developer","content":"B"},{"role":"user","content":"C"}],"output_config":{"effort":"audit"},"metadata":{"user_id":"client"},"context_management":{"edits":[]},"speed":"standard","cache_control":{"type":"ephemeral"}}`},
	} {
		t.Run(tc.route, func(t *testing.T) {
			body := protocolTestBody(t, tc.raw)
			body["model"] = "alias"
			body["session_id"] = "local"
			body["service_tier"] = "auto"
			before, _ := json.Marshal(body)
			plan, err := deepProtocolPolicy(tc.route, body, model, policy)
			if err != nil {
				t.Fatal(err)
			}
			after, _ := json.Marshal(body)
			out := protocolTestBody(t, string(plan.Upstream.Body))
			if !bytes.Equal(before, after) || plan.EchoModel != "alias" || plan.Effort != "low" || out["reasoning_effort"] != "low" || out["user"] != "client" || bytes.Contains(plan.Upstream.Body, []byte("local")) || out["service_tier"] != nil {
				t.Fatal(out)
			}
			msgs := chatList(out["messages"])
			if len(msgs) != 4 {
				t.Fatal(msgs)
			}
			for i, want := range []string{"A", "B", "gateway", "C"} {
				if chatMap(msgs[i])["content"] != want {
					t.Fatal(msgs)
				}
			}
		})
	}
	for _, tc := range []struct{ rule, raw, want string }{
		{"max", `{"input":"hi"}`, "max"},
		{"max", `{"input":"hi","reasoning":{"effort":"high"}}`, "high"},
		{"!low", `{"input":"hi","reasoning":{"effort":"high"}}`, "low"},
		{"none", `{"input":"hi"}`, "none"},
	} {
		policy.ModelEfforts[model] = tc.rule
		p, err := deepProtocolPolicy("responses", protocolTestBody(t, tc.raw), model, policy)
		if err != nil || p.Effort != tc.want {
			t.Fatal(err, p.Effort)
		}
	}
}

func TestDeepProtocolNamespaceRoundTrip(t *testing.T) {
	p, out := protocolTestPlan(t, "responses", `{"tools":[{"type":"namespace","name":"workspace","tools":[{"name":"lookup"},{"type":"custom","name":"edit"}]}],"tool_choice":{"type":"function","namespace":"workspace","name":"lookup"},"input":[{"role":"user","content":[{"type":"input_file","filename":"info.txt","file_data":"data:text/plain;base64,YWJj"}]},{"type":"function_call","call_id":"id","name":"workspace::lookup","arguments":"{}"},{"type":"function_call_output","call_id":"id","output":"ok"}]}`, "mock")
	msgs := chatList(out["messages"])
	if out["tool_choice"] != "lookup" || chatMap(msgs[1])["content"] != "info.txt\nabc" || chatMap(chatMap(chatList(chatMap(msgs[2])["tool_calls"])[0])["function"])["name"] != "lookup" {
		t.Fatal(out)
	}
	for _, stream := range []bool{false, true} {
		p.Stream = stream
		body, events := runResponseTest(t, p, responseTestInput("tool_calls", responseTestCall(0, "a", "lookup", "{}"), responseTestCall(1, "b", "workspace__edit", `{"input":"raw"}`)))
		items := chatList(body["output"])
		if len(items) != 2 || chatMap(items[0])["namespace"] != "workspace" || chatMap(items[1])["namespace"] != "workspace" || chatMap(items[1])["name"] != "edit" || chatMap(items[1])["input"] != "raw" {
			t.Fatal(body)
		}
		for _, v := range events {
			if m := chatMap(chatMap(chatMap(v)["data"])["item"]); m != nil && m["namespace"] != "workspace" {
				t.Fatal(m)
			}
		}
	}
}

func TestDeepProtocolHistoryTruncatedPair(t *testing.T) {
	_, out := protocolTestPlan(t, "chat", `{"messages":[{"role":"assistant","tool_calls":[{"id":"c","function":{"name":"lookup","arguments":"{\"id\":"}}]},{"role":"tool","tool_call_id":"c","content":"ok"}]}`, "mock")
	msgs := chatList(out["messages"])
	call := chatMap(chatList(chatMap(msgs[1])["tool_calls"])[0])
	if len(msgs) != 3 || call["_truncated"] != nil || chatMap(call["function"])["arguments"] != `{"id":` {
		t.Fatal(out)
	}
}

func TestDeepProtocolUnsupportedCapabilities(t *testing.T) {
	for _, raw := range []string{
		`{"input":"hi","background":true}`,
		`{"input":"hi","session_id":42}`,
		`{"input":"hi","service_tier":"priority"}`,
		`{"input":"hi","tools":[{"type":"namespace","name":"ns","tools":[{"type":"web_search"}]}]}`,
		`{"input":"hi","tools":[{"name":"x"},{"type":"namespace","name":"ns","tools":[{"name":"x"}]}]}`,
		`{"input":[{"role":"user","content":[{"type":"input_file","file_id":"secret"}]}]}`,
		`{"input":[{"role":"user","content":[{"type":"input_file","file_data":"data:application/pdf;base64,YWJj"}]}]}`,
	} {
		if _, err := deepProtocol("responses", protocolTestBody(t, raw), "mock", ""); err == nil {
			t.Fatal(raw)
		}
	}
}
