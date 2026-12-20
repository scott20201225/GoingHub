package main

import (
	"database/sql"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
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

func TestDeepEngineAuthBeforeBlockAndFreeModelAllowed(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		io.Copy(io.Discard, r.Body)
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
	p := &deepPolicy{Settings: file, Default: "cn", Upstream: defaultUpstreamTimeouts()}
	p.Digest = saveAuthority(t, file, map[string]int{"v": 1})
	p.Limit, p.WaitMS = 4, 2000
	p.Keys = []dispatch.Key{{Enabled: true, Secret: "synthetic", ID: "key"}}
	p.FreeModels = []string{"deepseek-v4.1-flash"}
	p.Accounts = []dispatch.Account{{Enabled: true, UID: "account-1", Realm: "cn", URL: server.URL, Headers: map[string]string{"Authorization": "Bearer mock-1"}, Models: []string{"demo", "hy4flash-free", "deepseek-v4.1-flash"}}}
	if !g.deep.install(p) {
		t.Fatal("install failed")
	}
	if err := g.deep.store.Begin("stuck-real"); err != nil {
		t.Fatal(err)
	}
	if err := g.deep.store.Unresolved("stuck-real"); err != nil {
		t.Fatal(err)
	}
	g.deep.blocked.Store(true)

	// Missing / wrong API key must report 401 even when ledger is blocked.
	reqNoKey := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"demo","messages":[{"role":"user","content":"hi"}]}`))
	recNoKey := httptest.NewRecorder()
	g.deepRequest(recNoKey, reqNoKey, "chat")
	if recNoKey.Code != 401 {
		t.Fatalf("expected 401 for missing key while blocked, got %d", recNoKey.Code)
	}
	reqBadKey := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"demo","messages":[{"role":"user","content":"hi"}]}`))
	reqBadKey.Header.Set("Authorization", "Bearer wrong")
	recBadKey := httptest.NewRecorder()
	g.deepRequest(recBadKey, reqBadKey, "chat")
	if recBadKey.Code != 401 {
		t.Fatalf("expected 401 for wrong key while blocked, got %d", recBadKey.Code)
	}

	// Paid model is still blocked with 503 + Retry-After when strict block is active.
	reqPaid := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"demo","messages":[{"role":"user","content":"hi"}]}`))
	reqPaid.Header.Set("Authorization", "Bearer synthetic")
	recPaid := httptest.NewRecorder()
	g.deepRequest(recPaid, reqPaid, "chat")
	if recPaid.Code != 503 {
		t.Fatalf("expected 503 for paid model while blocked, got %d", recPaid.Code)
	}
	if recPaid.Header().Get("Retry-After") != "5" {
		t.Fatalf("expected Retry-After: 5 on blocked 503, got %q", recPaid.Header().Get("Retry-After"))
	}

	// Free models (hardcoded and catalog FreeModels) must return 200 even while blocked + unresolved.
	for _, freeModel := range []string{"hy4flash-free", "deepseek-v4.1-flash"} {
		reqFree := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"`+freeModel+`","messages":[{"role":"user","content":"hi"}]}`))
		reqFree.Header.Set("Authorization", "Bearer synthetic")
		recFree := httptest.NewRecorder()
		g.deepRequest(recFree, reqFree, "chat")
		if recFree.Code != 200 {
			t.Fatalf("expected 200 for free model %s while blocked, got %d body=%s", freeModel, recFree.Code, recFree.Body.String())
		}
	}
}

