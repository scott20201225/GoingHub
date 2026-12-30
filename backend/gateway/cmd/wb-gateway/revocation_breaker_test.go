package main

import (
	"bytes"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func TestEgressKeyStripsCredentials(t *testing.T) {
	cases := []struct {
		in   string
		want string
	}{
		{"", "direct"},
		{"   ", "direct"},
		{"socks5h://user:pass@Proxy.Example:1080/path?a=1", "socks5h://proxy.example:1080"},
		{"http://127.0.0.1:7890", "http://127.0.0.1:7890"},
		{"127.0.0.1:8080", "http://127.0.0.1:8080"},
	}
	for _, tc := range cases {
		if got := egressKey(tc.in); got != tc.want {
			t.Errorf("egressKey(%q)=%q want %q", tc.in, got, tc.want)
		}
	}
}

func TestRevocationBreakerStateMachine(t *testing.T) {
	t.Setenv("WB_REVOCATION_BREAKER_MIN", "2")
	t.Setenv("WB_REVOCATION_BREAKER_WINDOW", "60")
	t.Setenv("WB_REVOCATION_BREAKER_HOLD", "120")

	d := &deepEngine{}
	now := time.Unix(1700000000, 0)

	// Same UID twice must not trip.
	if d.noteRevocationWave("cn", "direct", "u1", now) {
		t.Fatal("single uid must not open breaker")
	}
	if d.noteRevocationWave("cn", "direct", "u1", now.Add(5*time.Second)) {
		t.Fatal("duplicate uid must not open breaker")
	}
	if rem := d.revocationHoldRemaining("cn", "direct", now.Add(5*time.Second)); rem != 0 {
		t.Fatalf("unexpected hold: %v", rem)
	}

	// Second distinct UID trips breaker.
	if !d.noteRevocationWave("cn", "direct", "u2", now.Add(10*time.Second)) {
		t.Fatal("expected breaker to open on 2nd distinct uid")
	}
	rem := d.revocationHoldRemaining("cn", "direct", now.Add(20*time.Second))
	if rem <= 100*time.Second || rem > 110*time.Second {
		t.Fatalf("unexpected remaining hold: %v", rem)
	}

	// Non-extending while already held.
	if d.noteRevocationWave("cn", "direct", "u3", now.Add(40*time.Second)) {
		t.Fatal("active hold must not extend")
	}
	if rem2 := d.revocationHoldRemaining("cn", "direct", now.Add(40*time.Second)); rem2 > 90*time.Second {
		t.Fatalf("expected non-extended hold <=90s, got %v", rem2)
	}

	// Different egress & different realm stay open.
	if rem := d.revocationHoldRemaining("cn", "http://127.0.0.1:9999", now.Add(20*time.Second)); rem != 0 {
		t.Fatalf("different egress must not be held: %v", rem)
	}
	if rem := d.revocationHoldRemaining("intl", "direct", now.Add(20*time.Second)); rem != 0 {
		t.Fatalf("different realm must not be held: %v", rem)
	}

	// Self-heal clears hold and window.
	d.clearRevocationHold("cn", "direct")
	if rem := d.revocationHoldRemaining("cn", "direct", now.Add(25*time.Second)); rem != 0 {
		t.Fatalf("expected hold cleared, got %v", rem)
	}
	if d.noteRevocationWave("cn", "direct", "u4", now.Add(25*time.Second)) {
		t.Fatal("expected window cleared after self-heal")
	}

	// Window expiry prevents tripping.
	if d.noteRevocationWave("cn", "direct", "u5", now.Add(90*time.Second)) {
		t.Fatal("expected earlier hit expired outside 60s window")
	}

	// Disabled when HOLD=0.
	t.Setenv("WB_REVOCATION_BREAKER_HOLD", "0")
	if d.noteRevocationWave("cn", "direct", "u6", now.Add(91*time.Second)) {
		t.Fatal("disabled breaker must not trip")
	}
	if rem := d.revocationHoldRemaining("cn", "direct", now.Add(91*time.Second)); rem != 0 {
		t.Fatalf("disabled breaker must report 0 remaining, got %v", rem)
	}
}

func TestDeepEngineRevocationBreakerReturns503WithoutUpstreamCall(t *testing.T) {
	t.Setenv("WB_REVOCATION_BREAKER_MIN", "2")
	t.Setenv("WB_REVOCATION_BREAKER_WINDOW", "60")
	t.Setenv("WB_REVOCATION_BREAKER_HOLD", "120")

	var calls atomic.Int64
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		w.WriteHeader(http.StatusOK)
	}))
	defer server.Close()

	g := newGateway(bootstrap{Token: "local", Epoch: "test", Internal: "http://127.0.0.1:1", NativeRoutes: []string{"chat"}})
	defer g.transport.CloseIdleConnections()
	defer g.closeUpstreamIdle()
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
	p.Keys = []dispatch.Key{{Enabled: true, Secret: "test-key", ID: "key"}}
	p.Accounts = []dispatch.Account{
		{Enabled: true, UID: "u1", Realm: "cn", URL: server.URL, Models: []string{"deepseek-v4.1-flash"}, Headers: map[string]string{"Authorization": "Bearer mock-1"}},
	}
	g.deep.noteRevocationWave("cn", "direct", "u-prev-1", time.Now())
	g.deep.noteRevocationWave("cn", "direct", "u-prev-2", time.Now())
	g.deep.policy.Store(p)

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader([]byte(`{"model":"deepseek-v4.1-flash","messages":[{"role":"user","content":"hi"}]}`)))
	req.Header.Set("Authorization", "Bearer test-key")
	req.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	g.ServeHTTP(rec, req)

	if calls.Load() != 0 {
		t.Fatalf("upstream must not be called while circuit is open, got %d calls", calls.Load())
	}
	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("status=%d want 503, body=%s", rec.Code, rec.Body.String())
	}
	if rec.Header().Get("Retry-After") == "" {
		t.Fatal("expected Retry-After header on 503 circuit open")
	}
	if !strings.Contains(rec.Body.String(), "session_dead_circuit_open") {
		t.Fatalf("expected session_dead_circuit_open in body, got %s", rec.Body.String())
	}
}

