package main

import (
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func TestDeepRetryCapHelper(t *testing.T) {
	cases := []struct {
		accounts int
		auth     bool
		want     int
	}{
		{1, true, 2},
		{3, true, 2},
		{5, true, 4},
		{10, true, 8},
		{10, false, 2},
	}
	for _, tc := range cases {
		if got := deepRetryCap(tc.accounts, tc.auth); got != tc.want {
			t.Fatalf("deepRetryCap(%d, %v) = %d, want %d", tc.accounts, tc.auth, got, tc.want)
		}
	}
}

func TestDeepRetryCapFiveAccountsFour401ThenOK(t *testing.T) {
	var hits atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := hits.Add(1)
		if n <= 4 {
			w.WriteHeader(http.StatusUnauthorized)
			io.WriteString(w, `{"error":"invalid token"}`)
			return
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
	accounts := make([]dispatch.Account, 5)
	for i := range accounts {
		accounts[i] = dispatch.Account{
			Enabled: true,
			UID:     fmt.Sprintf("acct-%d", i+1),
			Realm:   "cn",
			URL:     server.URL,
			Headers: map[string]string{"Authorization": fmt.Sprintf("Bearer tok-%d", i+1)},
		}
	}
	p := &deepPolicy{Settings: file, Default: "cn"}
	p.Digest = saveAuthority(t, file, map[string]int{"limit": 10, "account": 2})
	p.Limit, p.AccountLimit, p.WaitMS = 10, 2, 5000
	p.Keys = []dispatch.Key{{Enabled: true, Secret: "synthetic", ID: "key"}}
	p.Accounts = accounts
	if !g.deep.install(p) {
		t.Fatal("install failed")
	}

	r := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"demo","messages":[{"role":"user","content":"hi"}]}`))
	r.Header.Set("Authorization", "Bearer synthetic")
	rec := httptest.NewRecorder()
	g.deepRequest(rec, r, "chat")
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200; hits=%d body=%s", rec.Code, hits.Load(), rec.Body.String())
	}
	if hits.Load() != 5 {
		t.Fatalf("hits = %d, want 5", hits.Load())
	}
}