func TestDeepEngineLightweightInterruptedDoesNotBlockGateway(t *testing.T) {
	for _, standalone := range []bool{false, true} {
		t.Run(fmt.Sprintf("standalone=%v", standalone), func(t *testing.T) {
			var calls int
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				io.Copy(io.Discard, r.Body)
				calls++
				w.Header().Set("Content-Type", "text/event-stream")
				if calls == 1 {
					// First request interrupts abruptly with no usage or [DONE].
					io.WriteString(w, "data: "+`{"choices":[{"delta":{"content":"partial"},"finish_reason":null}]}`+"\n\n")
					if fl, ok := w.(http.Flusher); ok {
						fl.Flush()
					}
					if hj, ok := w.(http.Hijacker); ok {
						if conn, _, err := hj.Hijack(); err == nil {
							conn.Close()
						}
					}
					return
				}
				io.WriteString(w, "data: "+`{"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`+"\n\ndata: [DONE]\n\n")
			}))
			defer server.Close()

			g := newGateway(bootstrap{Token: "local", Epoch: "test", Internal: "http://127.0.0.1:1", NativeRoutes: []string{"chat"}})
			defer g.transport.CloseIdleConnections()
			defer g.upstream.CloseIdleConnections()
			g.deep = mediaEngine(t, mediaDB(t), "test")
			g.deep.standalone = standalone
			file := filepath.Join(t.TempDir(), "settings.json")
			p := &deepPolicy{Settings: file, Default: "cn", Upstream: defaultUpstreamTimeouts()}
			p.Digest = saveAuthority(t, file, map[string]int{"v": 1})
			if !standalone {
				p.ValidUntil = time.Now().Add(time.Hour).Unix()
			}
			p.Limit, p.WaitMS = 4, 2000
			p.Keys = []dispatch.Key{{Enabled: true, Secret: "synthetic", ID: "key"}}
			p.Accounts = []dispatch.Account{
				{Enabled: true, UID: "account-1", Realm: "cn", URL: server.URL, Headers: map[string]string{"Authorization": "Bearer mock-1"}},
				{Enabled: true, UID: "account-2", Realm: "cn", URL: server.URL, Headers: map[string]string{"Authorization": "Bearer mock-2"}},
			}
			if !g.deep.install(p) {
				t.Fatal("install failed")
			}
			req := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"demo","stream":true,"messages":[{"role":"user","content":"hi"}]}`))
			req.Header.Set("Authorization", "Bearer synthetic")
			rec := httptest.NewRecorder()
			g.deepRequest(rec, req, "chat")
			if g.deep.blocked.Load() {
				t.Fatal("lightweight mode must not globally block gateway after mid-stream interruption")
			}
			_, unresolved, err := g.deep.store.Counts()
			if err != nil {
				t.Fatal(err)
			}
			if unresolved != 0 {
				t.Fatalf("expected 0 hybrid_unresolved in lightweight mode, got %d", unresolved)
			}
			if !standalone {
				if !strings.Contains(rec.Body.String(), "upstream interrupted; usage pending review") {
					t.Fatalf("expected unresolved SSE error in lightweight hybrid mode, got code=%d body=%s", rec.Code, rec.Body.String())
				}
			}
			// Follow-up request must still succeed.
			req2 := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"demo","stream":true,"messages":[{"role":"user","content":"hi again"}]}`))
			req2.Header.Set("Authorization", "Bearer synthetic")
			rec2 := httptest.NewRecorder()
			g.deepRequest(rec2, req2, "chat")
			if rec2.Code != 200 || g.deep.blocked.Load() {
				t.Fatalf("expected follow-up 200 and unblocked; got code=%d blocked=%t body=%s", rec2.Code, g.deep.blocked.Load(), rec2.Body.String())
			}
		})
	}
}

