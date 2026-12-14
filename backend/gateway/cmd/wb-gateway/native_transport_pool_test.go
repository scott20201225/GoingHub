package main

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func TestTransportExitIsolation(t *testing.T) {
	type hit struct{ exit, conn string }
	hits := make(chan hit, 1)
	server := func(name string) *httptest.Server {
		s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Fragment != "" || strings.Contains(r.RequestURI, "#") {
				t.Error("private pool label sent on wire")
			}
			if name == "direct" && (r.URL.IsAbs() || r.Header.Get("Proxy-Authorization") != "") {
				t.Error("proxy credentials reached target")
			}
			hits <- hit{name, r.RemoteAddr}
			io.WriteString(w, transportSSE+"data: [DONE]\n\n")
		}))
		t.Cleanup(s.Close)
		return s
	}
	one, two := server("direct"), server("direct")
	a, b := server("a"), server("b")
	g := newGateway(config(one.URL))
	defer g.upstream.CloseIdleConnections()
	ctx, ok := withUpstreamProxy(context.Background(), b.URL)
	if !ok {
		t.Fatal("invalid fixture")
	}
	seen := map[string]string{}
	connections := map[string]bool{}
	for _, tc := range []struct{ label, target, proxy, exit string }{
		{"direct", one.URL, "", "direct"}, {"a1", one.URL, a.URL, "a"}, {"a2", two.URL, a.URL, "a"},
		{"b", one.URL, b.URL, "b"}, {"auth", one.URL, strings.Replace(a.URL, "http://", "http://fake:synthetic@", 1), "a"},
		{"a1", one.URL, a.URL, "a"}, {"direct", one.URL, "", "direct"}, {"b", one.URL, b.URL, "b"}, {"a2", two.URL, a.URL, "a"},
	} {
		p := transportPlan(tc.target+"/chat", false)
		p.Upstream.Proxy = tc.proxy
		if result := g.attempt(ctx, p, nil); result.status != 200 {
			t.Fatal(result.kind)
		}
		h := <-hits
		if h.exit != tc.exit {
			t.Fatal("wrong exit", tc.label)
		}
		id := h.exit + h.conn
		if prev := seen[tc.label]; prev != "" {
			if prev != id {
				t.Fatal("missed reuse", tc.label)
			}
		} else if connections[id] {
			t.Fatal("crossed pool boundary", tc.label)
		}
		seen[tc.label], connections[id] = id, true
	}
	g.mu.Lock()
	fresh, reused := g.metrics.fresh, g.metrics.reused
	g.mu.Unlock()
	if fresh != 5 || reused != 4 {
		t.Fatalf("fresh=%d reused=%d", fresh, reused)
	}
}

func TestTransportRetryAfter(t *testing.T) {
	now := time.Unix(1800000000, 0).UTC()
	for input, want := range map[string]time.Duration{"bad": 0, "-8": 0, "180": 3 * time.Minute, "999999999": 24 * time.Hour, now.Add(time.Hour).Format(http.TimeFormat): time.Hour, now.Add(-time.Hour).Format(http.TimeFormat): 0} {
		if got := upstreamRetryAfter(input, now); got != want {
			t.Errorf("%q: %s", input, got)
		}
	}
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Retry-After", "300")
		w.WriteHeader(429)
	}))
	defer s.Close()
	g := newGateway(config(s.URL))
	defer g.upstream.CloseIdleConnections()
	g.deep = &deepEngine{pool: dispatch.New()}
	g.deep.policy.Store(&deepPolicy{Aliases: map[string]string{"alias": "demo"}, IntlModels: map[string]string{"demo": "demo-sg"}})
	p := transportPlan(s.URL, false)
	p.Model, p.EchoModel, p.Upstream.AccountUID = "demo-sg", "alias", "fixture"
	if got := g.attempt(context.Background(), p, nil); got.status != 429 {
		t.Fatal(got.kind)
	}
	var snapshot struct {
		Entries []struct {
			UID, Model string
			Until      int64 `json:"until_ms"`
		}
	}
	if json.Unmarshal(g.deep.pool.SnapshotCooldown(), &snapshot) != nil || len(snapshot.Entries) != 1 {
		t.Fatal("missing hold")
	}
	item := snapshot.Entries[0]
	if item.UID != "fixture" || item.Model != "demo" || time.Until(time.UnixMilli(item.Until)) < 4*time.Minute {
		t.Fatal("incorrect scope or hold", item)
	}
}

func TestTransportReuseAfterThrottle(t *testing.T) {
	connections := make(chan string, 2)
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		connections <- r.RemoteAddr
		w.WriteHeader(http.StatusTooManyRequests)
		io.WriteString(w, "temporary")
	}))
	defer s.Close()
	g := newGateway(config(s.URL))
	defer g.upstream.CloseIdleConnections()
	for i := 0; i < 2; i++ {
		if got := g.attempt(context.Background(), transportPlan(s.URL, false), nil); got.status != 429 {
			t.Fatal(got.kind)
		}
	}
	if <-connections != <-connections {
		t.Fatal("idle socket discarded after short throttle response")
	}
}
