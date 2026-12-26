package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func providerFixture(t *testing.T, realm string, handler http.HandlerFunc) (*gateway, dispatch.Account) {
	t.Helper()
	s := httptest.NewServer(handler)
	t.Cleanup(s.Close)
	g := &gateway{upstream: newUpstreamTransport()}
	t.Cleanup(g.upstream.CloseIdleConnections)
	var signing map[string]string
	if realm == "codearts" {
		signing = map[string]string{"access_key_id": "fixture-ak", "secret_access_key": "fixture-sk", "security_token": "fixture-token"}
	}
	return g, dispatch.Account{Signing: signing, UID: "fixture", Realm: realm, Enabled: true, URL: s.URL + "/exact?fixture=1", Headers: map[string]string{
		"Authorization": "Bearer synthetic", "X-WB-Internal-Token": "never", "X-Model": "fixture",
	}}
}

func providerInput(t *testing.T, raw string) providerObject {
	t.Helper()
	var v providerObject
	if err := json.Unmarshal([]byte(raw), &v); err != nil {
		t.Fatal(err)
	}
	return v
}

const providerChatFixture = `{"messages":[{"role":"user","content":"hi"}]}`

func TestDeepProviderCodeArts(t *testing.T) {
	var calls atomic.Int32
	g, a := providerFixture(t, "codearts", func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.URL.RequestURI() != "/exact?fixture=1" || r.Method != "POST" || !strings.HasPrefix(r.Header.Get("Authorization"), "SDK-HMAC-SHA256 Access=fixture-ak, ") || strings.Contains(r.Header.Get("Authorization"), "chat-id") || r.Header.Get("X-Security-Token") != "fixture-token" || r.Header.Get("X-WB-Internal-Token") != "" || r.Header.Get("X-Client-Secret") != "" {
			t.Error("wrong target or credentials")
		}
		var in providerObject
		if json.NewDecoder(r.Body).Decode(&in) != nil {
			t.Error("invalid JSON")
			return
		}
		id := providerHash("codearts:hi")
		if in["model"] != "glm" || in["stream"] != true || in["tool_stream"] != true || in["prompt_cache_key"] != id || in["chat_id"] != id || r.Header.Get("Chat-Id") != id || r.Header.Get("Session-Id") != providerHash("codearts-session:"+id) {
			t.Error("invalid CodeArts request")
		}
		if in["tool_choice"] != "required" || len(chatList(in["tools"])) != 1 || in["max_tokens"] != float64(123) {
			t.Error("tool/limit mapping")
		}
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: {\"text\":\"你\",\"prompt_tokens\":3,\"completion_tokens\":1}\r\n"+
			"data: {\"text\":\"你好\",\"prompt_tokens\":3,\"completion_tokens\":2,\"credit\":0.123456}\n"+
			"data: {\"text\":\"[DONE]\",\"error_code\":\"0\"}\n")
	})
	body := providerInput(t, `{"messages":[{"role":"user","content":"hi"}],"tools":[{"name":"a"},{"name":"b"}],"tool_choice":{"type":"function","function":{"name":"b"}},"max_completion_tokens":123}`)
	req := httptest.NewRequest("POST", "/v1/chat/completions", nil)
	req.Header.Set("X-Client-Secret", "never")
	w := httptest.NewRecorder()
	usage, status, err := g.deepProvider(w, req, a, "chat", body, "glm")
	if err != nil || status != 200 || usage["total_tokens"] != float64(5) || usage["credit"] != 0.123456 || calls.Load() != 1 {
		t.Fatalf("status=%d err=%v usage=%v", status, err, usage)
	}
	if !strings.Contains(w.Body.String(), `"content":"你好"`) || !strings.Contains(w.Body.String(), `"model":"glm"`) {
		t.Fatal(w.Body.String())
	}
	if len(chatList(body["tools"])) != 2 || body["stream"] != nil {
		t.Fatal("input mutated")
	}
}