func TestQueryKeyTransportAndDeepSecretAndStrictEnv(t *testing.T) {
	// deepSecret supports ?api_key= and ?api-key=
	req1 := httptest.NewRequest("POST", "/v1/chat/completions?api_key=sk-1", nil)
	if got := deepSecret(req1); got != "sk-1" {
		t.Fatalf("deepSecret api_key=%q", got)
	}
	req2 := httptest.NewRequest("POST", "/v1/chat/completions?API-KEY=sk-2", nil)
	if got := deepSecret(req2); got != "sk-2" {
		t.Fatalf("deepSecret API-KEY=%q", got)
	}

	// tryNative handles uppercase ?KEY= and does not mutate r.Header on fallback.
	g := newGateway(bootstrap{Token: "local", Epoch: "test", Internal: "http://127.0.0.1:1", NativeRoutes: []string{"chat"}})
	defer g.transport.CloseIdleConnections()
	defer g.upstream.CloseIdleConnections()
	r := httptest.NewRequest("POST", "/v1/chat/completions?KEY=sk-q&realm=intl", strings.NewReader(`{"model":"demo","messages":[]}`))
	r.Header.Set("Content-Type", "text/plain") // force fallback to content_type after query parsing
	reason := g.tryNative(streamWriter{httptest.NewRecorder()}, r, "chat")
	if reason != "content_type" {
		t.Fatalf("expected content_type fallback, got %q", reason)
	}
	if r.Header.Get("Authorization") != "" || r.Header.Get("X-Realm") != "" {
		t.Fatalf("tryNative must not mutate original request headers on fallback: auth=%q realm=%q", r.Header.Get("Authorization"), r.Header.Get("X-Realm"))
	}

	// diskSettings honors WB_GATEWAY_STRICT_SETTLEMENT env var.
	t.Setenv("WB_GATEWAY_STRICT_SETTLEMENT", "1")
	file := filepath.Join(t.TempDir(), "settings.json")
	raw := []byte(`{"api_keys":[{"id":"k1","key":"sk-1","enabled":true}],"strict_settlement":false}`)
	p := &deepPolicy{Settings: file}
	if err := diskSettings(raw, p); err != nil {
		t.Fatalf("diskSettings failed: %v", err)
	}
	if !p.StrictSettlement {
		t.Fatal("expected WB_GATEWAY_STRICT_SETTLEMENT=1 to override strict_settlement=false")
	}
	t.Setenv("WB_GATEWAY_STRICT_SETTLEMENT", "0")
	raw2 := []byte(`{"api_keys":[{"id":"k1","key":"sk-1","enabled":true}],"strict_settlement":true}`)
	p2 := &deepPolicy{Settings: file}
	if err := diskSettings(raw2, p2); err != nil {
		t.Fatalf("diskSettings failed: %v", err)
	}
	if p2.StrictSettlement {
		t.Fatal("expected WB_GATEWAY_STRICT_SETTLEMENT=0 to override strict_settlement=true")
	}

	// Malformed query string fails closed in both deepSecret and tryNative.
	reqBadQuery := httptest.NewRequest("POST", "/v1/chat/completions?key=sk-1&bad=%ZZ", strings.NewReader(`{"model":"demo","messages":[]}`))
	if got := deepSecret(reqBadQuery); got != "" {
		t.Fatalf("deepSecret must reject malformed query, got %q", got)
	}
	if reason := g.tryNative(streamWriter{httptest.NewRecorder()}, reqBadQuery, "chat"); reason != "request_shape" {
		t.Fatalf("tryNative must reject malformed query with request_shape, got %q", reason)
	}

	// Conflicting secondary credential header alongside matching Authorization + ?key= must delegate.
	reqConflict := httptest.NewRequest("POST", "/v1/chat/completions?key=sk-1", strings.NewReader(`{"model":"demo","messages":[]}`))
	reqConflict.Header.Set("Authorization", "Bearer sk-1")
	reqConflict.Header.Set("X-Api-Key", "sk-other")
	reqConflict.Header.Set("Content-Type", "text/plain")
	if reason := g.tryNative(streamWriter{httptest.NewRecorder()}, reqConflict, "chat"); reason != "request_shape" {
		t.Fatalf("tryNative must reject conflicting X-Api-Key with request_shape, got %q", reason)
	}

	// Empty duplicate ?REALM= alongside ?realm=intl must be deterministic (not map-order dependent).
	for i := 0; i < 20; i++ {
		reqRealm := httptest.NewRequest("POST", "/v1/chat/completions?key=sk-1&realm=intl&REALM=", strings.NewReader(`{"model":"demo","messages":[]}`))
		reqRealm.Header.Set("Content-Type", "text/plain")
		if reason := g.tryNative(streamWriter{httptest.NewRecorder()}, reqRealm, "chat"); reason != "content_type" {
			t.Fatalf("iter %d: expected content_type fallback for empty duplicate REALM, got %q", i, reason)
		}
	}
}

