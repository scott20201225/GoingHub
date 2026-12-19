package main

import (
	"bytes"
	"encoding/json"
	"reflect"
	"strings"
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

func TestDeepProtocolCollidingNamespacedTools(t *testing.T) {
	raw := `{
		"stream_options":{"reasoning_summary_delivery":"sequential_cutoff"},
		"tools": [
			{"type":"function","name":"lookup"},
			{"type":"namespace","name":"mcp__local","tools":[{"type":"function","name":"lookup"}]},
			{"type":"namespace","name":"mcp__remote","tools":[{"type":"custom","name":"lookup"}]}
		],
		"input": [
			{"role":"user","content":"lookup"},
			{"type":"function_call","namespace":"mcp__local","name":"lookup","call_id":"a","arguments":"{}"},
			{"type":"custom_tool_call","namespace":"mcp__remote","name":"lookup","call_id":"b","input":"original"},
			{"type":"function_call_output","call_id":"a","output":"first"},
			{"type":"custom_tool_call_output","call_id":"b","output":"second"}
		],
		"tool_choice":{"type":"custom","namespace":"mcp__remote","name":"lookup"}
	}`
	p, out := protocolTestPlan(t, "responses", raw, "deepseek-v4.1-flash")
	tools := chatList(out["tools"])
	if len(tools) != 3 {
		t.Fatal(tools)
	}
	wireName := func(v any) string { return chatString(chatMap(chatMap(v)["function"])["name"]) }
	local, remote := wireName(tools[1]), wireName(tools[2])
	if wireName(tools[0]) != "lookup" || local == remote || local == "lookup" || remote == "lookup" ||
		!protocolToolName.MatchString(local) || !protocolToolName.MatchString(remote) || out["tool_choice"] != remote {
		t.Fatal(tools, out["tool_choice"])
	}
	if options := chatMap(out["stream_options"]); len(options) != 1 || options["include_usage"] != true {
		t.Fatal(options)
	}
	messages := chatList(out["messages"])
	calls := chatList(chatMap(messages[2])["tool_calls"])
	if len(calls) != 2 || wireName(calls[0]) != local || wireName(calls[1]) != remote ||
		chatMap(messages[3])["tool_call_id"] != "a" || chatMap(messages[4])["tool_call_id"] != "b" {
		t.Fatal(messages)
	}
	if meta := chatMap(p.Plan["response_meta"]); !reflect.DeepEqual(meta["tools"], protocolTestBody(t, raw)["tools"]) {
		t.Fatal(meta)
	}
	for _, stream := range []bool{false, true} {
		p.Stream = stream
		body, _ := runResponseTest(t, p, responseTestInput("tool_calls",
			responseTestCall(0, "a", local, "{}"), responseTestCall(1, "b", remote, `{"input":"raw"}`)))
		items := chatList(body["output"])
		if len(items) != 2 {
			t.Fatal(items)
		}
		first, second := chatMap(items[0]), chatMap(items[1])
		if first["name"] != "lookup" || first["namespace"] != "mcp__local" || first["type"] != "function_call" ||
			second["name"] != "lookup" || second["namespace"] != "mcp__remote" || second["type"] != "custom_tool_call" || second["input"] != "raw" {
			t.Fatal(items)
		}
	}

	body := protocolTestBody(t, raw)
	body["tool_choice"] = protocolTestBody(t, `{"type":"allowed_tools","mode":"required","tools":[{"type":"function","name":"mcp__local::lookup"}]}`)
	plan, err := deepProtocol("responses", body, "deepseek-v4.1-flash", "")
	if err != nil {
		t.Fatal(err)
	}
	wire := protocolTestBody(t, string(plan.Upstream.Body))
	allowed := chatList(wire["tools"])
	if len(allowed) != 1 || wireName(allowed[0]) != local || wire["tool_choice"] != "required" {
		t.Fatal(wire)
	}
	if _, err := deepProtocol("responses", protocolTestBody(t, `{"input":"hi","truncation":"auto"}`), "mock", ""); err != nil {
		t.Fatal(err)
	}
}

func TestDeepProtocolUnsupportedCapabilities(t *testing.T) {
	for _, raw := range []string{
		`{"input":"hi","truncation":"invalid"}`,
		`{"input":"hi","background":true}`,
		`{"input":"hi","session_id":42}`,
		`{"input":"hi","service_tier":"priority"}`,
		`{"input":"hi","stream_options":{"reasoning_summary_delivery":"unsupported"}}`,
		`{"input":"hi","tools":[{"type":"namespace","name":"ns","tools":[{"type":"web_search"}]}]}`,
		`{"input":"hi","tools":[{"type":"namespace","name":"ns","tools":[{"name":"x"},{"name":"x"}]}]}`,
		`{"input":"hi","tools":[{"type":"namespace","name":"a","tools":[{"name":"x"}]},{"type":"namespace","name":"b","tools":[{"name":"x"}]}],"tool_choice":{"type":"function","name":"x"}}`,
		`{"input":[{"role":"user","content":[{"type":"input_file","file_id":"secret"}]}]}`,
		`{"input":[{"role":"user","content":[{"type":"input_file","file_data":"data:application/pdf;base64,YWJj"}]}]}`,
	} {
		if _, err := deepProtocol("responses", protocolTestBody(t, raw), "mock", ""); err == nil {
			t.Fatal(raw)
		}
	}
}

func TestDeepProtocolMessagesContextManagementAndSpeed(t *testing.T) {
	// Issue #184: Claude Code CLI 2.1.332 sends speed:"fast" and non-empty
	// context_management.edits on /v1/messages.
	valid := `{"messages":[{"role":"user","content":"hi"}],"speed":"fast","context_management":{"edits":[{"type":"clear_tool_uses_20250919"},{"type":"clear_thinking_20251015"}]}}`
	plan, err := deepProtocol("messages", protocolTestBody(t, valid), "mock", "")
	if err != nil {
		t.Fatalf("expected valid messages hints, got %v", err)
	}
	wire := protocolTestBody(t, string(plan.Upstream.Body))
	if wire["speed"] != nil || wire["context_management"] != nil {
		t.Fatalf("hints must not leak upstream: %v", wire)
	}
	for _, bad := range []string{
		`{"messages":[{"role":"user","content":"hi"}],"speed":123}`,
		`{"messages":[{"role":"user","content":"hi"}],"context_management":{"edits":"bad"}}`,
		`{"messages":[{"role":"user","content":"hi"}],"context_management":{"edits":["not-object"]}}`,
		`{"messages":[{"role":"user","content":"hi"}],"context_management":{"edits":[],"extra":1}}`,
	} {
		if _, err := deepProtocol("messages", protocolTestBody(t, bad), "mock", ""); err == nil {
			t.Fatalf("expected rejection for %s", bad)
		}
	}
}

func TestPR193EffortAndIssue190ProtocolLooseningAndBillingCCH(t *testing.T) {
	// PR #193 fixed: top-level effort works both alone and alongside thinking:adaptive.
	for _, raw := range []string{
		`{"messages":[{"role":"user","content":"hi"}],"effort":"high"}`,
		`{"messages":[{"role":"user","content":"hi"}],"effort":"MAX","thinking":{"type":"adaptive","future_key":true}}`,
		`{"messages":[{"role":"user","content":"hi","cache_control":{"type":"ephemeral"}}],"output_config":{"effort":"low","extra_opt":1}}`,
	} {
		plan, err := deepProtocol("messages", protocolTestBody(t, raw), "mock", "")
		if err != nil {
			t.Fatalf("expected accepted messages payload %s, got %v", raw, err)
		}
		out := protocolTestBody(t, string(plan.Upstream.Body))
		if out["reasoning_effort"] == nil {
			t.Fatalf("expected reasoning_effort mapped for %s, got %v", raw, out)
		}
	}
	// Issue #190 #4: unknown keys inside responses reasoning/text are ignored safely.
	respRaw := `{"input":"hi","reasoning":{"effort":"medium","unknown_hint":1},"text":{"verbosity":"low","unknown_text_hint":true}}`
	respPlan, err := deepProtocol("responses", protocolTestBody(t, respRaw), "mock", "")
	if err != nil {
		t.Fatalf("expected accepted responses payload, got %v", err)
	}
	if respOut := protocolTestBody(t, string(respPlan.Upstream.Body)); respOut["reasoning_effort"] != "medium" {
		t.Fatalf("expected reasoning_effort=medium, got %v", respOut)
	}
	// Issue #190 #5: empty cch=; in billing header metadata must be recognized and scrubbed.
	if !billingPayloadIsMetadata("cc_version=2.1.345; cch=;") {
		t.Fatal("billingPayloadIsMetadata rejected empty cch=;")
	}
	if !billingPayloadGluedProse("cc_version=2.1.345; cch=;You are Claude") {
		t.Fatal("billingPayloadGluedProse rejected empty cch=;")
	}
	cleaned := sanitizeText("x-anthropic-billing-header: cc_version=2.1.345; cch=;\nHello", false, true, false)
	if strings.Contains(cleaned, "cch=") || !strings.Contains(cleaned, "Hello") {
		t.Fatalf("unexpected sanitized billing header result: %q", cleaned)
	}
	cleanedUpper := sanitizeText("CCH=abc123; Hello", false, true, false)
	if strings.Contains(strings.ToLower(cleanedUpper), "cch=") || !strings.Contains(cleanedUpper, "Hello") {
		t.Fatalf("unexpected sanitized uppercase CCH result: %q", cleanedUpper)
	}
}
