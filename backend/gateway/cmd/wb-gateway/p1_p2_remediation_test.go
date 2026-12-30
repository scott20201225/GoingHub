package main

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func TestPrintedCallStringFalseAttr(t *testing.T) {
	body := `<parameter name="code" string="true">x=1</parameter>` +
		`<parameter name="timeout" string="false">30</parameter>` +
		`<parameter name="dry" string="false">false</parameter>`
	call := printedCall("run_code", body)
	if call == nil {
		t.Fatal("printedCall returned nil")
	}
	fn := chatMap(call["function"])
	var args map[string]any
	if err := json.Unmarshal([]byte(chatString(fn["arguments"])), &args); err != nil {
		t.Fatalf("invalid args json: %v raw=%s", err, fn["arguments"])
	}
	if args["code"] != "x=1" {
		t.Fatalf("code=%#v want string", args["code"])
	}
	if args["timeout"] != float64(30) {
		t.Fatalf("timeout=%#v want 30", args["timeout"])
	}
	if args["dry"] != false {
		t.Fatalf("dry=%#v want false", args["dry"])
	}
}

func TestProviderStreamThinkingExtraction(t *testing.T) {
	p := &providerStream{realm: "cn", status: 200}
	obj := providerObject{
		"choices": []any{providerObject{
			"index":         0,
			"delta":         providerObject{"content": "<thinking>plan carefully</thinking>hello"},
			"finish_reason": "stop",
		}},
	}
	chunk, stop, err := p.chunk(obj)
	if err != nil || stop {
		t.Fatalf("unexpected err=%v stop=%v", err, stop)
	}
	delta := chatMap(chatMap(chatList(chunk["choices"])[0])["delta"])
	if chatString(delta["reasoning_content"]) != "plan carefully" {
		t.Fatalf("reasoning=%q want plan carefully", chatString(delta["reasoning_content"]))
	}
	if chatString(delta["content"]) != "hello" {
		t.Fatalf("content=%q want hello", chatString(delta["content"]))
	}
}

func TestCreditScheduleExcludesPointUnit(t *testing.T) {
	now := time.Now()
	raw := []byte(`{"remain":164,"used":436,"total":600,"packages":[` +
		`{"unit":"point","remain":15000,"days_left":0.5,"status":0},` +
		`{"unit":"credits","remain":40,"days_left":5,"status":0}]}`)
	s := creditSchedule(raw, now, 7, 0, false)
	if s.Until <= 0 {
		t.Fatal("expected credits package to enter expiring schedule")
	}
	// If point pack were included, 15000 at 0.5d would dominate; verify with only point pack it's excluded.
	rawPoint := []byte(`{"remain":15000,"used":0,"total":15000,"packages":[{"unit":"point","remain":15000,"days_left":0.5,"status":0}]}`)
	sp := creditSchedule(rawPoint, now, 7, 0, false)
	if sp.Until > 0 || sp.TodayUntil > 0 || sp.Weight > 0 {
		t.Fatalf("point unit must be excluded from creditSchedule: %+v", sp)
	}
}