func TestGeminiQueryKeyVariants(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		io.Copy(io.Discard, r.Body)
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
	p := &deepPolicy{Settings: file, Default: "cn", Upstream: defaultUpstreamTimeouts()}
	p.Digest = saveAuthority(t, file, map[string]int{"v": 1})
	p.Limit, p.WaitMS = 4, 2000
	p.Keys = []dispatch.Key{{Enabled: true, Secret: "synthetic", ID: "key"}}
	p.Accounts = []dispatch.Account{{Enabled: true, UID: "account-1", Realm: "cn", URL: server.URL, Headers: map[string]string{"Authorization": "Bearer mock-1"}, Models: []string{"hy4flash-free"}}}
	if !g.deep.install(p) {
		t.Fatal("install failed")
	}

	for _, target := range []string{
		"/v1beta/models/hy4flash-free:generateContent?KEY=synthetic",
		"/v1beta/models/hy4flash-free:generateContent?api_key=synthetic",
		"/v1beta/models/hy4flash-free:generateContent?api-key=synthetic",
		"/v1beta/models/hy4flash-free:streamGenerateContent?api_key=synthetic&alt=sse",
	} {
		req := httptest.NewRequest("POST", target, strings.NewReader(`{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`))
		rec := httptest.NewRecorder()
		if !g.deepServe(rec, req) {
			t.Fatalf("%s: expected deepServe to handle Gemini route", target)
		}
		if rec.Code != 200 {
			t.Fatalf("%s: expected 200, got %d body=%s", target, rec.Code, rec.Body.String())
		}
	}
}

