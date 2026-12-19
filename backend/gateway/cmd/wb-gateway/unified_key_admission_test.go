package main

import (
	"database/sql"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"slices"
	"strings"
	"sync/atomic"
	"testing"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

// A key restricted to the client-facing unified name must be admitted and
// forwarded with the realm's real model id (mirrors Python's original-name
// key check in wb_http_auth._key_model_error).
func TestUnifiedModelKeyAdmission(t *testing.T) {
	diskSettingsEnv(t)
	t.Setenv("WB_GO_AUTO_ROUTE", "")
	var calls atomic.Int32
	var upstreamModel atomic.Value
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		body, _ := io.ReadAll(r.Body)
		upstreamModel.Store(string(body))
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: "+`{"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`+"\n\ndata: [DONE]\n\n")
	}))
	defer server.Close()

	g := newGateway(bootstrap{Token: "local", Epoch: "test", Internal: "http://127.0.0.1:1", NativeRoutes: []string{"chat"}})
	defer g.transport.CloseIdleConnections()
	defer g.upstream.CloseIdleConnections()
	dbFile := mediaDB(t)
	g.deep = mediaEngine(t, dbFile, "test")
	g.deep.standalone = true

	p := &deepPolicy{Default: "cn", Upstream: defaultUpstreamTimeouts()}
	raw := []byte(`{
		"api_keys":[{"id":"key","key":"synthetic","models":["deepseek-flash"]}],
		"default_realm":"cn",
		"unified_models_enabled":true,
		"unified_models":{"deepseek-flash":{"cn":"deepseek-v4.1-flash"}}
	}`)
	if err := diskSettings(raw, p); err != nil {
		t.Fatal(err)
	}
	p.Limit, p.WaitMS = 4, 2000
	p.Accounts = []dispatch.Account{{
		Enabled: true, UID: "cn-1", Realm: "cn", URL: server.URL,
		Models:  []string{"deepseek-v4.1-flash"},
		Headers: map[string]string{"Authorization": "Bearer mock"},
	}}
	if !g.deep.install(p) {
		t.Fatal("install failed")
	}

	req := httptest.NewRequest("POST", "/v1/chat/completions",
		strings.NewReader(`{"model":"deepseek-flash","messages":[{"role":"user","content":"hi"}]}`))
	req.Header.Set("Authorization", "Bearer synthetic")
	rec := httptest.NewRecorder()
	g.deepRequest(rec, req, "chat")
	if rec.Code != 200 {
		t.Fatalf("status %d body %s", rec.Code, rec.Body.String())
	}
	if calls.Load() != 1 {
		t.Fatalf("upstream calls = %d, want 1", calls.Load())
	}
	if body, _ := upstreamModel.Load().(string); !strings.Contains(body, `"model":"deepseek-v4.1-flash"`) {
		t.Fatalf("upstream body did not use mapped target: %s", body)
	}
	db, err := sql.Open("sqlite", dbFile)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	var rawBytes []byte
	if err = db.QueryRow("SELECT raw FROM events ORDER BY id DESC LIMIT 1").Scan(&rawBytes); err != nil {
		t.Fatal(err)
	}
	var row map[string]any
	if err = json.Unmarshal(rawBytes, &row); err != nil {
		t.Fatal(err)
	}
	if row["unified_name"] != "deepseek-flash" {
		t.Fatalf("ledger row unified_name = %v, want deepseek-flash (row=%v)", row["unified_name"], row)
	}
}

func TestUnifiedModelKeyRoutingAndCatalog(t *testing.T) {
	diskSettingsEnv(t)
	t.Setenv("WB_GO_AUTO_ROUTE", "")
	if err := os.Unsetenv("WB_GO_AUTO_ROUTE"); err != nil {
		t.Fatal(err)
	}
	p := &deepPolicy{}
	raw := []byte(`{
		"api_keys":[{"id":"key","key":"fixture","models":["deepseek-flash"]}],
		"default_realm":"intl",
		"go_auto_route":true,
		"unified_models_enabled":true,
		"unified_models":{"deepseek-flash":{"cn":"deepseek-v4.1-flash"}}
	}`)
	if err := diskSettings(raw, p); err != nil {
		t.Fatal(err)
	}
	p.Accounts = []dispatch.Account{{
		Enabled: true, UID: "cn-1", Realm: "cn", URL: "http://127.0.0.1:1",
		Models: []string{"deepseek-v4.1-flash"},
	}}
	if got := routeCandidates(p, p.Config, "fixture", "deepseek-flash", ""); !slices.Equal(got, []string{"cn"}) {
		t.Fatalf("candidates = %v, want [cn]", got)
	}
	ids, ok := dispatch.Catalog(p.Config, "fixture", "cn", catalogAliases(p, "cn"))
	if !ok || !slices.Contains(ids, "deepseek-flash") || !slices.Contains(ids, "deepseek-v4.1-flash") {
		t.Fatalf("catalog = %v (ok=%t), want unified name and target", ids, ok)
	}
}

func TestUnifiedModelUsageNameOnlyMarksUnifiedHits(t *testing.T) {
	p := &deepPolicy{Aliases: map[string]string{"operator-alias": "deepseek-v4.1-flash"}}
	p.UnifiedModelsEnabled = true
	p.UnifiedModels = map[string]map[string]string{
		"deepseek-flash": {"cn": "deepseek-v4.1-flash", "codearts": "deepseek-v4.1-flash-1017"},
	}
	for _, tc := range []struct {
		requested, realm, model, want string
	}{
		{"deepseek-flash", "cn", "deepseek-v4.1-flash", "deepseek-flash"},
		{"deepseek-v4.1-flash-1017", "cn", "deepseek-v4.1-flash", "deepseek-v4.1-flash-1017"},
		{"deepseek-v4.1-flash", "cn", "deepseek-v4.1-flash", ""},
		{"operator-alias", "cn", "deepseek-v4.1-flash", ""},
		{"unknown", "cn", "unknown", ""},
		{"deepseek-flash", "intl", "deepseek-flash", ""},
	} {
		if got := routeUnifiedName(p, tc.requested, tc.realm, tc.model); got != tc.want {
			t.Fatalf("routeUnifiedName(%q,%q,%q)=%q want %q", tc.requested, tc.realm, tc.model, got, tc.want)
		}
	}
	p.UnifiedModelsEnabled = false
	if got := routeUnifiedName(p, "deepseek-flash", "cn", "deepseek-v4.1-flash"); got != "" {
		t.Fatalf("disabled table marked unified_name=%q", got)
	}
}
