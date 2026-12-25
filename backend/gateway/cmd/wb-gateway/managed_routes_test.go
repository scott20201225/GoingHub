package main

import (
	"net/http"
	"testing"
)

func TestPanelPathExternalAccounts(t *testing.T) {
	for _, p := range []string{
		"/v1/accounts",
		"/v1/accounts/authorize",
		"/v1/accounts/authorize/req-123",
	} {
		if !panelPath(p) {
			t.Fatalf("panelPath(%q) should be true so external account APIs reach Python", p)
		}
	}
	for _, p := range []string{
		"/v1/accounts-extra",
		"/v1/models",
		"/v1/chat/completions",
		"/v1/images/strip-watermark",
		"/mcp",
		"/outbound",
		"/_internal/gateway/status",
	} {
		if panelPath(p) {
			t.Fatalf("panelPath(%q) must remain false", p)
		}
	}
}

func TestPanelWatermarkRequest(t *testing.T) {
	mk := func(method, target string, headers map[string]string) *http.Request {
		r, _ := http.NewRequest(method, target, nil)
		for k, v := range headers {
			r.Header.Set(k, v)
		}
		return r
	}
	if !panelWatermarkRequest(mk("POST", "http://local/v1/images/strip-watermark", map[string]string{"X-Panel-Token": "tok"})) {
		t.Fatal("POST strip-watermark with X-Panel-Token must delegate to panel")
	}
	for _, r := range []*http.Request{
		mk("POST", "http://local/v1/images/strip-watermark", map[string]string{"Authorization": "Bearer api-key-only"}),
		mk("GET", "http://local/v1/images/strip-watermark", map[string]string{"X-Panel-Token": "tok"}),
		mk("POST", "http://local/v1/tools/search", map[string]string{"X-Panel-Token": "tok"}),
	} {
		if panelWatermarkRequest(r) {
			t.Fatalf("unexpected delegation for %s %s", r.Method, r.URL.Path)
		}
	}
	if panelWatermarkRequest(nil) {
		t.Fatal("nil request must be false")
	}
}

func TestPanelWatermarkRequestNeverHijacksAPIKeyClients(t *testing.T) {
	mk := func(headers map[string]string, rawQuery string) *http.Request {
		r, _ := http.NewRequest("POST", "http://local/v1/images/strip-watermark"+rawQuery, nil)
		for k, v := range headers {
			r.Header.Set(k, v)
		}
		return r
	}
	cases := []*http.Request{
		mk(map[string]string{"Authorization": "Bearer sk-live-secret", "X-Panel-Token": "garbage-token"}, ""),
		mk(map[string]string{"X-Api-Key": "sk-valid", "X-Panel-Token": "stale"}, ""),
		mk(map[string]string{"X-Panel-Token": "local-panel"}, "?key=sk-valid"),
	}
	for i, r := range cases {
		if panelWatermarkRequest(r) {
			t.Fatalf("case %d: request with API key credential must NOT be delegated by X-Panel-Token", i)
		}
	}
	if !panelWatermarkRequest(mk(map[string]string{"X-Panel-Token": "local-panel"}, "")) {
		t.Fatal("loopback local-panel token without API key must delegate")
	}
}