func TestRaccoonToolHistoryAndStreamFailure(t *testing.T) {
	body := providerInput(t, `{"stream":true,"messages":[
		{"role":"user","content":"look up"},
		{"role":"assistant","content":null,"tool_calls":[{"id":"call_1","type":"function","function":{"name":"lookup","arguments":"{}"}}]},
		{"role":"tool","tool_call_id":"call_1","content":"42"},
		{"role":"user","content":"continue"}]}`)
	for _, tail := range []string{"", "data: {\"error\":{\"message\":\"private-detail\"}}\n\n"} {
		g, a := providerFixture(t, "raccoon", func(w http.ResponseWriter, r *http.Request) {
			var in providerObject
			if json.NewDecoder(r.Body).Decode(&in) != nil {
				t.Error("invalid request")
				return
			}
			msgs := chatList(in["messages"])
			if len(msgs) != 4 {
				t.Errorf("lost history: %v", msgs)
				return
			}
			calls := chatList(chatMap(msgs[1])["tool_calls"])
			if len(calls) != 1 || chatMap(calls[0])["id"] != "call_1" || chatMap(msgs[2])["tool_call_id"] != "call_1" || chatMap(msgs[2])["content"] != "42" {
				t.Errorf("tool history: %v", msgs)
			}
			w.Header().Set("Content-Type", "text/event-stream")
			io.WriteString(w, "data: {\"choices\":[{\"delta\":{\"content\":\"partial\"}}]}\n\n"+tail)
		})
		w := httptest.NewRecorder()
		_, _, err := g.deepProvider(w, httptest.NewRequest("POST", "/", nil), a, "chat", body, "glm")
		if err == nil || strings.Contains(w.Body.String(), "[DONE]") || strings.Contains(w.Body.String(), "private-detail") {
			t.Fatalf("unexpected completion: %v %s", err, w.Body.String())
		}
	}
}

func TestDeepProviderRaccoonProtocols(t *testing.T) {
	for _, tc := range []struct{ route, input, jsonMarker, terminal string }{
		{"chat", providerChatFixture, `"content":"hello"`, "data: [DONE]"},
		{"responses", `{"instructions":"sys","input":[{"role":"user","content":[{"type":"input_text","text":"hi"}]}],"max_output_tokens":30}`, `"output_text":"hello"`, "event: response.completed"},
		{"messages", `{"system":[{"type":"text","text":"sys"}],"messages":[{"role":"user","content":"hi"}],"max_tokens":30}`, `"text":"hello"`, "event: message_stop"},
	} {
		for _, stream := range []bool{false, true} {
			name := tc.route + "/json"
			if stream {
				name = tc.route + "/stream"
			}
			t.Run(name, func(t *testing.T) {
				g, a := providerFixture(t, "raccoon", func(w http.ResponseWriter, r *http.Request) {
					var in providerObject
					if json.NewDecoder(r.Body).Decode(&in) != nil {
						t.Error("bad body")
						return
					}
					if in["stream"] != true || in["title"] != nil || in["temperature"] != nil || r.Header.Get("X-Raccoon-Title") != "fixture" {
						t.Error("Raccoon request mismatch")
					}
					msgs := chatList(in["messages"])
					if len(msgs) == 0 || chatMap(msgs[len(msgs)-1])["content"] != "hi" {
						t.Error("user message missing")
					}
					if tc.route != "chat" && (len(msgs) != 2 || chatMap(msgs[0])["content"] != "sys" || in["max_tokens"] != float64(2048)) {
						t.Error("system or token limit mismatch")
					}
					w.Header().Set("Content-Type", "text/event-stream")
					io.WriteString(w, ": heartbeat\r\n\r\ndata: {\"choices\":[{\"delta\":{\"reasoning_content\":\"<thinking>reason</thinking>\"}}]}\r\n\r\n"+
						"data: {\"choices\":[{\"delta\":{\"content\":\"hello\"},\"finish_reason\":\"stop\"}]}\n\n"+
						"data: {\"choices\":[],\"usage\":{\"prompt_tokens\":11,\"completion_tokens\":7,\"total_tokens\":18,\"prompt_tokens_details\":{\"cached_tokens\":4}}}\n\ndata: [DONE]\n\n")
				})
				body := providerInput(t, tc.input)
				body["title"] = "fixture"
				body["temperature"] = 0.5
				body["stream"] = stream
				w := httptest.NewRecorder()
				usage, status, err := g.deepProvider(w, httptest.NewRequest("POST", "/", nil), a, tc.route, body, "sn-model")
				if err != nil || status != 200 || usage["total_tokens"] != float64(18) || usage["cached_tokens"] != float64(4) {
					t.Fatalf("%d %v %v", status, err, usage)
				}
				got := w.Body.String()
				if strings.Contains(got, "<thinking>") || !strings.Contains(got, "hello") {
					t.Fatal(got)
				}
				if stream {
					if !w.Flushed || strings.Count(got, tc.terminal) != 1 {
						t.Fatal(got)
					}
				} else if !json.Valid(w.Body.Bytes()) || !strings.Contains(got, tc.jsonMarker) {
					t.Fatal(got)
				}
			})
		}
	}
}

