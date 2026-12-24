package main

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func queueStatus(t *testing.T, g *gateway, queued, limit, active int) {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for {
		rec := httptest.NewRecorder()
		r := httptest.NewRequest("GET", "/status", nil)
		r.Header.Set(tokenHeader, g.cfg.Token)
		r.Header.Set(epochHeader, g.cfg.Epoch)
		g.admin(rec, r)
		var fields map[string]any
		if rec.Code != 200 || json.Unmarshal(rec.Body.Bytes(), &fields) != nil {
			t.Fatal("bad status", rec.Code)
		}
		if fields["deep_queued"] == float64(queued) && fields["deep_chat_limit"] == float64(limit) && fields["deep_chat_active"] == float64(active) && fields["queued"] == float64(0) {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("expected queue/limit/active %d/%d/%d; got %v", queued, limit, active, fields)
		}
		time.Sleep(time.Millisecond)
	}
}

func TestDeepQueueStatusReload(t *testing.T) {
	entered := make(chan struct{}, 1)
	finish := make(chan struct{})
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		entered <- struct{}{}
		select {
		case <-finish:
		case <-r.Context().Done():
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: "+`{"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`+"\n\ndata: [DONE]\n\n")
	}))
	defer server.Close()
	release := sync.OnceFunc(func() { close(finish) })
	defer release()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	g := newGateway(bootstrap{Token: "local", Epoch: "test", Internal: "http://127.0.0.1:1", NativeRoutes: []string{"chat"}})
	defer g.transport.CloseIdleConnections()
	defer g.upstream.CloseIdleConnections()
	queueStatus(t, g, 0, 0, 0)
	g.deep = mediaEngine(t, mediaDB(t), "test")
	g.deep.standalone = true
	file := filepath.Join(t.TempDir(), "settings.json")
	install := func(limit, account int) *deepPolicy {
		p := &deepPolicy{Settings: file, Default: "cn"}
		p.Digest = saveAuthority(t, file, map[string]int{"limit": limit, "account": account})
		p.Limit, p.AccountLimit, p.WaitMS = limit, account, 5000
		p.Keys = []dispatch.Key{{Enabled: true, Secret: "synthetic", ID: "key"}}
		p.Accounts = []dispatch.Account{{Enabled: true, UID: "account", Realm: "cn", URL: server.URL, Headers: map[string]string{"Authorization": "Bearer mock"}}}
		if !g.deep.install(p) {
			t.Fatal("install")
		}
		return p
	}
	p := install(1, 1)
	held, _, err := g.deep.pool.Acquire(ctx, p.Config, dispatch.Input{Secret: "synthetic", Model: "demo", Realm: "cn"}, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer held.Release(200)
	queueStatus(t, g, 0, 1, 1)
	done := make(chan int, 1)
	go func() {
		r := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"demo","messages":[{"role":"user","content":"hi"}]}`)).WithContext(ctx)
		r.Header.Set("Authorization", "Bearer synthetic")
		rec := httptest.NewRecorder()
		g.deepRequest(rec, r, "chat")
		done <- rec.Code
	}()
	queueStatus(t, g, 1, 1, 1)
	install(2, 1)
	queueStatus(t, g, 1, 2, 1)
	install(2, 2)
	select {
	case <-entered:
	case status := <-done:
		t.Fatalf("rejected on reload: %d", status)
	case <-time.After(2 * time.Second):
		t.Fatal("not woken on reload")
	}
	queueStatus(t, g, 0, 2, 2)
	install(1, 1)
	queueStatus(t, g, 0, 1, 2)
	release()
	select {
	case code := <-done:
		if code != 200 {
			t.Fatalf("upstream status %d", code)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("did not finish")
	}
	queueStatus(t, g, 0, 1, 1)
	held.Release(200)
	queueStatus(t, g, 0, 1, 0)
}

func TestDeepRealmFallbackOnAdmission429(t *testing.T) {
	var hits atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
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
		Settings:      file,
		Default:       "cn",
		routingPolicy: routingPolicy{RealmFallbackChain: "cn>intl"},
	}
	p.Digest = saveAuthority(t, file, map[string]int{"limit": 0, "account": 0})
	p.WaitMS = 100
	p.Keys = []dispatch.Key{{Enabled: true, Secret: "synthetic", ID: "key"}}
	p.Accounts = []dispatch.Account{
		{Enabled: true, UID: "cn-1", Realm: "cn", Models: []string{"demo"}, URL: "http://127.0.0.1:1"},
		{Enabled: true, UID: "intl-1", Realm: "intl", Models: []string{"demo"}, URL: server.URL, Headers: map[string]string{"Authorization": "Bearer mock"}},
	}
	if !g.deep.install(p) {
		t.Fatal("install")
	}
	g.deep.pool.CooldownAccount("cn-1", time.Hour)

	r := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"demo","messages":[{"role":"user","content":"hi"}]}`))
	r.Header.Set("Authorization", "Bearer synthetic")
	rec := httptest.NewRecorder()
	g.deepRequest(rec, r, "chat")
	if rec.Code != 200 || hits.Load() != 1 {
		t.Fatalf("realm fallback on 429 failed: status=%d hits=%d body=%s", rec.Code, hits.Load(), rec.Body.String())
	}
}
