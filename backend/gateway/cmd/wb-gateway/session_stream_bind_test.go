package main

import (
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

// End-to-end check through deepRequest: a live streaming request whose first
// upstream frame has been emitted (but whose stream has NOT finished) must have
// bound session affinity so a concurrent same-session request routes to it.
func TestDeepStreamFirstFrameBindsSessionWhileInFlight(t *testing.T) {
	firstFrame := make(chan struct{}, 1)
	finish := make(chan struct{})
	var finishOnce sync.Once
	unblock := func() { finishOnce.Do(func() { close(finish) }) }

	var hitsA, hitsB atomic.Int32
	serveSSE := func(w http.ResponseWriter) {
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: "+`{"choices":[{"delta":{"content":"ok"}}]}`+"\n\n")
		if f, ok := w.(http.Flusher); ok {
			f.Flush()
		}
	}
	serverA := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := hitsA.Add(1)
		serveSSE(w)
		// Only the FIRST request stays open in-flight; concurrent later requests
		// must be answered immediately so the test never waits on upstream timeout.
		if n == 1 {
			select {
			case <-firstFrame:
			default:
				firstFrame <- struct{}{}
			}
			select {
			case <-finish:
			case <-r.Context().Done():
				return
			}
		}
		io.WriteString(w, "data: "+`{"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`+"\n\ndata: [DONE]\n\n")
	}))
	defer serverA.Close()
	serverB := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hitsB.Add(1)
		serveSSE(w)
		io.WriteString(w, "data: "+`{"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`+"\n\ndata: [DONE]\n\n")
	}))
	defer serverB.Close()
	// Registered last so LIFO cleanup unblocks the in-flight upstream handler
	// BEFORE httptest.Server.Close waits for open connections.
	defer unblock()

	g := newGateway(bootstrap{Token: "local", Epoch: "test", Internal: "http://127.0.0.1:1", NativeRoutes: []string{"chat"}})
	defer g.transport.CloseIdleConnections()
	defer g.upstream.CloseIdleConnections()
	g.deep = mediaEngine(t, mediaDB(t), "test")
	g.deep.standalone = true
	file := filepath.Join(t.TempDir(), "settings.json")
	install := func(aPrio, bPrio int) {
		p := &deepPolicy{Settings: file, Default: "cn"}
		p.Digest = saveAuthority(t, file, map[string]int{"limit": 4, "account": 4, "v": aPrio*10 + bPrio})
		p.Limit, p.AccountLimit, p.WaitMS = 4, 4, 200
		p.Keys = []dispatch.Key{{Enabled: true, Secret: "sk-test-local-synthetic", ID: "key"}}
		p.Accounts = []dispatch.Account{
			{Enabled: true, UID: "acct-a", Realm: "cn", URL: serverA.URL, Priority: aPrio, MaxConcurrent: 4, Headers: map[string]string{"Authorization": "Bearer mock-a"}},
			{Enabled: true, UID: "acct-b", Realm: "cn", URL: serverB.URL, Priority: bPrio, MaxConcurrent: 4, Headers: map[string]string{"Authorization": "Bearer mock-b"}},
		}
		if !g.deep.install(p) {
			t.Fatal("install policy")
		}
	}
	// Turn 1 steered to acct-a; then policy flips priority to acct-b so turn 2 can
	// only pick acct-a if warm session affinity was bound during the live stream.
	install(100, 1)

	done1 := make(chan int, 1)
	go func() {
		r := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"demo","stream":true,"messages":[{"role":"user","content":"hi"}]}`))
		r.Header.Set("Authorization", "Bearer sk-test-local-synthetic")
		r.Header.Set("X-Session-Id", "inflight-session-1")
		rec := httptest.NewRecorder()
		g.deepRequest(rec, r, "chat")
		done1 <- rec.Code
	}()

	select {
	case <-firstFrame:
	case <-time.After(5 * time.Second):
		t.Fatal("upstream A never emitted first frame")
	}
	select {
	case code := <-done1:
		t.Fatalf("first request finished before gate release (code=%d), test must hold stream in flight", code)
	default:
	}

	// Flip cold priority to acct-b BEFORE turn 2 arrives.
	install(1, 100)

	// Concurrent second request with the same session must stick to warm acct-a,
	// not jump to higher-priority cold acct-b.
	r2 := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"demo","stream":true,"messages":[{"role":"user","content":"hi"}]}`))
	r2.Header.Set("Authorization", "Bearer sk-test-local-synthetic")
	r2.Header.Set("X-Session-Id", "inflight-session-1")
	rec2 := httptest.NewRecorder()
	g.deepRequest(rec2, r2, "chat")
	if rec2.Code != 200 {
		t.Fatalf("concurrent same-session request failed: %d body=%s", rec2.Code, rec2.Body.String())
	}
	if hitsB.Load() != 0 {
		t.Fatalf("in-flight first stream lost affinity: acct-b received %d requests, want 0 (acct-a hits=%d)", hitsB.Load(), hitsA.Load())
	}
	if hitsA.Load() != 2 {
		t.Fatalf("expected 2 requests on warm acct-a, got %d", hitsA.Load())
	}

	unblock()
	select {
	case code := <-done1:
		if code != 200 {
			t.Fatalf("first stream status=%d, want 200", code)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("first stream did not finish after unblock")
	}
}