func TestDeepProviderEmbeddings(t *testing.T) {
	for _, tc := range []struct {
		reply  string
		status int
	}{
		{`{"data":[{"index":1,"embedding":[0,1]},{"index":0,"embedding":[1,0]}],"usage":{"prompt_tokens":4,"credit":0.25}}`, 200},
		{`{"data":[{"index":1,"embedding":[1]},{"index":1,"embedding":[0]}]}`, 502},
		{`{"data":[[1],[2,3]]}`, 502},
		{`{"data":[[1],["bad"]]}`, 502},
		{`{"data":[[1]]}`, 502},
		{`{"code":11351,"msg":"private"}`, 404},
	} {
		g, a := providerFixture(t, "cn", func(w http.ResponseWriter, r *http.Request) {
			raw, _ := io.ReadAll(r.Body)
			if string(raw) != `{"input":["first","second"],"model":"bge-m3"}` {
				t.Error("unexpected embeddings payload")
			}
			io.WriteString(w, tc.reply)
		})
		w := httptest.NewRecorder()
		usage, status, err := g.deepProvider(w, httptest.NewRequest("POST", "/", nil), a, "embeddings", providerInput(t, `{"input":[" first ","second"]}`), "bge-m3")
		if status != tc.status || (err == nil) != (status == 200) {
			t.Fatalf("%d %v", status, err)
		}
		if err != nil {
			if w.Body.Len() != 0 || w.Header().Get("Content-Type") != "" {
				t.Error("premature output")
			}
			continue
		}
		if usage["total_tokens"] != float64(4) || usage["credit"] != 0.25 || !strings.Contains(w.Body.String(), `"embedding":[1,0],"index":0`) {
			t.Fatal(w.Body.String())
		}
	}
}

func TestDeepProviderFailureBoundaries(t *testing.T) {
	for _, tc := range []struct {
		name    string
		code    int
		wire    string
		want    int
		written bool
	}{
		{"redirect", 307, "", 502, false}, {"limit", 429, "secret", 429, false},
		{"embedded", 200, "data: {\"error_code\":\"CREDIT_EXHAUSTED\",\"message\":\"secret\"}\n\n", 429, false},
		{"badjson", 200, "data: {oops}\n\n", 502, false},
		{"empty", 200, "data: [DONE]\n\n", 502, false},
		{"truncated", 200, "data: {\"delta\":{\"content\":\"hello\"},\"usage\":{\"total_tokens\":7}}\n\n", 200, true},
		{"late", 200, "data: {\"delta\":{\"content\":\"hello\"}}\n\ndata: {\"error\":{\"message\":\"secret\"},\"usage\":{\"total_tokens\":7}}\n\n", 200, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var calls atomic.Int32
			g, a := providerFixture(t, "codearts", func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				w.Header().Set("Location", "/again")
				w.WriteHeader(tc.code)
				io.WriteString(w, tc.wire)
			})
			w := httptest.NewRecorder()
			body := providerInput(t, providerChatFixture)
			body["stream"] = true
			usage, status, err := g.deepProvider(w, httptest.NewRequest("POST", "/", nil), a, "chat", body, "glm")
			if err == nil || status != tc.want || (w.Body.Len() > 0) != tc.written || calls.Load() != 1 {
				t.Fatalf("%d %v %d %s", status, err, calls.Load(), w.Body.String())
			}
			if strings.Contains(err.Error()+w.Body.String(), "secret") || strings.Contains(w.Body.String(), "[DONE]") {
				t.Error("leaked payload or false success")
			}
			if tc.written && usage["total_tokens"] != float64(7) {
				t.Fatal(usage)
			}
		})
	}
}