func TestFreeModelRealmUnifiedDiskAndCompatRetryAfter(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		io.Copy(io.Discard, r.Body)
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
		Settings:          file,
		Default:           "cn",
		Upstream:          defaultUpstreamTimeouts(),
		FreeModels:        []string{"deepseek-v4.1-flash", "hy4flash-free"},
		FreeModelsByRealm: map[string][]string{"cn": {"deepseek-v4.1-flash", "hy4flash-free"}, "intl": {"hy4flash-free"}},
	}
	p.UnifiedModelsEnabled = true
	p.UnifiedModels = map[string]map[string]string{
		"uni-free": {"cn": "hy4flash-free"},
	}
	p.Digest = saveAuthority(t, file, map[string]int{"v": 1})
	p.Limit, p.WaitMS = 4, 2000
	p.Keys = []dispatch.Key{{Enabled: true, Secret: "synthetic", ID: "key"}}
	p.Accounts = []dispatch.Account{
		{Enabled: true, UID: "cn-1", Realm: "cn", URL: server.URL, Headers: map[string]string{"Authorization": "Bearer mock-cn"}, Models: []string{"deepseek-v4.1-flash", "hy4flash-free"}},
		{Enabled: true, UID: "intl-1", Realm: "intl", URL: server.URL, Headers: map[string]string{"Authorization": "Bearer mock-intl"}, Models: []string{"deepseek-v4.1-flash", "hy4flash-free"}},
	}
	if !g.deep.install(p) {
		t.Fatal("install failed")
	}
	if err := g.deep.store.Begin("stuck-realm"); err != nil {
		t.Fatal(err)
	}
	if err := g.deep.store.Unresolved("stuck-realm"); err != nil {
		t.Fatal(err)
	}
	g.deep.blocked.Store(true)

	// deepseek-v4.1-flash is free on cn (200) but paid on intl (503 + Retry-After: 5).
	reqCN := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"deepseek-v4.1-flash","messages":[{"role":"user","content":"hi"}]}`))
	reqCN.Header.Set("Authorization", "Bearer synthetic")
	reqCN.Header.Set("X-Realm", "cn")
	recCN := httptest.NewRecorder()
	g.deepRequest(recCN, reqCN, "chat")
	if recCN.Code != 200 {
		t.Fatalf("expected 200 for cn free model, got %d body=%s", recCN.Code, recCN.Body.String())
	}

	reqIntl := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"deepseek-v4.1-flash","messages":[{"role":"user","content":"hi"}]}`))
	reqIntl.Header.Set("Authorization", "Bearer synthetic")
	reqIntl.Header.Set("X-Realm", "intl")
	recIntl := httptest.NewRecorder()
	g.deepRequest(recIntl, reqIntl, "chat")
	if recIntl.Code != 503 || recIntl.Header().Get("Retry-After") != "5" {
		t.Fatalf("expected 503+Retry-After:5 for intl paid model, got code=%d retry=%q", recIntl.Code, recIntl.Header().Get("Retry-After"))
	}

	// Unified model name resolving to a free model succeeds on both /v1/chat/completions and /v1/completions.
	reqUni := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"uni-free","messages":[{"role":"user","content":"hi"}]}`))
	reqUni.Header.Set("Authorization", "Bearer synthetic")
	recUni := httptest.NewRecorder()
	g.deepRequest(recUni, reqUni, "chat")
	if recUni.Code != 200 {
		t.Fatalf("expected 200 for unified free model, got %d body=%s", recUni.Code, recUni.Body.String())
	}
	reqComp := httptest.NewRequest("POST", "/v1/completions", strings.NewReader(`{"model":"uni-free","prompt":"hi"}`))
	reqComp.Header.Set("Authorization", "Bearer synthetic")
	recComp := httptest.NewRecorder()
	if !g.serveCompat(recComp, reqComp) || recComp.Code != 200 {
		t.Fatalf("expected compat /v1/completions 200 for unified free model, got code=%d body=%s", recComp.Code, recComp.Body.String())
	}

	// compatCapture preserves Retry-After on >=400 responses.
	var cap compatCapture
	cap.Header().Set("Content-Type", "application/json; charset=utf-8")
	cap.Header().Set("Retry-After", "5")
	cap.WriteHeader(503)
	cap.WriteString(`{"error":{"message":"ledger unavailable"}}`)
	recCap := httptest.NewRecorder()
	if obj := cap.result(recCap, "chat"); obj != nil {
		t.Fatal("expected nil object on 503")
	}
	if recCap.Code != 503 || recCap.Header().Get("Retry-After") != "5" {
		t.Fatalf("compatCapture dropped Retry-After: code=%d retry=%q", recCap.Code, recCap.Header().Get("Retry-After"))
	}

	// diskAccounts populates FreeModelsByRealm and FreeModels from catalog even when credit_guard is disabled.
	root := t.TempDir()
	accDir := filepath.Join(root, "accounts")
	catDir := filepath.Join(root, "catalog")
	if err := os.MkdirAll(accDir, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(catDir, 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("WB_PROXY_CATALOG_DIR", catDir)
	if err := os.WriteFile(filepath.Join(catDir, "product-config-cn.json"),
		[]byte(`{"models":[{"id":"catalog-zero-cn","credits":"x0.00"},{"id":"paid-cn","credits":"x1.00"}]}`), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(catDir, "product-config-intl.json"),
		[]byte(`{"models":[{"id":"catalog-zero-intl","credits":"0"}]}`), 0600); err != nil {
		t.Fatal(err)
	}
	var dp deepPolicy
	if err := diskAccounts(accDir, []byte(`{}`), &dp); err != nil {
		t.Fatalf("diskAccounts failed: %v", err)
	}
	if !slices.Contains(dp.FreeModelsByRealm["cn"], "catalog-zero-cn") || slices.Contains(dp.FreeModelsByRealm["intl"], "catalog-zero-cn") {
		t.Fatalf("unexpected FreeModelsByRealm: %+v", dp.FreeModelsByRealm)
	}
	if !slices.Contains(dp.FreeModelsByRealm["intl"], "catalog-zero-intl") || !slices.Contains(dp.FreeModels, "catalog-zero-cn") {
		t.Fatalf("unexpected FreeModels: %+v / %+v", dp.FreeModelsByRealm, dp.FreeModels)
	}
	if !isFreeModelPolicyRealm(&dp, "catalog-zero-cn", "cn") || isFreeModelPolicyRealm(&dp, "catalog-zero-cn", "intl") {
		t.Fatal("realm-aware free model check failed on diskAccounts output")
	}
}

func TestLightweightPersistCooldownErrorDoesNotLockGateway(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: "+`{"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`+"\n\ndata: [DONE]\n\n")
	}))
	defer server.Close()

	dbPath := mediaDB(t)
	g := newGateway(bootstrap{Token: "local", Epoch: "test", Internal: "http://127.0.0.1:1", NativeRoutes: []string{"chat"}})
	defer g.transport.CloseIdleConnections()
	defer g.upstream.CloseIdleConnections()
	g.deep = mediaEngine(t, dbPath, "test")
	g.deep.standalone = true
	file := filepath.Join(t.TempDir(), "settings.json")
	p := &deepPolicy{Settings: file, Default: "cn", Upstream: defaultUpstreamTimeouts(), StrictSettlement: false}
	p.Digest = saveAuthority(t, file, map[string]int{"v": 1})
	p.Limit, p.WaitMS = 4, 2000
	p.Keys = []dispatch.Key{{Enabled: true, Secret: "synthetic", ID: "key"}}
	p.Accounts = []dispatch.Account{{Enabled: true, UID: "account-1", Realm: "cn", URL: server.URL, Headers: map[string]string{"Authorization": "Bearer mock-1"}}}
	if !g.deep.install(p) {
		t.Fatal("install failed")
	}

	// Inject a real SQLite failure for cooldown state writes and verify lightweight mode stays unlocked.
	rawDB, err := sql.Open("sqlite", dbPath)
	if err != nil {
		t.Fatal(err)
	}
	defer rawDB.Close()
	if _, err := rawDB.Exec(`CREATE TRIGGER fail_cooldown BEFORE INSERT ON extra WHEN NEW.name LIKE 'hybrid_state_v1:cooldown:%' BEGIN SELECT RAISE(ABORT, 'simulated busy'); END`); err != nil {
		t.Fatal(err)
	}
	g.deep.pool.RetryAfter("account-1", "other", 5*time.Second)
	g.deep.persistCooldown()
	if _, err := rawDB.Exec(`DROP TRIGGER fail_cooldown`); err != nil {
		t.Fatal(err)
	}
	if g.deep.blocked.Load() || g.deep.store.StorageFault() {
		t.Fatalf("lightweight persistCooldown failure locked gateway: blocked=%t fault=%t", g.deep.blocked.Load(), g.deep.store.StorageFault())
	}
	req := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"demo","messages":[{"role":"user","content":"hi"}]}`))
	req.Header.Set("Authorization", "Bearer synthetic")
	rec := httptest.NewRecorder()
	g.deepRequest(rec, req, "chat")
	if rec.Code != 200 {
		t.Fatalf("expected 200 after lightweight persistCooldown error, got %d body=%s", rec.Code, rec.Body.String())
	}
}

func TestIssue190CreditUnexpectedStatusFunctionCallAnd11140(t *testing.T) {
	// #3: readChatSSE collects top-level chunk["credit"] max and backfills usage["credit"].
	sse := "data: {\"choices\":[{\"delta\":{\"content\":\"hi\"}}],\"credit\":0.25}\n\n" +
		"data: {\"choices\":[{\"delta\":{},\"finish_reason\":\"stop\"}],\"usage\":{\"prompt_tokens\":2,\"completion_tokens\":1,\"total_tokens\":3},\"credit\":0.75}\n\n" +
		"data: [DONE]\n\n"
	usage, err := readChatSSE(strings.NewReader(sse), func(map[string]any) error { return nil })
	if err != nil {
		t.Fatalf("readChatSSE failed: %v", err)
	}
	if chatNumber(usage["credit"]) != 0.75 || usage["credit_source"] != "upstream_response" {
		t.Fatalf("expected credit=0.75 from top-level SSE chunk, got %v", usage)
	}

	// #6: cleanChatDelta keeps arguments-only legacy function_call continuation chunks.
	cont := map[string]any{"function_call": map[string]any{"arguments": `{"a":1}`}}
	cleanChatDelta(cont)
	if cont["function_call"] == nil {
		t.Fatal("cleanChatDelta dropped arguments-only function_call continuation")
	}
	empty := map[string]any{"function_call": map[string]any{"name": "", "arguments": ""}}
	cleanChatDelta(empty)
	if empty["function_call"] != nil {
		t.Fatal("cleanChatDelta kept empty function_call placeholder")
	}

	// #1: unexpected_status (302) settles as deterministic failed 502 without unresolved/review.
	redir := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		io.Copy(io.Discard, r.Body)
		w.Header().Set("Location", "https://example.invalid")
		w.WriteHeader(302)
	}))
	defer redir.Close()
	g := newGateway(bootstrap{Token: "local", Epoch: "test", Internal: "http://127.0.0.1:1", NativeRoutes: []string{"chat"}})
	defer g.transport.CloseIdleConnections()
	defer g.upstream.CloseIdleConnections()
	g.deep = mediaEngine(t, mediaDB(t), "test")
	g.deep.standalone = false
	file := filepath.Join(t.TempDir(), "settings.json")
	p := &deepPolicy{Settings: file, Default: "cn", Upstream: defaultUpstreamTimeouts(), ValidUntil: time.Now().Add(time.Hour).Unix(), StrictSettlement: true}
	p.Digest = saveAuthority(t, file, map[string]int{"v": 1})
	p.Limit, p.WaitMS = 4, 2000
	p.Keys = []dispatch.Key{{Enabled: true, Secret: "synthetic", ID: "key"}}
	p.Accounts = []dispatch.Account{{Enabled: true, UID: "account-1", Realm: "cn", URL: redir.URL, Headers: map[string]string{"Authorization": "Bearer mock-1"}}}
	if !g.deep.install(p) {
		t.Fatal("install failed")
	}
	req302 := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"demo","messages":[{"role":"user","content":"hi"}]}`))
	req302.Header.Set("Authorization", "Bearer synthetic")
	rec302 := httptest.NewRecorder()
	g.deepRequest(rec302, req302, "chat")
	if rec302.Code != 502 || g.deep.blocked.Load() {
		t.Fatalf("unexpected_status 302 should settle as 502 without blocking: code=%d blocked=%t body=%s", rec302.Code, g.deep.blocked.Load(), rec302.Body.String())
	}
	if _, unresolved, err := g.deep.store.Counts(); err != nil || unresolved != 0 {
		t.Fatalf("expected 0 unresolved after 302, got %d (%v)", unresolved, err)
	}

	// #2: 403/11140 persistently disables the account without failover.
	var acc2Calls int
	server11140 := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		io.Copy(io.Discard, r.Body)
		if r.Header.Get("Authorization") == "Bearer mock-2" {
			acc2Calls++
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(403)
		io.WriteString(w, `{"code":11140,"msg":"account restricted"}`)
	}))
	defer server11140.Close()
	g2 := newGateway(bootstrap{Token: "local", Epoch: "test", Internal: "http://127.0.0.1:1", NativeRoutes: []string{"chat"}})
	defer g2.transport.CloseIdleConnections()
	defer g2.upstream.CloseIdleConnections()
	db11140 := mediaDB(t)
	t.Setenv("WB_GO_DISABLE_ON_11140", "1")
	g2.panel = &managedPanel{}
	g2.deep = mediaEngine(t, db11140, "test")
	g2.deep.standalone = true
	p2 := &deepPolicy{Settings: file, Default: "cn", Upstream: defaultUpstreamTimeouts()}
	p2.Digest = p.Digest
	p2.Limit, p2.WaitMS = 4, 2000
	p2.Keys = p.Keys
	p2.Accounts = []dispatch.Account{
		{Enabled: true, UID: "account-1", Realm: "cn", URL: server11140.URL, Headers: map[string]string{"Authorization": "Bearer mock-1"}},
		{Enabled: true, UID: "account-2", Realm: "cn", URL: server11140.URL, Headers: map[string]string{"Authorization": "Bearer mock-2"}},
	}
	if !g2.deep.install(p2) {
		t.Fatal("install failed")
	}
	req11140 := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"demo","messages":[{"role":"user","content":"hi"}]}`))
	req11140.Header.Set("Authorization", "Bearer synthetic")
	rec11140 := httptest.NewRecorder()
	g2.deepRequest(rec11140, req11140, "chat")
	if rec11140.Code != 403 || acc2Calls != 0 {
		t.Fatalf("expected 403 with zero failover on 11140, got code=%d acc2Calls=%d", rec11140.Code, acc2Calls)
	}
	if !strings.Contains(rec11140.Body.String(), "11140") {
		t.Fatal("missing restriction detail")
	}
	g2.deep.store.Close()
	g2.deep = mediaEngine(t, db11140, "test-next")
	g2.deep.standalone = true
	if _, held := g2.deep.restricted.Load("account-1"); !held {
		t.Fatal("lost restriction across restart")
	}
	p2.Accounts = p2.Accounts[:1]
	if why := g2.deep.installWithReason(p2); why != "" {
		t.Fatal("cannot restore test policy", why)
	}
	replayReq := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"demo","messages":[{"role":"user","content":"hi"}]}`))
	replayReq.Header.Set("Authorization", "Bearer synthetic")
	replayRec := httptest.NewRecorder()
	g2.deepRequest(replayRec, replayReq, "chat")
	if replayRec.Code != 503 {
		t.Fatalf("expected restricted account unavailable, got %d", replayRec.Code)
	}
}