func TestDeepEngineMixedRealmRevocationBreaker(t *testing.T) {
	t.Setenv("WB_REVOCATION_BREAKER_MIN", "2")
	t.Setenv("WB_REVOCATION_BREAKER_WINDOW", "60")
	t.Setenv("WB_REVOCATION_BREAKER_HOLD", "120")

	var cnCalls, intlCalls atomic.Int64
	cnSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		cnCalls.Add(1)
		w.WriteHeader(http.StatusOK)
	}))
	defer cnSrv.Close()
	intlSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		intlCalls.Add(1)
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = w.Write([]byte("data: {\"id\":\"chatcmpl-1\",\"object\":\"chat.completion.chunk\",\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"ok\"},\"finish_reason\":\"stop\"}],\"usage\":{\"prompt_tokens\":1,\"completion_tokens\":1,\"total_tokens\":2}}\n\n"))
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	defer intlSrv.Close()

	g := newGateway(bootstrap{Token: "local", Epoch: "test", Internal: "http://127.0.0.1:1", NativeRoutes: []string{"chat"}})
	defer g.transport.CloseIdleConnections()
	defer g.closeUpstreamIdle()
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
	p.Keys = []dispatch.Key{{Enabled: true, Secret: "test-key", ID: "key"}}
	p.Accounts = []dispatch.Account{
		{Enabled: true, UID: "u-cn", Realm: "cn", URL: cnSrv.URL, Models: []string{"deepseek-v4.1-flash"}, Headers: map[string]string{"Authorization": "Bearer cn-tok"}},
		{Enabled: true, UID: "u-intl", Realm: "intl", URL: intlSrv.URL, Models: []string{"deepseek-v4.1-flash"}, Headers: map[string]string{"Authorization": "Bearer intl-tok"}},
	}
	g.deep.noteRevocationWave("cn", "direct", "u-prev-1", time.Now())
	g.deep.noteRevocationWave("cn", "direct", "u-prev-2", time.Now())
	g.deep.policy.Store(p)

	send := func(realm string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader([]byte(`{"model":"deepseek-v4.1-flash","messages":[{"role":"user","content":"hi"}]}`)))
		req.Header.Set("Authorization", "Bearer test-key")
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("X-Realm", realm)
		rec := httptest.NewRecorder()
		g.ServeHTTP(rec, req)
		return rec
	}

	recCN := send("cn")
	if cnCalls.Load() != 0 {
		t.Fatalf("cn upstream must not be called while held, got %d", cnCalls.Load())
	}
	if recCN.Code != http.StatusServiceUnavailable || recCN.Header().Get("Retry-After") == "" || !strings.Contains(recCN.Body.String(), "session_dead_circuit_open") {
		t.Fatalf("cn expected 503 + Retry-After + session_dead_circuit_open, got code=%d retry=%q body=%s", recCN.Code, recCN.Header().Get("Retry-After"), recCN.Body.String())
	}

	recIntl := send("intl")
	if recIntl.Code != http.StatusOK || intlCalls.Load() != 1 {
		t.Fatalf("intl expected 200 and 1 call, got code=%d calls=%d body=%s", recIntl.Code, intlCalls.Load(), recIntl.Body.String())
	}

	recCodeArts := send("codearts")
	if strings.Contains(recCodeArts.Body.String(), "session_dead_circuit_open") {
		t.Fatalf("codearts with 0 accounts must not report session_dead_circuit_open, body=%s", recCodeArts.Body.String())
	}
}

