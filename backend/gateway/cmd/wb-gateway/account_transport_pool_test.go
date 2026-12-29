package main

import (
	"context"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
)

func TestAccountTransportPoolIsolation(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		_, _ = io.WriteString(w, r.RemoteAddr)
	}))
	defer srv.Close()

	g := &gateway{upstream: newUpstreamTransport()}
	defer g.closeUpstreamIdle()

	call := func(uid string) string {
		t.Helper()
		req, err := http.NewRequest(http.MethodGet, srv.URL, nil)
		if err != nil {
			t.Fatal(err)
		}
		res, err := g.upstreamFor(uid).RoundTrip(req)
		if err != nil {
			t.Fatal(err)
		}
		defer res.Body.Close()
		body, err := io.ReadAll(res.Body)
		if err != nil {
			t.Fatal(err)
		}
		return string(body)
	}

	u1First := call("acct-1")
	u1Second := call("acct-1")
	u2First := call("acct-2")
	u2Second := call("acct-2")

	if u1First == "" || u1First != u1Second {
		t.Fatalf("expected acct-1 to reuse its keep-alive socket, got %q then %q", u1First, u1Second)
	}
	if u2First == "" || u2First != u2Second {
		t.Fatalf("expected acct-2 to reuse its keep-alive socket, got %q then %q", u2First, u2Second)
	}
	if u1First == u2First {
		t.Fatalf("expected distinct TCP connections across accounts, both used %q", u1First)
	}

	// Dropping acct-1's idle pool must leave acct-2's warm connection intact.
	g.dropAccountIdle("acct-1")
	u2After := call("acct-2")
	if u2After != u2First {
		t.Fatalf("dropping acct-1 disturbed acct-2 socket: before=%q after=%q", u2First, u2After)
	}
	u1After := call("acct-1")
	if u1After == u1First {
		t.Fatalf("expected acct-1 to open a new socket after dropAccountIdle, reused %q", u1After)
	}
}

func TestAccountTransportPoolLRUEvictionAndCloneHook(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))
	defer srv.Close()

	base := newUpstreamTransport()
	var dialCalls atomic.Int64
	base.DialContext = func(ctx context.Context, network, addr string) (net.Conn, error) {
		dialCalls.Add(1)
		return (&net.Dialer{}).DialContext(ctx, network, addr)
	}
	g := &gateway{
		upstream:     base,
		accountPools: newAccountTransportPool(2),
	}
	defer g.closeUpstreamIdle()

	t1 := g.upstreamFor("u1")
	t2 := g.upstreamFor("u2")
	// Touch u1 so u2 becomes LRU.
	if g.upstreamFor("u1") != t1 {
		t.Fatal("expected cache hit for u1")
	}
	t3 := g.upstreamFor("u3")

	g.accountPools.mu.Lock()
	_, hasU1 := g.accountPools.entries["u1"]
	_, hasU2 := g.accountPools.entries["u2"]
	_, hasU3 := g.accountPools.entries["u3"]
	g.accountPools.mu.Unlock()

	if !hasU1 || hasU2 || !hasU3 {
		t.Fatalf("expected LRU eviction of u2, got u1=%v u2=%v u3=%v", hasU1, hasU2, hasU3)
	}
	if t1 == t2 || t1 == t3 || t1 == base {
		t.Fatal("expected distinct cloned transports per account")
	}
	if t1.MaxIdleConns != accountMaxIdleConns || t1.MaxIdleConnsPerHost != accountMaxIdleConnsPerHost {
		t.Fatalf("expected tightened idle limits, got MaxIdleConns=%d PerHost=%d", t1.MaxIdleConns, t1.MaxIdleConnsPerHost)
	}

	req, err := http.NewRequest(http.MethodGet, srv.URL, nil)
	if err != nil {
		t.Fatal(err)
	}
	res, err := t1.RoundTrip(req)
	if err != nil {
		t.Fatal(err)
	}
	res.Body.Close()
	if dialCalls.Load() != 1 {
		t.Fatalf("expected cloned transport to preserve DialContext hook, got %d calls", dialCalls.Load())
	}
}