type providerHold struct {
	*httptest.ResponseRecorder
	final []byte
	mime  string
}

func (w *providerHold) ProviderFinal(data []byte, mime string) { w.final = data; w.mime = mime }

func TestDeepProviderProxyJSONAndHold(t *testing.T) {
	g, a := providerFixture(t, "raccoon", func(w http.ResponseWriter, r *http.Request) {
		if !r.URL.IsAbs() || r.URL.Path != "/configured" {
			t.Error("missing explicit proxy")
		}
		w.Header().Set("Content-Type", "application/json")
		io.WriteString(w, `{"choices":[{"message":{"role":"assistant","content":"fixture"},"finish_reason":"stop"}],"usage":{"total_tokens":4}}`)
	})
	a.Proxy = strings.Split(a.URL, "/exact")[0]
	a.URL = "http://127.0.0.1:1/configured"
	w := &providerHold{ResponseRecorder: httptest.NewRecorder()}
	usage, status, err := g.deepProvider(w, httptest.NewRequest("POST", "/", nil), a, "chat", providerInput(t, providerChatFixture), "sn-model")
	if err != nil || status != 200 || usage["total_tokens"] != float64(4) || w.Body.Len() != 0 || !strings.Contains(string(w.final), "fixture") || !strings.HasPrefix(w.mime, "application/json") {
		t.Fatalf("%v %d %v", err, status, usage)
	}
}

type providerFailWriter struct{ *httptest.ResponseRecorder }

func (w providerFailWriter) Write([]byte) (int, error) { return 0, errors.New("disconnected") }

func TestDeepProviderClientCancellation(t *testing.T) {
	closed := make(chan struct{})
	g, a := providerFixture(t, "codearts", func(w http.ResponseWriter, r *http.Request) {
		defer close(closed)
		io.ReadAll(r.Body)
		io.WriteString(w, "data: {\"delta\":{\"content\":\"hello\"}}\n\n")
		w.(http.Flusher).Flush()
		select {
		case <-r.Context().Done():
		case <-time.After(3 * time.Second):
			t.Error("orphaned upstream")
		}
	})
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	req := httptest.NewRequest("POST", "/", nil).WithContext(ctx)
	body := providerInput(t, providerChatFixture)
	body["stream"] = true
	_, status, err := g.deepProvider(providerFailWriter{httptest.NewRecorder()}, req, a, "chat", body, "glm")
	if status != 200 || !errors.Is(err, errClient) {
		t.Fatalf("%d %v", status, err)
	}
	select {
	case <-closed:
	case <-time.After(time.Second):
		t.Fatal("upstream not cancelled")
	}
}

