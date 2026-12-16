package main

import (
	"bytes"
	"context"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func testWorkBuddyDiagnostics(t *testing.T) {
	var logs bytes.Buffer
	defer log.SetOutput(log.Writer())
	log.SetOutput(&logs)
	for _, tc := range []struct {
		name      string
		http      int
		body      string
		status    int
		kind      string
		field     string
		safeRetry bool
	}{
		{"plain", 403, "private-marker", 403, "http_error", "code=0 ", false},
		{"empty", 429, "", 429, "http_error", "code=0 ", false},
		{"numeric", 400, `{"code":81011,"error":"private-marker"}`, 400, "http_error", "code=81011 ", true},
		{"nested", 503, `{"error":{"code":"123","message":"private-marker"}}`, 503, "http_error", "code=123 ", true},
		{"usage", 503, `{"message":"private-marker","usage":{}}`, 503, "http_error", "code=0 ", false},
		{"large", 502, strings.Repeat("private-marker", 1500), 502, "http_error", "code=0 ", false},
		{"redirect", 307, "private-marker", 502, "unexpected_status", "upstream_http=307 ", false},
		{"broken", 200, "data: private-marker\n\n", 502, "stream_error", "upstream_http=200 ", false},
		{"dns", 0, "", 502, "dial_error", "reason=dns ", false},
		{"proxy", 0, "", 502, "invalid_plan", "proxy=true ", false},
		{"success", 200, transportSSE + "data: [DONE]\n\n", 200, "", "", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			logs.Reset()
			s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if tc.http == 0 {
					t.Error("unexpected request")
					return
				}
				if tc.name != "plain" {
					w.Header().Set("Content-Type", "application/json")
				}
				w.Header().Set("Location", "/private-marker")
				w.WriteHeader(tc.http)
				io.WriteString(w, tc.body)
			}))
			defer s.Close()
			g := newGateway(config(s.URL))
			defer g.upstream.CloseIdleConnections()
			g.deep = &deepEngine{}
			p := transportPlan(s.URL+"/private-marker?key=private-marker", false)
			p.Model, p.Upstream.AccountUID = "private-marker", "private-marker"
			p.Upstream.Headers["Authorization"] = "Bearer private-marker"
			if tc.name == "dns" {
				g.upstream.DialContext = dialUpstream(func(context.Context, string, string) (net.Conn, error) {
					return nil, &net.DNSError{Name: "private-marker", Err: "private-marker"}
				})
			}
			if tc.name == "proxy" {
				p.Upstream.Proxy = "ftp://private-marker@localhost"
			}
			out := g.attempt(context.Background(), p, nil)
			if out.status != tc.status || out.kind != tc.kind || out.safeRetry != tc.safeRetry {
				t.Fatalf("status=%d kind=%s retry=%t", out.status, out.kind, out.safeRetry)
			}
			line := logs.String()
			if tc.kind == "" {
				if line != "" {
					t.Fatal("unexpected success diagnostic")
				}
				return
			}
			if strings.Contains(line, "private-marker") || strings.Count(line, "\n") != 1 ||
				!strings.Contains(line, "WorkBuddy upstream kind="+tc.kind+" ") || !strings.Contains(line, tc.field) || !strings.Contains(line, "elapsed_ms=") {
				t.Fatalf("unexpected diagnostic %q", line)
			}
		})
	}
}