func TestDeepEngineInRequestRevocationTripReturns503AndRetryAfter(t *testing.T) {
	t.Setenv("WB_REVOCATION_BREAKER_MIN", "2")
	t.Setenv("WB_REVOCATION_BREAKER_WINDOW", "60")
	t.Setenv("WB_REVOCATION_BREAKER_HOLD", "120")

	var calls atomic.Int64
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusUnauthorized)
		_, _ = w.Write([]byte(`{"code":12153,"message":"session has been revoked"}`))
	}))
	defer srv.Close()

	g := newGateway(bootstrap{Token: "local", Epoch: "test", Internal: "http://127.0.0.1:1", NativeRoutes: []string{"chat"}})
	defer g.transport.CloseIdleConnections()
	defer g.closeUpstreamIdle()
	g.deep = mediaEngine(t, mediaDB(t), "test")
	g.deep.standalone = true
	file := filepath.Join(t.TempDir(), "settings.json")
	p := &deepPolicy{
		Settings:         file,
		Default:          "cn",
		StrictSettlement: true,
		Upstream:         defaultUpstreamTimeouts(),
	}
	p.Digest = saveAuthority(t, file, map[string]int{"v": 1})
	p.Limit, p.WaitMS = 4, 2000
	p.Keys = []dispatch.Key{{Enabled: true, Secret: "test-key", ID: "key"}}
	p.Accounts = []dispatch.Account{
		{Enabled: true, UID: "u1", Realm: "cn", URL: srv.URL, Models: []string{"deepseek-v4.1-flash"}, Headers: map[string]string{"Authorization": "Bearer t1"}},
		{Enabled: true, UID: "u2", Realm: "cn", URL: srv.URL, Models: []string{"deepseek-v4.1-flash"}, Headers: map[string]string{"Authorization": "Bearer t2"}},
		{Enabled: true, UID: "u3", Realm: "cn", URL: srv.URL, Models: []string{"deepseek-v4.1-flash"}, Headers: map[string]string{"Authorization": "Bearer t3"}},
	}
	g.deep.policy.Store(p)

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader([]byte(`{"model":"deepseek-v4.1-flash","messages":[{"role":"user","content":"hi"}]}`)))
	req.Header.Set("Authorization", "Bearer test-key")
	req.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	g.ServeHTTP(rec, req)

	if calls.Load() != 2 {
		t.Fatalf("expected breaker to stop after 2 calls (skip u3), got %d", calls.Load())
	}
	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("status=%d want 503, body=%s", rec.Code, rec.Body.String())
	}
	if rec.Header().Get("Retry-After") == "" {
		t.Fatal("expected Retry-After header on in-request 503 breaker trip")
	}
	if !strings.Contains(rec.Body.String(), "session_dead_circuit_open") {
		t.Fatalf("expected session_dead_circuit_open in body, got %s", rec.Body.String())
	}
	if g.deep.blocked.Load() {
		t.Fatal("strict settlement must remain unblocked after in-request breaker trip")
	}
}