func TestCodeArtsModeration(t *testing.T) {
	const rejection = `{"error_code":"InferHub.ModelArts.81011.403","error_msg":"private diagnostic"}`
	for _, tc := range []struct {
		name             string
		http             int
		mime, wire       string
		status           int
		blocked, started bool
	}{
		{"http", 403, "application/json", rejection, 403, true, false},
		{"http400", 400, "application/json", rejection, 403, true, false},
		{"numeric", 200, "application/json", "{\"code\":81011}", 403, true, false},
		{"nested", 200, "application/json", "{\"error\":{\"code\":\"81011\"}}", 403, true, false},
		{"sse", 200, "text/event-stream", "data: " + rejection + "\n\n", 403, true, false},
		{"event", 200, "text/event-stream", "event: error\ndata: " + rejection + "\n\n", 403, true, false},
		{"late", 200, "text/event-stream", "data: {\"delta\":{\"content\":\"hello\"}}\n\ndata: " + rejection + "\n\n", 403, true, true},
		{"ordinary", 403, "application/json", "{\"code\":\"access-denied\"}", 403, false, false},
		{"different", 200, "application/json", "{\"error_code\":\"1810112\"}", 502, false, false},
		{"text", 200, "application/json", "{\"error_msg\":\"81011\",\"code\":\"other\"}", 502, false, false},
		{"other-event", 200, "text/event-stream", "event: error\ndata: {\"text\":\"private diagnostic\"}\n\n", 502, false, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var calls atomic.Int32
			g, a := providerFixture(t, "codearts", func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				w.Header().Set("Content-Type", tc.mime)
				w.WriteHeader(tc.http)
				io.WriteString(w, tc.wire)
			})
			body := providerInput(t, providerChatFixture)
			body["stream"] = true
			w := httptest.NewRecorder()
			_, status, err := g.deepProvider(w, httptest.NewRequest("POST", "/", nil), a, "chat", body, "glm")
			if status != tc.status || err == nil || errors.Is(err, errContentBlocked) != tc.blocked || calls.Load() != 1 || (w.Body.Len() > 0) != tc.started {
				t.Fatalf("status %d err %v calls %d bytes %d", status, err, calls.Load(), w.Body.Len())
			}
			if strings.Contains(w.Body.String()+err.Error(), "private diagnostic") || strings.Contains(w.Body.String(), "[DONE]") {
				t.Fatal("leak or false success")
			}
		})
	}
	p := newProviderStream(strings.NewReader(rejection), "raccoon", "application/json")
	if _, err := io.ReadAll(p); err == nil || p.blocked || p.status != 502 {
		t.Fatal("classified another provider as CodeArts")
	}
}

func TestDeepProviderErrorFinishReason(t *testing.T) {
	t.Run("sse_midstream_abort_trailing_usage", func(t *testing.T) {
		g, a := providerFixture(t, "raccoon", func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "text/event-stream")
			io.WriteString(w, "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"partial\"}}]}\n\n"+
				"data: {\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"abort\"}]}\n\n"+
				"data: {\"choices\":[],\"usage\":{\"total_tokens\":7}}\n\n"+
				"data: [DONE]\n\n")
		})
		body := providerInput(t, providerChatFixture)
		body["stream"] = true
		w := httptest.NewRecorder()
		usage, _, err := g.deepProvider(w, httptest.NewRequest("POST", "/", nil), a, "chat", body, "sn-model")
		if err == nil || usage["total_tokens"] != float64(7) {
			t.Fatalf("expected error with drained usage=7: err=%v usage=%v", err, usage)
		}
		if strings.Contains(w.Body.String(), "[DONE]") || strings.Contains(w.Body.String(), `"finish_reason":"abort"`) || !strings.Contains(w.Body.String(), "partial") {
			t.Fatalf("unexpected response body: %s", w.Body.String())
		}
	})

	t.Run("sse_zero_output_aborted", func(t *testing.T) {
		g, a := providerFixture(t, "raccoon", func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "text/event-stream")
			io.WriteString(w, "data: {\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"aborted\"}]}\n\ndata: [DONE]\n\n")
		})
		body := providerInput(t, providerChatFixture)
		body["stream"] = true
		w := httptest.NewRecorder()
		_, status, err := g.deepProvider(w, httptest.NewRequest("POST", "/", nil), a, "chat", body, "sn-model")
		if !errors.Is(err, errProviderReply) || status != 502 || w.Body.Len() != 0 {
			t.Fatalf("expected 502 errProviderReply with empty body: status=%d err=%v body=%s", status, err, w.Body.String())
		}
	})

	t.Run("json_abort_with_usage", func(t *testing.T) {
		g, a := providerFixture(t, "raccoon", func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			io.WriteString(w, `{"choices":[{"message":{"role":"assistant","content":"partial"},"finish_reason":"abort"}],"usage":{"total_tokens":7}}`)
		})
		w := httptest.NewRecorder()
		usage, status, err := g.deepProvider(w, httptest.NewRequest("POST", "/", nil), a, "chat", providerInput(t, providerChatFixture), "sn-model")
		if err == nil || status != 502 || usage["total_tokens"] != float64(7) || w.Body.Len() != 0 {
			t.Fatalf("expected 502 error with usage=7 and empty body: status=%d err=%v usage=%v body=%s", status, err, usage, w.Body.String())
		}
	})
}

