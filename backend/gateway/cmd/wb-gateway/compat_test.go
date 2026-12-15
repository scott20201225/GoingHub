package main

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func TestCompatM23(t *testing.T) {
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		raw, _ := io.ReadAll(r.Body)
		if strings.Contains(string(raw), "encrypted_content") || strings.Contains(string(raw), "compaction_trigger") {
			t.Error("opaque item sent upstream")
		}
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: "+`{"choices":[{"delta":{"content":"answer"},"finish_reason":"stop"}],"usage":{"prompt_tokens":2,"completion_tokens":1,"total_tokens":3}}`+"\n\ndata: [DONE]\n\n")
	}))
	defer server.Close()
	g := newGateway(bootstrap{NativeRoutes: []string{"chat", "messages", "responses"}})
	defer g.upstream.CloseIdleConnections()
	defer g.transport.CloseIdleConnections()
	g.deep = mediaEngine(t, mediaDB(t), "compat")
	g.deep.standalone = true
	p := &deepPolicy{Default: "cn", Features: map[string]bool{"messages": true}, Aliases: map[string]string{"alias": "demo"}}
	p.Keys = []dispatch.Key{{Enabled: true, ID: "a", Secret: "fixture-a", Models: []string{"demo"}}, {Enabled: true, ID: "b", Secret: "fixture-b"}}
	p.Accounts = []dispatch.Account{{Enabled: true, UID: "fixture", Realm: "cn", URL: server.URL, Headers: map[string]string{"Authorization": "Bearer mock"}}}
	if !g.deep.install(p) {
		t.Fatal("install")
	}
	call := func(path, key, body string, status int) string {
		t.Helper()
		r := httptest.NewRequest("POST", path, strings.NewReader(body))
		r.Header.Set("X-Api-Key", key)
		w := httptest.NewRecorder()
		g.ServeHTTP(w, r)
		if w.Code != status {
			t.Fatalf("%s: %d %s", path, w.Code, w.Body.String())
		}
		return w.Body.String()
	}
	const count = "/v1/messages/count_tokens"
	const body = `{"model":"alias","messages":[{"role":"user","content":"你好"}]}`
	const a = "fixture-a"
	const b = "fixture-b"
	for path, req := range map[string]string{count: body, "/completions": `{"model":"alias","prompt":"hello"}`, "/responses/compact": `{"model":"alias","input":"hello"}`} {
		call(path, "invalid", req, 401)
		call(path, a, strings.Replace(req, "alias", "denied", 1), 403)
	}
	call(count, a, `{"model":"demo","messages":[]}`, 400)
	call("/u/fixture/messages/count_tokens", a, body, 200)
	tokens := providerInput(t, call("/messages/count_tokens/", a, body, 200))
	if chatNumber(tokens["input_tokens"]) < 1 || calls.Load() != 0 || g.deep.settled.Load() != 0 {
		t.Fatal("local estimate or admission")
	}
	legacy := providerInput(t, call("/v1/completions", b, `{"model":"demo","prompt":"hi","echo":true}`, 200))
	if legacy["object"] != "text_completion" || chatMap(chatList(legacy["choices"])[0])["text"] != "hianswer" {
		t.Fatal(legacy)
	}
	limited := *p
	limited.Keys = append([]dispatch.Key(nil), p.Keys...)
	limited.Keys[1].DailyTokens = 3
	if !g.deep.install(&limited) {
		t.Fatal("quota install")
	}
	call(count, b, body, 403)
	stream := call("/completions", a, `{"model":"demo","prompt":["p","q"],"stream":true,"stream_options":{"include_usage":true}}`, 200)
	if strings.Count(stream, "[DONE]") != 1 || strings.Count(stream, `"text":"answer"`) != 2 || !strings.Contains(stream, `"total_tokens":6`) || strings.Contains(stream, `"delta"`) {
		t.Fatal(stream)
	}
	compact := providerInput(t, call("/v1/responses/compact", a, `{"model":"demo","input":"start"}`, 200))
	items := chatList(compact["output"])
	if len(items) != 1 || chatMap(items[0])["type"] != "compaction" || compact["output_text"] != "" {
		t.Fatal(compact)
	}
	replay, _ := json.Marshal(protocolObject{"model": "demo", "input": append(items, "next")})
	call("/responses", b, string(replay), 400)
	call("/u/fixture/responses", a, string(replay), 400)
	call("/responses", a, string(replay), 200)
	previous, _ := json.Marshal(protocolObject{"model": "demo", "previous_response_id": compact["id"], "input": "next"})
	call("/responses/compact", b, string(previous), 400)
	call("/responses/compact", a, string(previous), 200)
	events := call("/v1/responses", a, `{"model":"demo","stream":true,"input":["hello",{"type":"compaction_trigger"}]}`, 200)
	if strings.Count(events, "event: response.output_item.done") != 1 || strings.Contains(events, "output_item.added") || !strings.Contains(events, "event: response.completed") || strings.Contains(events, "answer") {
		t.Fatal(events)
	}
	if calls.Load() != 7 {
		t.Fatal(calls.Load())
	}
}
