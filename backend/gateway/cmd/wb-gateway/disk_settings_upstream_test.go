package main

import (
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func TestDiskSettingsUpstreamTimeouts(t *testing.T) {
	diskSettingsEnv(t)

	// Missing upstream block uses wb_settings.py defaults: 120s header, 300s idle/body.
	var p deepPolicy
	if err := diskSettings([]byte(`{"api_keys":[]}`), &p); err != nil {
		t.Fatal(err)
	}
	if p.Upstream.headerMS() != 120000 || p.Upstream.idleMS("deepseek-v4.1-flash", "max") != 300000 || p.Upstream.bodyMS("deepseek-v4.1-flash", "max") != 300000 {
		t.Fatalf("unexpected defaults: header=%d idle=%d body=%d",
			p.Upstream.headerMS(), p.Upstream.idleMS("deepseek-v4.1-flash", "max"), p.Upstream.bodyMS("deepseek-v4.1-flash", "max"))
	}

	// Custom idle timeout is preserved when body_timeout_seconds stays at default 300 with no overrides.
	if err := diskSettings([]byte(`{"api_keys":[],"upstream":{"header_timeout_seconds":150,"idle_timeout_seconds":600,"body_timeout_seconds":300}}`), &p); err != nil {
		t.Fatal(err)
	}
	if p.Upstream.headerMS() != 150000 || p.Upstream.idleMS("demo", "") != 600000 || p.Upstream.bodyMS("demo", "") != 300000 {
		t.Fatalf("unexpected custom idle: header=%d idle=%d body=%d",
			p.Upstream.headerMS(), p.Upstream.idleMS("demo", ""), p.Upstream.bodyMS("demo", ""))
	}

	// Explicit body overrides follow model|effort > model > effort > base, case-insensitive, stripping -sg/-cn.
	const raw = `{"api_keys":[],"upstream":{
		"header_timeout_seconds":15.0,
		"idle_timeout_seconds":600,
		"body_timeout_seconds":240,
		"body_timeout_by_effort":{"high":420},
		"body_timeout_by_model":{"hy4flash-free":180},
		"body_timeout_by_model_effort":{"hy4flash-free|max":600}
	}}`
	if err := diskSettings([]byte(raw), &p); err != nil {
		t.Fatal(err)
	}
	if p.Upstream.headerMS() != 15000 {
		t.Fatalf("headerMS=%d want 15000", p.Upstream.headerMS())
	}
	if got := p.Upstream.bodyMS("HY4FLASH-FREE-SG", "MAX"); got != 600000 {
		t.Fatalf("model|effort bodyMS=%d want 600000", got)
	}
	if got := p.Upstream.bodyMS("hy4flash-free-cn", "low"); got != 180000 {
		t.Fatalf("model bodyMS=%d want 180000", got)
	}
	if got := p.Upstream.bodyMS("other", "high"); got != 420000 {
		t.Fatalf("effort bodyMS=%d want 420000", got)
	}
	if got := p.Upstream.bodyMS("other", "low"); got != 240000 {
		t.Fatalf("base bodyMS=%d want 240000", got)
	}
	// With body overrides / non-300 body timeout, stream idle follows body timeout.
	if got := p.Upstream.idleMS("hy4flash-free", "max"); got != 600000 {
		t.Fatalf("idleMS with overrides=%d want 600000", got)
	}
	if got := p.Upstream.idleMS("other", "low"); got != 240000 {
		t.Fatalf("idleMS with explicit non-default body=%d want 240000", got)
	}

	// Non-object upstream fails closed without clobbering existing policy.
	if err := diskSettings([]byte(`{"api_keys":[],"upstream":"bad"}`), &p); err == nil {
		t.Fatal("expected error for non-object upstream")
	}
	if p.Upstream.headerMS() != 15000 {
		t.Fatal("policy mutated on invalid upstream")
	}
}

func TestDeepEngineAppliesPolicyHeaderTimeout(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		io.Copy(io.Discard, r.Body)
		select {
		case <-time.After(80 * time.Millisecond):
		case <-r.Context().Done():
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: "+`{"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`+"\n\ndata: [DONE]\n\n")
	}))
	defer server.Close()

	run := func(headerSec float64) (int, bool, int) {
		g := newGateway(bootstrap{Token: "local", Epoch: "test", Internal: "http://127.0.0.1:1", NativeRoutes: []string{"chat"}})
		defer g.transport.CloseIdleConnections()
		defer g.upstream.CloseIdleConnections()
		g.deep = mediaEngine(t, mediaDB(t), "test")
		g.deep.standalone = true
		file := filepath.Join(t.TempDir(), "settings.json")
		p := &deepPolicy{
			Settings: file,
			Default:  "cn",
			Upstream: deepUpstreamTimeouts{HeaderSeconds: headerSec, IdleSeconds: 5, BodySeconds: 5},
		}
		p.Digest = saveAuthority(t, file, map[string]float64{"header_timeout_seconds": headerSec})
		p.Limit, p.WaitMS = 4, 2000
		p.Keys = []dispatch.Key{{Enabled: true, Secret: "synthetic", ID: "key"}}
		p.Accounts = []dispatch.Account{
			{Enabled: true, UID: "account-1", Realm: "cn", URL: server.URL, Headers: map[string]string{"Authorization": "Bearer mock-1"}},
			{Enabled: true, UID: "account-2", Realm: "cn", URL: server.URL, Headers: map[string]string{"Authorization": "Bearer mock-2"}},
		}
		if !g.deep.install(p) {
			t.Fatal("install failed")
		}
		req := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"demo","messages":[{"role":"user","content":"hi"}]}`))
		req.Header.Set("Authorization", "Bearer synthetic")
		rec := httptest.NewRecorder()
		g.deepRequest(rec, req, "chat")
		_, unresolved, err := g.deep.store.Counts()
		if err != nil {
			t.Fatal(err)
		}
		return rec.Code, g.deep.blocked.Load(), unresolved
	}

	// Larger configured header timeout succeeds without blocking the ledger.
	if code, blocked, unresolved := run(2.0); code != 200 || blocked || unresolved != 0 {
		t.Fatalf("expected 200/unblocked with 2s header timeout; got code=%d blocked=%t unresolved=%d", code, blocked, unresolved)
	}

	// Tighter configured header timeout returns 504 for that request without blocking the whole gateway.
	if code, blocked, unresolved := run(0.02); code != 504 || blocked || unresolved != 0 {
		t.Fatalf("expected 504/unblocked with 20ms header timeout; got code=%d blocked=%t unresolved=%d", code, blocked, unresolved)
	}
}