func TestProviderResponsesCodexTools(t *testing.T) {
	for _, realm := range []string{"raccoon", "codearts"} {
		t.Run(realm, func(t *testing.T) {
			body := providerObject{"input": "hello", "tools": []any{
				providerObject{"type": "namespace", "name": "functions", "tools": []any{providerObject{"type": "function", "name": "ping", "parameters": providerObject{"type": "object", "properties": providerObject{}}}}},
				providerObject{"type": "custom", "name": "apply_patch", "format": providerObject{"type": "text"}},
			}}
			plan := providerObject{}
			payload, err := providerChatBodyPlan(realm, "responses", "test", body, plan)
			if err != nil {
				t.Fatal(err)
			}
			tools := chatList(payload["tools"])
			if len(tools) != 2 {
				t.Fatalf("tools: %v", tools)
			}
			for _, tool := range tools {
				if chatMap(tool)["type"] != "function" {
					t.Fatal(tool)
				}
			}
			names, _ := plan["tool_names"].(*protocolToolNames)
			if names == nil || names.byWire["ping"].namespace != "functions" || chatMap(plan["custom_names"])["apply_patch"] != true {
				t.Fatal(plan)
			}
			body["previous_response_id"] = "resp_1"
			if _, err := providerChatBody(realm, "responses", "test", body); err == nil {
				t.Fatal("accepted unsupported previous response")
			}
		})
	}
}

func TestRaccoonKimiK3SamplingConstraints(t *testing.T) {
	body := providerObject{
		"messages":         []any{providerObject{"role": "user", "content": "hi"}},
		"top_p":            0.7,
		"presence_penalty": 0.5,
		"frequency_penalty": -0.5,
	}
	out, err := providerChatBody("raccoon", "chat", "sn-kimi-k3-1-pro", body)
	if err != nil {
		t.Fatal(err)
	}
	if out["top_p"] != 0.95 || out["presence_penalty"] != float64(0) || out["frequency_penalty"] != float64(0) {
		t.Fatalf("expected Kimi-K3 constraints applied, got %v", out)
	}
	if body["top_p"] != 0.7 {
		t.Fatal("input body mutated")
	}

	// Unspecified fields must not be injected; other models remain untouched.
	minimal := providerObject{"messages": []any{providerObject{"role": "user", "content": "hi"}}}
	outMin, err := providerChatBody("raccoon", "chat", "sn-kimi-k3-1-pro", minimal)
	if err != nil {
		t.Fatal(err)
	}
	if _, ok := outMin["top_p"]; ok {
		t.Fatalf("top_p must not be injected when omitted: %v", outMin)
	}
	other := providerObject{"messages": []any{providerObject{"role": "user", "content": "hi"}}, "top_p": 0.7}
	outOther, err := providerChatBody("raccoon", "chat", "sn-glm-5-4", other)
	if err != nil {
		t.Fatal(err)
	}
	if outOther["top_p"] != 0.7 {
		t.Fatalf("non-Kimi model top_p modified: %v", outOther)
	}
}

