package main

import (
	"encoding/json"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestGeminiAdvanced(t *testing.T) {
	raw := []byte(`{
 "contents":[{"role":"user","parts":[{"text":"look"},{"inline_data":{"mime_type":"image/png","data":"YWJj"}}]},
 {"role":"model","parts":[{"functionCall":{"name":"lookup","args":{"item_id":1}}}]},
 {"role":"user","parts":[{"functionResponse":{"name":"lookup","response":{"result":"value"}}}]}],
 "tools":[{"function_declarations":[{"name":"lookup","parameters":{"type":"OBJECT","properties":{"item_id":{"type":"INTEGER"}}}},{"name":"disabled"}]}],
 "tool_config":{"function_calling_config":{"mode":"ANY","allowed_function_names":["lookup"]}},
 "generation_config":{"top_k":8,"seed":42,"frequency_penalty":0.3,"presence_penalty":0.2,"candidate_count":1,
 "thinking_config":{"thinking_level":"HIGH","include_thoughts":true},
 "response_mime_type":"application/json","response_schema":{"type":"ARRAY","items":{"type":"STRING"}}}}`)
	b, thoughts, ok := geminiRequest(raw, "gemini-3.8-flash")
	if !ok || !thoughts {
		t.Fatal("adapter rejected")
	}
	p, err := deepProtocol("chat", protocolTestBody(t, string(b)), "gemini-3.8-flash", "")
	if err != nil {
		t.Fatal(err, string(b))
	}
	m := protocolTestBody(t, string(p.Upstream.Body))
	if m["seed"] != float64(42) || m["top_k"] != float64(8) || p.Effort != "high" || m["tool_choice"] != "lookup" || len(chatList(m["tools"])) != 1 || !strings.Contains(string(p.Upstream.Body), `"item_id":{"type":"integer"}`) {
		t.Fatal(m)
	}
	if chatMap(chatMap(chatMap(m["response_format"])["json_schema"])["schema"])["type"] != "array" {
		t.Fatal(m)
	}
	msgs := chatList(m["messages"])
	if len(msgs) != 3 || len(chatList(chatMap(msgs[0])["content"])) != 2 || chatMap(chatList(chatMap(msgs[1])["tool_calls"])[0])["id"] != chatMap(msgs[2])["tool_call_id"] {
		t.Fatal(msgs)
	}
}

func TestGeminiWriterCalls(t *testing.T) {
	for _, stream := range []bool{true, false} {
		rec := httptest.NewRecorder()
		w := geminiWriter{ResponseWriter: rec, stream: stream, thoughts: stream, model: "model"}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(200)
		if strings.Contains(rec.Result().Header.Get("Content-Type"), "text/event-stream") != stream {
			t.Fatal("incorrect committed headers")
		}
		input := []byte(`{"choices":[{"message":{"reasoning_content":"internal","tool_calls":[{"id":"c","function":{"name":"read","arguments":"{\"v\":1234567890123456789}"}}]},"finish_reason":"tool_calls"}],"usage":{"completion_tokens":2,"prompt_tokens":1}}`)
		if n, err := w.Write(input); n != len(input) || err != nil {
			t.Fatal(n, err)
		}
		s := rec.Body.String()
		if !json.Valid([]byte(strings.TrimPrefix(s, "data: "))) || strings.Contains(s, "internal") != stream || !strings.Contains(s, `"functionCall":{"args":{"v":1234567890123456789},"id":"c","name":"read"}`) || !strings.Contains(s, `"totalTokenCount":3`) {
			t.Fatal(s)
		}
	}
}

func TestGeminiRejectAdvanced(t *testing.T) {
	for _, field := range []string{`"generationConfig":{"candidateCount":2}`, `"generationConfig":{"responseModalities":["IMAGE"]}`, `"generationConfig":{"thinkingConfig":{"thinkingLevel":"HIGH","thinkingBudget":12}}`, `"generationConfig":{"responseMimeType":"application/json","responseJsonSchema":{"$ref":"https://invalid"}}`, `"toolConfig":{"functionCallingConfig":{"mode":"ANY"}}`, `"tools":[{"codeExecution":{}}]`, `"generationConfig":{"topK":3,"top_k":4}`} {
		if _, ok := geminiChat([]byte(`{"contents":{"parts":[{"text":"x"}]},`+field+"}"), "mock"); ok {
			t.Error(field)
		}
	}
}

func TestDeepProtocolAllowedTools(t *testing.T) {
	_, out := protocolTestPlan(t, "responses", `{"input":"go","tools":[{"type":"function","name":"a"},{"type":"function","name":"b"}],"tool_choice":{"type":"allowed_tools","mode":"required","tools":[{"type":"function","name":"b"}]}}`, "mock")
	tools := chatList(out["tools"])
	if len(tools) != 1 || chatMap(chatMap(tools[0])["function"])["name"] != "b" || out["tool_choice"] != "required" {
		t.Fatal(out)
	}
	_, out = protocolTestPlan(t, "chat", `{"messages":[{"role":"user","content":"go"}],"functions":[{"name":"a"}],"function_call":{"name":"a"}}`, "mock")
	if out["tool_choice"] != "a" {
		t.Fatal(out)
	}
}

func TestDeepProtocolLegacyHistory(t *testing.T) {
	_, out := protocolTestPlan(t, "chat", `{"messages":[{"role":"user","content":"hello"},{"role":"assistant","content":null,"function_call":{"name":"lookup","arguments":"{}"}},{"role":"function","name":"lookup","content":"ok"}]}`, "mock")
	msgs := chatList(out["messages"])
	if len(msgs) != 4 || chatMap(msgs[3])["role"] != "tool" || chatMap(msgs[3])["tool_call_id"] != chatMap(chatList(chatMap(msgs[2])["tool_calls"])[0])["id"] {
		t.Fatal(msgs)
	}
}
