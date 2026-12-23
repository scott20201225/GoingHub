package main

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestRestrictionOnlyExactStatusAndCode(t *testing.T) {
	for _, sample := range []struct {
		realm, kind string
		status      int
		code        int64
		hit         bool
	}{
		{"cn", "http_error", 403, 11140, true},
		{"intl", "http_error", 403, 11140, true},
		{"cn", "http_error", 403, 10001, false},
		{"cn", "http_error", 403, 0, false},
		{"cn", "http_error", 429, 11140, false},
		{"cn", "stream_error", 403, 11140, false},
		{"codearts", "http_error", 403, 11140, false},
	} {
		if workBuddyRestriction(sample.realm, attemptResult{kind: sample.kind, status: sample.status, errCode: sample.code}) != sample.hit {
			t.Errorf("wrong match: %+v", sample)
		}
	}
}

func TestRestrictionResyncAfterWorkerOutage(t *testing.T) {
	t.Setenv("WB_CN_CHAT_UPSTREAM", "http://127.0.0.1:1")
	const id = "test-account"
	dir := t.TempDir()
	diskFixtureAccount(t, dir, id, nil)
	saveAuthority(t, filepath.Join(dir, "settings.json"), map[string]any{"api_keys": []any{map[string]any{"id": "key", "key": "test-local-secret", "enabled": true, "realm": "cn"}}})
	d := mediaEngine(t, mediaDB(t), "test")
	d.standalone = true
	d.resident = true
	w := &diskWatcher{dir: dir, engine: d}
	if !w.reload(time.Now()) || len(d.policy.Load().Accounts) == 0 {
		t.Fatal("missing test account")
	}
	g := &gateway{deep: d, panel: &managedPanel{watcher: w}}
	var wg sync.WaitGroup
	for i := 0; i < 12; i++ {
		wg.Add(1)
		go func() { defer wg.Done(); d.restrictAccount(id, "cn") }()
	}
	wg.Wait()
	ctx := context.Background()
	g.flushRestrictions(ctx)
	check := func(want bool) {
		t.Helper()
		pending, err := d.store.States("restriction")
		_, found := d.restricted.Load(id)
		if err != nil || (len(pending) == 1) != want || found != want {
			t.Fatalf("pending mismatch: memory=%t disk=%d err=%v", found, len(pending), err)
		}
	}
	check(true)
	var calls atomic.Int32
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var m struct {
			UID, Epoch, Realm string
			Status, Code      int
		}
		if r.URL.Path != "/_internal/gateway/restrict-account" || r.Header.Get(tokenHeader) != "private" ||
			r.Header.Get(epochHeader) != "test" || json.NewDecoder(r.Body).Decode(&m) != nil ||
			m.Epoch != "test" || m.Status != 403 || m.Code != 11140 || m.Realm != "cn" || m.UID != id {
			t.Error("unexpected management call")
			w.WriteHeader(400)
			return
		}
		if calls.Add(1) == 1 {
			w.WriteHeader(503)
			return
		}
		json.NewEncoder(w).Encode(map[string]bool{"ok": true})
	}))
	defer s.Close()
	peer := newGateway(bootstrap{Internal: s.URL, Token: "private", Epoch: "test"})
	defer peer.transport.CloseIdleConnections()
	defer peer.upstream.CloseIdleConnections()
	g.panel.peer.Store(peer)
	g.flushRestrictions(ctx)
	check(true)
	// An ACK alone cannot unblock if the disk still allows routing.
	g.flushRestrictions(ctx)
	check(true)
	diskFixtureAccount(t, dir, id, map[string]any{"enabled": false, "tasksEnabled": false, "accountBanned": true})
	g.flushRestrictions(ctx)
	check(false)
	if len(d.policy.Load().Accounts) != 0 || calls.Load() != 3 {
		t.Fatal("disabled account still published or duplicate sync")
	}
	diskFixtureAccount(t, dir, id, nil)
	if !w.reload(time.Now()) || len(d.policy.Load().Accounts) == 0 {
		t.Fatal("manual enable was ignored")
	}
}

func TestTrialNotActivatedCodeAndMatch(t *testing.T) {
	nested := []byte(`{"error":{"data":{"code":14017,"msg":"The trial version is not yet activated."}}}`)
	if got := upstreamFailureCode(nested); got != 14017 {
		t.Fatalf("expected 14017 from error.data.code, got %d", got)
	}
	strCode := []byte(`{"error":{"data":{"code":"14017"}}}`)
	if got := upstreamFailureCode(strCode); got != 14017 {
		t.Fatalf("expected 14017 from string error.data.code, got %d", got)
	}
	if !workBuddyTrialNotActivated("intl", attemptResult{kind: "http_error", status: 429, errCode: 14017}) {
		t.Fatal("expected intl 429/14017 to match")
	}
	if workBuddyTrialNotActivated("cn", attemptResult{kind: "http_error", status: 429, errCode: 14017}) {
		t.Fatal("cn must not match intl trial activation")
	}
	if workBuddyTrialNotActivated("intl", attemptResult{kind: "http_error", status: 429, errCode: 6004}) {
		t.Fatal("6004 must not match 14017")
	}
}

func TestActivateIntlTrialRPC(t *testing.T) {
	var seen atomic.Int32
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var m struct {
			UID, Epoch, Realm string
			Status, Code      int
		}
		if r.URL.Path != "/_internal/gateway/activate-trial" || r.Header.Get(tokenHeader) != "private" ||
			r.Header.Get(epochHeader) != "test" || json.NewDecoder(r.Body).Decode(&m) != nil ||
			m.Epoch != "test" || m.Status != 429 || m.Code != 14017 || m.Realm != "intl" || m.UID != "u-14017" {
			w.WriteHeader(400)
			return
		}
		seen.Add(1)
		json.NewEncoder(w).Encode(map[string]any{"ok": true, "activated": true})
	}))
	defer s.Close()
	peer := newGateway(bootstrap{Internal: s.URL, Token: "private", Epoch: "test"})
	defer peer.transport.CloseIdleConnections()
	defer peer.upstream.CloseIdleConnections()
	g := &gateway{panel: &managedPanel{}}
	g.panel.peer.Store(peer)
	if !g.activateIntlTrial(context.Background(), "u-14017", "intl") {
		t.Fatal("expected activateIntlTrial to succeed")
	}
	if g.activateIntlTrial(context.Background(), "u-14017", "cn") {
		t.Fatal("cn should never trigger activateIntlTrial")
	}
	if seen.Load() != 1 {
		t.Fatalf("expected 1 RPC call, got %d", seen.Load())
	}
}