func TestRaccoonNoDisableAndLevel4Mapping(t *testing.T) {
	// Known can_disable=false fallback without catalog file.
	for _, tc := range []struct {
		model string
		body  providerObject
		want  string
	}{
		{"sn-minimax-m4", providerObject{"messages": []any{providerObject{"role": "user", "content": "hi"}}, "reasoning_effort": "off"}, "level_1"},
		{"sn-glm-5-4", providerObject{"messages": []any{providerObject{"role": "user", "content": "hi"}}, "thinking": providerObject{"type": "disabled"}}, "level_1"},
		{"sn-minimax-m4", providerObject{"messages": []any{providerObject{"role": "user", "content": "hi"}}, "raccoon_thinking_level": "off"}, "level_1"},
		{"sn-deepseek-v4-1-flash-1017", providerObject{"messages": []any{providerObject{"role": "user", "content": "hi"}}, "reasoning_effort": "off"}, "off"},
	} {
		out, err := providerChatBody("raccoon", "chat", tc.model, tc.body)
		if err != nil || out["raccoon_thinking_level"] != tc.want {
			t.Fatalf("%s: got %v err=%v want %s", tc.model, out["raccoon_thinking_level"], err, tc.want)
		}
	}

	// Catalog with level_4 & level_5 maps high->level_4, max->level_5.
	dir := t.TempDir()
	racDir := filepath.Join(dir, "raccoon")
	if err := os.MkdirAll(racDir, 0755); err != nil {
		t.Fatal(err)
	}
	cat := `{"metadata":{"sn-minimax-m4":{"supportsReasoning":true,"reasoning":{"canDisableThinking":false,"supportedEfforts":["low","medium","high","max"],"rawLevels":["level_1","level_3","level_4","level_5"]}}}}`
	if err := os.WriteFile(filepath.Join(racDir, diskProviderCatalogFile), []byte(cat), 0644); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct{ effort, want string }{
		{"off", "level_1"},
		{"high", "level_4"},
		{"max", "level_5"},
	} {
		out, err := providerChatBodyPlanForDir("raccoon", "chat", "sn-minimax-m4", dir, providerObject{
			"messages":         []any{providerObject{"role": "user", "content": "hi"}},
			"reasoning_effort": tc.effort,
		}, providerObject{})
		if err != nil || out["raccoon_thinking_level"] != tc.want {
			t.Fatalf("effort=%s: got %v err=%v want %s", tc.effort, out["raccoon_thinking_level"], err, tc.want)
		}
	}
}