func TestDeepEnginePreHeaderTransportErrorDoesNotBlockGateway(t *testing.T) {
	calls := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		io.Copy(io.Discard, r.Body)
		if calls == 1 {
			if hj, ok := w.(http.Hijacker); ok {
				if conn, _, err := hj.Hijack(); err == nil {
					conn.Close()
					return
				}
			}
		}
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: "+`{"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`+"\n\ndata: [DONE]\n\n")
	}))
	defer server.Close()

	g := newGateway(bootstrap{Token: "local", Epoch: "test", Internal: "http://127.0.0.1:1", NativeRoutes: []string{"chat"}})
	defer g.transport.CloseIdleConnections()
	defer g.upstream.CloseIdleConnections()
	g.deep = mediaEngine(t, mediaDB(t), "test")
	g.deep.standalone = true
	file := filepath.Join(t.TempDir(), "settings.json")
	p := &deepPolicy{
		Settings: file,
		Default:  "cn",
		Upstream: defaultUpstreamTimeouts(),
	}
	p.Digest = saveAuthority(t, file, map[string]int{"v": 1})
	p.Limit, p.WaitMS = 4, 2000
	p.Keys = []dispatch.Key{{Enabled: true, Secret: "synthetic", ID: "key"}}
	p.Accounts = []dispatch.Account{
		{Enabled: true, UID: "account-1", Realm: "cn", URL: server.URL, Headers: map[string]string{"Authorization": "Bearer mock-1"}},
		{Enabled: true, UID: "account-2", Realm: "cn", URL: server.URL, Headers: map[string]string{"Authorization": "Bearer mock-2"}},
	}
	if !g.deep.install(p) {
		t.Fatal("install failed")
	}

	req1 := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"demo","messages":[{"role":"user","content":"hi"}]}`))
	req1.Header.Set("Authorization", "Bearer synthetic")
	rec1 := httptest.NewRecorder()
	g.deepRequest(rec1, req1, "chat")
	_, unresolved, err := g.deep.store.Counts()
	if err != nil {
		t.Fatal(err)
	}
	if rec1.Code != 502 || g.deep.blocked.Load() || unresolved != 0 {
		t.Fatalf("expected 502/unblocked on pre-header disconnect; got code=%d blocked=%t unresolved=%d", rec1.Code, g.deep.blocked.Load(), unresolved)
	}

	// Gateway remains unblocked and serves subsequent requests normally.
	req2 := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"demo","messages":[{"role":"user","content":"hi again"}]}`))
	req2.Header.Set("Authorization", "Bearer synthetic")
	rec2 := httptest.NewRecorder()
	g.deepRequest(rec2, req2, "chat")
	if rec2.Code != 200 || g.deep.blocked.Load() {
		t.Fatalf("expected follow-up request 200; got code=%d blocked=%t", rec2.Code, g.deep.blocked.Load())
	}
}

func TestAdminClearUnresolvedUnblocksDeepEngine(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: "+`{"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`+"\n\ndata: [DONE]\n\n")
	}))
	defer server.Close()

	g := newGateway(bootstrap{Token: "local-secret", Epoch: "test", Internal: "http://127.0.0.1:1", NativeRoutes: []string{"chat"}})
	defer g.transport.CloseIdleConnections()
	defer g.upstream.CloseIdleConnections()
	g.deep = mediaEngine(t, mediaDB(t), "test")
	g.deep.standalone = true
	file := filepath.Join(t.TempDir(), "settings.json")
	p := &deepPolicy{Settings: file, Default: "cn", Upstream: defaultUpstreamTimeouts()}
	p.Digest = saveAuthority(t, file, map[string]int{"v": 1})
	p.Limit, p.WaitMS = 4, 2000
	p.Keys = []dispatch.Key{{Enabled: true, Secret: "synthetic", ID: "key"}}
	p.Accounts = []dispatch.Account{{Enabled: true, UID: "account-1", Realm: "cn", URL: server.URL, Headers: map[string]string{"Authorization": "Bearer mock-1"}}}
	if !g.deep.install(p) {
		t.Fatal("install failed")
	}

	if err := g.deep.store.Begin("stuck-req"); err != nil {
		t.Fatal(err)
	}
	if err := g.deep.store.Unresolved("stuck-req"); err != nil {
		t.Fatal(err)
	}
	g.deep.blocked.Store(true)

	req := httptest.NewRequest("POST", "/clear-unresolved", strings.NewReader(`{"epoch":"test"}`))
	req.Header.Set(tokenHeader, "local-secret")
	req.Header.Set(epochHeader, "test")
	rec := httptest.NewRecorder()
	g.admin(rec, req)
	if rec.Code != 200 || g.deep.blocked.Load() {
		t.Fatalf("expected 200 and unblocked after /clear-unresolved; got code=%d body=%s blocked=%t", rec.Code, rec.Body.String(), g.deep.blocked.Load())
	}
	if !strings.Contains(rec.Body.String(), `"cleared":1`) {
		t.Fatalf("expected cleared:1 in response, got %s", rec.Body.String())
	}
	_, unresolved, err := g.deep.store.Counts()
	if err != nil || unresolved != 0 {
		t.Fatalf("expected 0 unresolved after clear, got %d (%v)", unresolved, err)
	}

	chatReq := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"demo","messages":[{"role":"user","content":"hi"}]}`))
	chatReq.Header.Set("Authorization", "Bearer synthetic")
	chatRec := httptest.NewRecorder()
	g.deepRequest(chatRec, chatReq, "chat")
	if chatRec.Code != 200 || g.deep.blocked.Load() {
		t.Fatalf("expected unblocked follow-up request 200; got code=%d blocked=%t", chatRec.Code, g.deep.blocked.Load())
	}
}