func TestDeepEngine11153AfterToolsRescueAndSameAccount(t *testing.T) {
	var calls atomic.Int64
	var sawRepaired atomic.Bool
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := calls.Add(1)
		var body map[string]any
		_ = json.NewDecoder(r.Body).Decode(&body)
		msgs, _ := body["messages"].([]any)
		foundEmpty := false
		for i := 0; i+1 < len(msgs); i++ {
			m, _ := msgs[i].(map[string]any)
			nxt, _ := msgs[i+1].(map[string]any)
			if m["role"] == "tool" && nxt["role"] == "assistant" && nxt["content"] == "" {
				foundEmpty = true
				break
			}
		}
		if n == 1 || !foundEmpty {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusBadRequest)
			_, _ = w.Write([]byte(`{"code":11153,"msg":"messages must end with a user message"}`))
			return
		}
		sawRepaired.Store(true)
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = w.Write([]byte("data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"ok\"},\"finish_reason\":\"stop\"}],\"usage\":{\"prompt_tokens\":1,\"completion_tokens\":1,\"total_tokens\":2}}\n\n"))
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	defer srv.Close()

	g := newGateway(bootstrap{Token: "local", Epoch: "test", Internal: "http://127.0.0.1:1", NativeRoutes: []string{"chat"}})
	defer g.transport.CloseIdleConnections()
	defer g.closeUpstreamIdle()
	g.deep = mediaEngine(t, mediaDB(t), "test")
	g.deep.standalone = true
	file := filepath.Join(t.TempDir(), "settings.json")
	p := &deepPolicy{Settings: file, Default: "cn", Upstream: defaultUpstreamTimeouts()}
	p.Digest = saveAuthority(t, file, map[string]int{"v": 1})
	p.Limit, p.WaitMS = 4, 2000
	p.Keys = []dispatch.Key{{Enabled: true, Secret: "test-key", ID: "key"}}
	p.Accounts = []dispatch.Account{
		{Enabled: true, UID: "u1", Realm: "cn", URL: srv.URL, Models: []string{"deepseek-v4.1-flash"}, Headers: map[string]string{"Authorization": "Bearer t1"}},
	}
	g.deep.policy.Store(p)

	payload := `{"model":"deepseek-v4.1-flash","messages":[{"role":"user","content":"hi"},{"role":"assistant","content":"","tool_calls":[{"id":"c1","type":"function","function":{"name":"f","arguments":"{}"}}]},{"role":"tool","tool_call_id":"c1","content":"ok"},{"role":"user","content":"go"}]}`
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader([]byte(payload)))
	req.Header.Set("Authorization", "Bearer test-key")
	req.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	g.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK || !sawRepaired.Load() || calls.Load() != 2 {
		t.Fatalf("expected 11153 rescue retry on same account: code=%d calls=%d repaired=%v body=%s", rec.Code, calls.Load(), sawRepaired.Load(), rec.Body.String())
	}
	if !g.deep.hasAfterToolsMemory("u1", "deepseek-v4.1-flash") {
		t.Fatal("expected after-tools memory recorded for u1")
	}
}

func TestDeepEngineBare500NoCooldown(t *testing.T) {
	var calls atomic.Int64
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		w.WriteHeader(http.StatusInternalServerError)
		_, _ = w.Write([]byte("internal error"))
	}))
	defer srv.Close()

	g := newGateway(bootstrap{Token: "local", Epoch: "test", Internal: "http://127.0.0.1:1", NativeRoutes: []string{"chat"}})
	defer g.transport.CloseIdleConnections()
	defer g.closeUpstreamIdle()
	g.deep = mediaEngine(t, mediaDB(t), "test")
	g.deep.standalone = true
	file := filepath.Join(t.TempDir(), "settings.json")
	p := &deepPolicy{Settings: file, Default: "cn", Upstream: defaultUpstreamTimeouts()}
	p.Digest = saveAuthority(t, file, map[string]int{"v": 1})
	p.Limit, p.WaitMS = 4, 2000
	p.Keys = []dispatch.Key{{Enabled: true, Secret: "test-key", ID: "key"}}
	p.Accounts = []dispatch.Account{
		{Enabled: true, UID: "u500", Realm: "cn", URL: srv.URL, Models: []string{"deepseek-v4.1-flash"}, Headers: map[string]string{"Authorization": "Bearer t500"}},
	}
	g.deep.policy.Store(p)
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader([]byte(`{"model":"deepseek-v4.1-flash","messages":[{"role":"user","content":"hi"}]}`)))
	req.Header.Set("Authorization", "Bearer test-key")
	req.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	g.ServeHTTP(rec, req)
	if rec.Code != http.StatusInternalServerError {
		t.Fatalf("code=%d want 500, body=%s", rec.Code, rec.Body.String())
	}
	if strings.Contains(rec.Body.String(), "cooldown") {
		t.Fatalf("unexpected cooldown message: %s", rec.Body.String())
	}
}