func TestDeepProviderCodeArtsCreditExhausted400AndStream(t *testing.T) {
	code, msg := parseProviderError([]byte(`{"error_code":"TM.00001050","error_msg":"积分已耗尽"}`))
	if code != "TM.00001050" || msg != "积分已耗尽" {
		t.Fatalf("parseProviderError got (%q, %q)", code, msg)
	}
	if !isCodeArtsCreditExhausted(code, msg) {
		t.Fatal("expected TM.00001050 to be recognized as credit exhausted")
	}
	if st := providerFailure(providerObject{"error_code": "TM.00001050", "error_msg": "积分已耗尽"}); st != 429 {
		t.Fatalf("providerFailure got %d, want 429", st)
	}
	if st := providerFailure(providerObject{"error_code": "TM.00009999", "error_msg": "credits exhausted"}); st != 429 {
		t.Fatalf("providerFailure default credit message got %d, want 429", st)
	}

	// HTTP 400 TM.00001050 -> mapped to 429 and cools down the account for ~10m.
	g, a := providerFixture(t, "codearts", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusBadRequest)
		io.WriteString(w, `{"error_code":"TM.00001050","error_msg":"积分已耗尽"}`)
	})
	g.deep = mediaEngine(t, mediaDB(t), "test")
	w := httptest.NewRecorder()
	body := providerInput(t, providerChatFixture)
	body["stream"] = true
	_, status, err := g.deepProvider(w, httptest.NewRequest("POST", "/", nil), a, "chat", body, "glm")
	if err == nil || status != http.StatusTooManyRequests {
		t.Fatalf("got status=%d err=%v, want 429", status, err)
	}
	if !strings.Contains(err.Error(), "积分已耗尽") {
		t.Fatalf("expected error_msg preserved, got %v", err)
	}
	cfg := dispatch.Config{
		Keys:     []dispatch.Key{{Enabled: true, Secret: "k", ID: "k"}},
		Accounts: []dispatch.Account{a},
	}
	if _, _, acqErr := g.deep.pool.Acquire(context.Background(), cfg, dispatch.Input{Secret: "k", Model: "glm", Realm: "codearts"}, nil); acqErr == nil {
		t.Fatal("expected account cooled down after HTTP 400 TM.00001050")
	}

	// Embedded SSE 200 error TM.00001050 -> mapped to 429 and cools down the account.
	g2, a2 := providerFixture(t, "codearts", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		io.WriteString(w, "data: {\"error_code\":\"TM.00001050\",\"error_msg\":\"积分已耗尽\"}\n\n")
	})
	g2.deep = mediaEngine(t, mediaDB(t), "test")
	w2 := httptest.NewRecorder()
	body2 := providerInput(t, providerChatFixture)
	body2["stream"] = true
	_, status2, err2 := g2.deepProvider(w2, httptest.NewRequest("POST", "/", nil), a2, "chat", body2, "glm")
	if err2 == nil || status2 != http.StatusTooManyRequests {
		t.Fatalf("stream got status=%d err=%v, want 429", status2, err2)
	}
	cfg2 := dispatch.Config{
		Keys:     []dispatch.Key{{Enabled: true, Secret: "k", ID: "k"}},
		Accounts: []dispatch.Account{a2},
	}
	if _, _, acqErr := g2.deep.pool.Acquire(context.Background(), cfg2, dispatch.Input{Secret: "k", Model: "glm", Realm: "codearts"}, nil); acqErr == nil {
		t.Fatal("expected account cooled down after embedded SSE TM.00001050")
	}

	// Named SSE event: error with TM.00001050 -> still maps to 429 and cools down.
	g3, a3 := providerFixture(t, "codearts", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		io.WriteString(w, "event: error\ndata: {\"error\":{\"code\":\"TM.00001050\",\"message\":\"积分已耗尽\"}}\n\n")
	})
	g3.deep = mediaEngine(t, mediaDB(t), "test")
	w3 := httptest.NewRecorder()
	body3 := providerInput(t, providerChatFixture)
	body3["stream"] = true
	_, status3, err3 := g3.deepProvider(w3, httptest.NewRequest("POST", "/", nil), a3, "chat", body3, "glm")
	if err3 == nil || status3 != http.StatusTooManyRequests {
		t.Fatalf("event:error got status=%d err=%v, want 429", status3, err3)
	}
	cfg3 := dispatch.Config{
		Keys:     []dispatch.Key{{Enabled: true, Secret: "k", ID: "k"}},
		Accounts: []dispatch.Account{a3},
	}
	if _, _, acqErr := g3.deep.pool.Acquire(context.Background(), cfg3, dispatch.Input{Secret: "k", Model: "glm", Realm: "codearts"}, nil); acqErr == nil {
		t.Fatal("expected account cooled down after SSE event:error TM.00001050")
	}

	// TM.00001041 is concurrent session limit (NOT credit exhaustion): maps to 429 without 10m account cooldown.
	if isCodeArtsCreditExhausted("TM.00001041", "并发会话上限") {
		t.Fatal("TM.00001041 must NOT be classified as credit exhaustion")
	}
	if !isCodeArtsConcurrency("TM.00001041", "") {
		t.Fatal("expected TM.00001041 recognized as concurrency limit")
	}
	g4, a4 := providerFixture(t, "codearts", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusBadRequest)
		io.WriteString(w, `{"error_code":"TM.00001041","error_msg":"并发会话已满"}`)
	})
	g4.deep = mediaEngine(t, mediaDB(t), "test")
	w4 := httptest.NewRecorder()
	body4 := providerInput(t, providerChatFixture)
	body4["stream"] = true
	_, status4, err4 := g4.deepProvider(w4, httptest.NewRequest("POST", "/", nil), a4, "chat", body4, "glm")
	if err4 == nil || status4 != http.StatusTooManyRequests {
		t.Fatalf("TM.00001041 got status=%d err=%v, want 429", status4, err4)
	}
	cfg4 := dispatch.Config{
		Keys:     []dispatch.Key{{Enabled: true, Secret: "k", ID: "k"}},
		Accounts: []dispatch.Account{a4},
	}
	if lease, _, acqErr := g4.deep.pool.Acquire(context.Background(), cfg4, dispatch.Input{Secret: "k", Model: "glm", Realm: "codearts"}, nil); acqErr != nil {
		t.Fatalf("TM.00001041 must NOT park whole account for 10m: %v", acqErr)
	} else {
		lease.Release(200)
	}
}
