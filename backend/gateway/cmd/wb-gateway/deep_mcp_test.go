package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func TestMCPAuthAndProtocol(t *testing.T) {
	t.Setenv("WB_POOL_SCOPE", "all")
	t.Setenv("WB_WATERMARK_ENABLED", "0")
	if panelPath("/mcp") {
		t.Fatal("panelPath must not claim /mcp")
	}
	g := &gateway{deep: &deepEngine{}, panel: &managedPanel{}}
	p := &deepPolicy{Default: "cn"}
	remain := 42.5
	p.Keys = []dispatch.Key{{ID: "k1", Secret: "mcp-secret", Enabled: true, Realm: "cn", Accounts: []string{"a1"}, Models: []string{"img-1"}}}
	p.Accounts = []dispatch.Account{
		{UID: "a1", Realm: "cn", Enabled: true, Models: []string{"img-1"}, Guard: &dispatch.CreditGuard{Remain: &remain}},
		{UID: "a2", Realm: "intl", Enabled: true, Models: []string{"img-2"}, Guard: &dispatch.CreditGuard{Remain: &remain}},
	}
	p.RouteModels = map[string]map[string][]string{"a1": {"image": {"img-1"}}}
	p.MediaBudgets = map[string]deepMediaBudget{"a1": {"img-1": {tags: []string{"text-to-image"}}}}
	g.deep.policy.Store(p)

	call := func(method, secret, body string) *httptest.ResponseRecorder {
		t.Helper()
		r := httptest.NewRequest(method, "/mcp", strings.NewReader(body))
		if secret != "" {
			r.Header.Set("Authorization", "Bearer "+secret)
		}
		w := httptest.NewRecorder()
		if !g.serveAux(w, r) {
			t.Fatal("serveAux did not handle /mcp")
		}
		return w
	}

	// Method check and auth gate.
	w := call(http.MethodGet, "mcp-secret", "")
	if w.Code != http.StatusMethodNotAllowed || w.Header().Get("Allow") != http.MethodPost {
		t.Fatalf("GET /mcp got %d Allow=%q", w.Code, w.Header().Get("Allow"))
	}
	if got := call(http.MethodPost, "", `{}`).Code; got != http.StatusUnauthorized {
		t.Fatalf("missing key got %d", got)
	}
	if got := call(http.MethodPost, "wrong", `{}`).Code; got != http.StatusUnauthorized {
		t.Fatalf("wrong key got %d", got)
	}

	// Parse error -> HTTP 200 with JSON-RPC -32700.
	w = call(http.MethodPost, "mcp-secret", "{bad json")
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "-32700") {
		t.Fatalf("bad json got %d %s", w.Code, w.Body.String())
	}

	// Notification -> HTTP 202 empty body.
	w = call(http.MethodPost, "mcp-secret", `{"jsonrpc":"2.0","method":"notifications/initialized"}`)
	if w.Code != http.StatusAccepted || w.Body.Len() != 0 {
		t.Fatalf("notification got %d %q", w.Code, w.Body.String())
	}

	// Initialize.
	w = call(http.MethodPost, "mcp-secret", `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}`)
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"2025-03-26"`) || !strings.Contains(w.Body.String(), `"workbuddy2api"`) {
		t.Fatalf("initialize got %d %s", w.Code, w.Body.String())
	}

	// Ping and empty list endpoints.
	for _, m := range []string{"ping", "resources/list", "resources/templates/list", "prompts/list"} {
		w = call(http.MethodPost, "mcp-secret", `{"jsonrpc":"2.0","id":2,"method":"`+m+`"}`)
		if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"result"`) {
			t.Fatalf("%s got %d %s", m, w.Code, w.Body.String())
		}
	}

	// tools/list hides strip_watermark when disabled and shows it when enabled.
	w = call(http.MethodPost, "mcp-secret", `{"jsonrpc":"2.0","id":3,"method":"tools/list"}`)
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"get_credit_balance"`) || strings.Contains(w.Body.String(), `"strip_watermark"`) {
		t.Fatalf("tools/list off got %d %s", w.Code, w.Body.String())
	}
	t.Setenv("WB_WATERMARK_ENABLED", "1")
	w = call(http.MethodPost, "mcp-secret", `{"jsonrpc":"2.0","id":3,"method":"tools/list"}`)
	if !strings.Contains(w.Body.String(), `"strip_watermark"`) {
		t.Fatalf("tools/list on missing strip_watermark: %s", w.Body.String())
	}

	// list_generation_models returns only visible models for the key.
	w = call(http.MethodPost, "mcp-secret", `{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"list_generation_models","arguments":{"kind":"image"}}}`)
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"img-1"`) || strings.Contains(w.Body.String(), `"img-2"`) {
		t.Fatalf("list_generation_models got %d %s", w.Code, w.Body.String())
	}

	// get_credit_balance succeeds for bound realm and rejects mismatched realm.
	w = call(http.MethodPost, "mcp-secret", `{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"get_credit_balance","arguments":{}}}`)
	var balResp struct {
		Result struct {
			IsError           bool `json:"isError"`
			StructuredContent struct {
				Balance float64 `json:"balance"`
				Realm   string  `json:"realm"`
			} `json:"structuredContent"`
		} `json:"result"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &balResp); err != nil || balResp.Result.IsError || balResp.Result.StructuredContent.Balance != 42.5 || balResp.Result.StructuredContent.Realm != "cn" {
		t.Fatalf("get_credit_balance got %s err=%v", w.Body.String(), err)
	}
	w = call(http.MethodPost, "mcp-secret", `{"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"get_credit_balance","arguments":{"realm":"intl"}}}`)
	if !strings.Contains(w.Body.String(), `"isError":true`) {
		t.Fatalf("cross-realm balance should fail as tool error: %s", w.Body.String())
	}

	// Unknown tool -> isError:true; invalid params -> -32602.
	w = call(http.MethodPost, "mcp-secret", `{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"nope","arguments":{}}}`)
	if !strings.Contains(w.Body.String(), `"isError":true`) {
		t.Fatalf("unknown tool got %s", w.Body.String())
	}
	w = call(http.MethodPost, "mcp-secret", `{"jsonrpc":"2.0","id":8,"method":"tools/call","params":{"arguments":{}}}`)
	if !strings.Contains(w.Body.String(), "-32602") {
		t.Fatalf("missing tool name got %s", w.Body.String())
	}

	// Standalone mode without panel returns isError:true for get_model_remaining.
	g.panel = nil
	w = call(http.MethodPost, "mcp-secret", `{"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"get_model_remaining","arguments":{}}}`)
	if !strings.Contains(w.Body.String(), `"isError":true`) {
		t.Fatalf("standalone get_model_remaining got %s", w.Body.String())
	}

	// Blocked ledger -> 503.
	g.deep.blocked.Store(true)
	if got := call(http.MethodPost, "mcp-secret", `{}`).Code; got != http.StatusServiceUnavailable {
		t.Fatalf("blocked ledger got %d", got)
	}
}
