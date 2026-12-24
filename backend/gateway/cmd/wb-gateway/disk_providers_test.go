package main

import (
	"database/sql"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
	"workbuddy2api-hub/wb-gateway/internal/ledger"
)

func diskProviderFixture(t *testing.T) (string, map[string]any) {
	t.Helper()
	diskSettingsEnv(t)
	t.Setenv("WB_CODEARTS_SNAP_HOST", "http://127.0.0.1:1/snap/")
	t.Setenv("WB_RACCOON_LLM_BASE", "http://127.0.0.1:1/llm/")
	t.Setenv("WB_CN_CHAT_UPSTREAM", "http://127.0.0.1:1")
	t.Setenv("WB_EMBEDDINGS_ENABLED", "0")
	t.Setenv("WB_POOL_SCOPE", "all")
	t.Setenv("WB_POOL_SEPARATION", "1")
	dir := t.TempDir()
	for _, r := range []string{"codearts", "raccoon"} {
		if err := os.Mkdir(filepath.Join(dir, r), 0700); err != nil {
			t.Fatal(err)
		}
	}
	diskFixtureAccount(t, dir, "text", map[string]any{"proxySlot": "p"})
	saveAuthority(t, filepath.Join(dir, "codearts", "codearts-ca.json"), map[string]any{
		"user_id": "ca", "cloud_dragon_token": "fixture-ca", "access_key_id": "fixture-access", "secret_access_key": "fixture-signing",
		"expiration": time.Now().Add(time.Hour).UTC().Format(time.RFC3339), "refresh_token": "private-refresh", "proxySlot": "p",
	})
	saveAuthority(t, filepath.Join(dir, "raccoon", "rc.json"), map[string]any{
		"uid": "rc", "access_token": "Bearer fixture-rc", "expires_at": time.Now().Add(time.Hour).UnixMilli(), "refresh_token": "private-refresh", "proxy_slot": "p",
	})
	cfg := map[string]any{
		"api_keys": []any{map[string]any{"id": "local", "key": "local-key", "realm": "cn"}},
		"codearts": map[string]any{"enabled": true}, "raccoon": map[string]any{"enabled": true, "client_version": "2.3.4"},
		"embeddings":  map[string]any{"enabled": true, "model": "china:bge-m3"},
		"proxy_slots": []any{map[string]any{"id": "p", "url": "socks5h://127.0.0.1:1", "enabled": true}},
	}
	return dir, cfg
}

func diskProviderPolicy(t *testing.T, dir string, cfg map[string]any) (*deepPolicy, map[string]dispatch.Account) {
	t.Helper()
	saveAuthority(t, filepath.Join(dir, "settings.json"), cfg)
	p, err := readDiskPolicy(dir)
	if err != nil {
		t.Fatal(err)
	}
	available := p.local.filter(p, p.Config)
	if len(available.Accounts) != len(p.Accounts) {
		t.Fatalf("authority rejected published accounts: %d of %d valid", len(available.Accounts), len(p.Accounts))
	}
	rows := map[string]dispatch.Account{}
	for _, a := range available.Accounts {
		if _, dup := rows[a.UID]; dup || !available.Revalidate(a) {
			t.Fatal("ambiguous or stale account", a.UID)
		}
		rows[a.UID] = a
	}
	return p, rows
}

func TestDiskProvidersAuthority(t *testing.T) {
	dir, cfg := diskProviderFixture(t)
	p, rows := diskProviderPolicy(t, dir, cfg)
	if len(rows) != 4 {
		t.Fatalf("got %d accounts", len(rows))
	}
	for _, a := range rows {
		raw, _ := json.Marshal(a.Headers)
		if a.Proxy != "socks5h://127.0.0.1:1" || strings.Contains(string(raw), "fixture-signing") || strings.Contains(string(raw), "private-refresh") {
			t.Fatal("proxy or credential isolation", a.UID)
		}
	}
	ca, rc, em := rows["ca"], rows["rc"], rows["embeddings:text"]
	if ca.URL != "http://127.0.0.1:1/snap/api/v2/chat/completions" || ca.Headers["x-auth-token"] != "fixture-ca" || ca.Signing["secret_access_key"] != "fixture-signing" ||
		!slices.Contains(ca.Models, "GLM-5.2") || !slices.Contains(ca.Models, "glm-5.3-flash") {
		t.Fatal("CodeArts policy")
	}
	if rc.URL != "http://127.0.0.1:1/llm/chat/completions" || rc.Headers["Authorization"] != "Bearer fixture-rc" || rc.Headers["x-client-version"] != "v2.3.4" || !slices.Equal(rc.Models, []string{"raccoon-8c4485", "raccoon-*", "sn-?*"}) {
		t.Fatal("Raccoon policy")
	}
	if ua := rc.Headers["User-Agent"]; ua == "" || strings.Contains(strings.ToLower(ua), "workbuddy2api") || !strings.Contains(ua, "Electron/") {
		t.Fatalf("unexpected Raccoon User-Agent: %q", ua)
	}
	if !p.Features["embeddings"] || p.EmbeddingRealms[em.UID] != "cn" || em.URL != "http://127.0.0.1:1/v2/embeddings" || !slices.Equal(em.Models, []string{"bge-m3"}) {
		t.Fatal("embedding policy")
	}
	// The engine bills and dispatches a materialized embedding under the text ID.
	em.Realm, em.UID = "cn", "text"
	filtered := p.local.filter(p, dispatch.Config{Accounts: []dispatch.Account{em}})
	if len(filtered.Accounts) != 1 || !filtered.Revalidate(em) {
		t.Fatal("embedding source not authorized")
	}
	saveAuthority(t, filepath.Join(dir, "raccoon", "state.json"), []any{map[string]any{"name": "rc", "manual_disabled": true}})
	if len(p.local.filter(p, p.Config).Accounts) != 3 {
		t.Fatal("revocation not immediate")
	}
	_, rows = diskProviderPolicy(t, dir, cfg)
	if _, ok := rows["rc"]; ok {
		t.Fatal("revoked account returned")
	}
}

func TestDiskProvidersModelsAndLimits(t *testing.T) {
	dir, cfg := diskProviderFixture(t)
	saveAuthority(t, filepath.Join(dir, "codearts", "state.json"), []any{map[string]any{
		"name": "ca", "disabled_models": []string{"GLM-5.1"}, "model_unusable": map[string]any{
			"glm-5.2": []any{"denied", time.Now().Unix()}, "glm-4.7": []any{"expired", time.Now().Unix() - 7200}},
	}})
	saveAuthority(t, filepath.Join(dir, "raccoon", "state.json"), []any{map[string]any{"name": "rc", "disabled_models": []string{"sn-blocked"}}})
	cfg["embeddings"] = map[string]any{"enabled": true, "max_inputs": 2}
	p, rows := diskProviderPolicy(t, dir, cfg)
	ca := rows["ca"]
	if slices.Contains(ca.Models, "GLM-5.1") || slices.Contains(ca.Models, "GLM-5.2") || !slices.Contains(ca.Models, "GLM-4.7") {
		t.Fatal("model restrictions")
	}
	if !slices.Equal(rows["rc"].Models, []string{"raccoon-8c4485"}) || p.Features["embeddings"] {
		t.Fatal("broadened model access")
	}
	cfg["codearts"] = map[string]any{"enabled": false}
	cfg["raccoon"] = map[string]any{"enabled": false}
	for _, model := range []string{"global:bge-m3", "all*", "abc?", "bad\nmodel"} {
		cfg["embeddings"] = map[string]any{"enabled": true, "model": model}
		p, rows = diskProviderPolicy(t, dir, cfg)
		if p.Features["embeddings"] || len(rows) != 1 {
			t.Fatal("invalid model or disabled provider", model)
		}
	}
}

func TestDiskProvidersFailClosed(t *testing.T) {
	dir, cfg := diskProviderFixture(t)
	cfg["proxy_slots"] = []any{map[string]any{"id": "p", "url": "127.0.0.1:1", "enabled": false}}
	_, rows := diskProviderPolicy(t, dir, cfg)
	if len(rows) != 0 {
		t.Fatal("disabled slot fell back to direct")
	}
	cfg["proxy_slots"] = []any{map[string]any{"id": "p", "url": "127.0.0.1:1"}}
	saveAuthority(t, filepath.Join(dir, "raccoon", "rc.json"), map[string]any{"uid": "rc", "access_token": "fixture", "expires_at": time.Now().Unix() + 5})
	saveAuthority(t, filepath.Join(dir, "codearts", "state.json"), []any{map[string]any{"name": "ca", "cool_until": time.Now().Unix() + 60}})
	diskFixtureAccount(t, dir, "text", map[string]any{"disabledModels": []string{"BGE-M3"}})
	p, rows := diskProviderPolicy(t, dir, cfg)
	if p.Features["embeddings"] || len(rows) != 1 {
		t.Fatal("expired, cooling or denied account published")
	}
	for _, base := range []string{"http://example.invalid", "https://u:p@example.invalid", "https://example.invalid?q=x", "http://127.0.0.1:0"} {
		t.Setenv("WB_RACCOON_LLM_BASE", base)
		if _, err := readDiskPolicy(dir); err == nil {
			t.Fatal("unsafe endpoint accepted")
		}
	}
}

func TestDiskProvidersCollisionAndScope(t *testing.T) {
	dir, cfg := diskProviderFixture(t)
	diskFixtureAccount(t, dir, "rc", map[string]any{"enabled": false})
	diskFixtureAccount(t, dir, "text", map[string]any{"poolScope": "media"})
	p, rows := diskProviderPolicy(t, dir, cfg)
	if _, ok := rows["rc"]; ok || p.Features["embeddings"] {
		t.Fatal("reserved ID or scope bypass")
	}
	diskFixtureAccount(t, dir, "text", map[string]any{"allowedModels": []string{"bge-m3"}})
	p, rows = diskProviderPolicy(t, dir, cfg)
	if !p.Features["embeddings"] || rows["embeddings:text"].Realm != "embeddings" {
		t.Fatal("embedding-only account lost")
	}
	t.Setenv("WB_POOL_SCOPE", "media")
	p, rows = diskProviderPolicy(t, dir, cfg)
	if p.Features["embeddings"] || len(rows) != 0 {
		t.Fatal("text endpoints in media-only process")
	}
}

// The in-process proxy is the only listener. Targets are deliberately unreachable
// loopback endpoints, so bypassing the configured proxy cannot pass this test.
func TestDiskProvidersLoopback(t *testing.T) {
	dir, cfg := diskProviderFixture(t)
	proxy := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet && r.URL.Path == "/snap/snap-manager/v1/statistics/plugin" {
			if !strings.HasPrefix(r.Header.Get("Authorization"), "SDK-HMAC-SHA256 Access=fixture-access, ") || r.Header.Get("X-Auth-Token") != "fixture-ca" {
				t.Error("CodeArts stats wire auth")
			}
			w.Header().Set("Content-Type", "application/json")
			io.WriteString(w, `{"metrics":[{"name":"usageTotalPackageCredit","package_credit_used":100}]}`)
			return
		}
		if r.Method != "POST" || !r.URL.IsAbs() || r.URL.Host != "127.0.0.1:1" {
			t.Error("expected HTTP proxy request")
			w.WriteHeader(400)
			return
		}
		auth := r.Header.Get("Authorization")
		w.Header().Set("Content-Type", "text/event-stream")
		switch r.URL.Path {
		case "/snap/api/v2/chat/completions":
			if !strings.HasPrefix(auth, "SDK-HMAC-SHA256 Access=fixture-access, ") || r.Header.Get("X-Auth-Token") != "fixture-ca" {
				t.Error("CodeArts wire auth")
			}
			io.WriteString(w, "data: {\"text\":\"loop-ca\",\"prompt_tokens\":3,\"completion_tokens\":2}\ndata: {\"text\":\"[DONE]\",\"error_code\":\"0\"}\n")
		case "/llm/chat/completions":
			if auth != "Bearer fixture-rc" || r.Header.Get("X-Client-Version") != "v2.3.4" {
				t.Error("Raccoon wire auth")
			}
			io.WriteString(w, "data: {\"choices\":[{\"delta\":{\"content\":\"loop-rc\"},\"finish_reason\":\"stop\"}]}\n\ndata: {\"choices\":[],\"usage\":{\"prompt_tokens\":2,\"completion_tokens\":7,\"total_tokens\":9}}\n\ndata: [DONE]\n\n")
		case "/v2/embeddings":
			if auth != "Bearer mock-at-text" {
				t.Error("embedding wire auth")
			}
			w.Header().Set("Content-Type", "application/json")
			io.WriteString(w, "{\"data\":[{\"embedding\":[1,0],\"index\":0}],\"usage\":{\"prompt_tokens\":4}}")
		default:
			t.Error("unexpected path")
			w.WriteHeader(404)
		}
	}))
	defer proxy.Close()
	cfg["proxy_slots"] = []any{map[string]any{"id": "p", "url": proxy.URL}}
	cfg["api_keys"] = []any{map[string]any{"id": "local", "key": "fixture-key"}}
	p, _ := diskProviderPolicy(t, dir, cfg)
	usage := t.TempDir()
	if err := ledger.InitializeEmpty(usage); err != nil {
		t.Fatal(err)
	}
	engine, err := openDeep(filepath.Join(usage, "ledger.sqlite3"), "provider-test")
	if err != nil {
		t.Fatal(err)
	}
	defer engine.store.Close()
	engine.standalone, engine.resident = true, true
	if !engine.install(p) {
		t.Fatal("policy not accepted")
	}
	g := newGateway(bootstrap{NativeRoutes: []string{"chat", "responses", "messages"}})
	g.deep = engine
	defer g.upstream.CloseIdleConnections()
	defer g.transport.CloseIdleConnections()
	for _, tc := range []struct {
		realm, path, body, marker string
		sum                       int64
	}{
		{"codearts", "/v1/chat/completions", "{\"model\":\"GLM-5.2\",\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}]}", "loop-ca", 5},
		{"raccoon", "/v1/chat/completions", "{\"model\":\"sn-kimi-k3\",\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}]}", "loop-rc", 14},
		{"cn", "/v1/embeddings", "{\"input\":[\"hi\"],\"model\":\"bge-m3\"}", "\"embedding\":[1,0]", 18},
	} {
		req := httptest.NewRequest("POST", tc.path, strings.NewReader(tc.body))
		req.Header.Set("X-Realm", tc.realm)
		req.Header.Set("Authorization", "Bearer fixture-key")
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		if !g.deepServe(w, req) || w.Code != 200 || !strings.Contains(w.Body.String(), tc.marker) {
			t.Fatalf("%s status %d: %s", tc.realm, w.Code, w.Body.String())
		}
		n, _, err := engine.store.Quota("local", 0)
		if err != nil || n != tc.sum {
			t.Fatalf("%s usage=%d err=%v", tc.realm, n, err)
		}
	}
}

func TestDiskProvidersInvalidAndRevoked(t *testing.T) {
	dir, cfg := diskProviderFixture(t)
	cfg["raccoon"] = map[string]any{"enabled": true, "include_upstream_hidden": false}
	_, rows := diskProviderPolicy(t, dir, cfg)
	if !slices.Equal(rows["rc"].Models, []string{"raccoon-8c4485"}) {
		t.Fatal("hidden models enabled")
	}
	rc := filepath.Join(dir, "raccoon", "rc.json")
	for _, change := range []map[string]any{
		{"session_capped": true}, {"access_token": "bad\r\nInjected: true"}, {"proxy_slot": "missing"},
		{"proxy": "file:///tmp"}, {"enabled": false}, {"expires_at": 0}, {"access_token": ""},
	} {
		doc := map[string]any{"uid": "rc", "access_token": "fixture-rc", "expires_at": time.Now().Unix() + 300}
		for key, value := range change {
			doc[key] = value
		}
		saveAuthority(t, rc, doc)
		_, rows = diskProviderPolicy(t, dir, cfg)
		if _, ok := rows["rc"]; ok {
			t.Fatal("unusable credential admitted", change)
		}
	}
	saveAuthority(t, filepath.Join(dir, "codearts", "state.json"), []any{map[string]any{"name": "ca"}, map[string]any{"name": "ca", "disabled": true}})
	_, rows = diskProviderPolicy(t, dir, cfg)
	if _, ok := rows["ca"]; ok {
		t.Fatal("ambiguous state accepted")
	}
	cfg["embeddings"] = map[string]any{"enabled": false}
	p, _ := diskProviderPolicy(t, dir, cfg)
	if p.Features["embeddings"] {
		t.Fatal("disabled embedding route enabled")
	}
	t.Setenv("WB_EMBEDDINGS_ENABLED", "1")
	p, _ = diskProviderPolicy(t, dir, cfg)
	if !p.Features["embeddings"] {
		t.Fatal("explicit local embedding override lost")
	}
}

func TestDiskProvidersCreditsSnapshot(t *testing.T) {
	now := float64(time.Now().Unix())
	for _, tc := range []struct {
		name string
		row  map[string]any
		want bool
	}{
		{"fresh_zero", map[string]any{"name": "ca", "credits_remain": 0.0, "credits_at": now - 60}, false},
		{"stale_zero", map[string]any{"name": "ca", "credits_remain": 0.0, "credits_at": now - 7*3600}, true},
		{"fresh_positive", map[string]any{"name": "ca", "credits_remain": 12.5, "credits_at": now - 60}, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir, cfg := diskProviderFixture(t)
			saveAuthority(t, filepath.Join(dir, "codearts", "state.json"), []any{tc.row})
			_, rows := diskProviderPolicy(t, dir, cfg)
			_, got := rows["ca"]
			if got != tc.want {
				t.Fatalf("%s: got %v want %v", tc.name, got, tc.want)
			}
		})
	}
}

func TestDiskProvidersRaccoonError200109AndFailover(t *testing.T) {
	dir, cfg := diskProviderFixture(t)
	cfg["wait_seconds"] = 30
	closedSeen := false
	failFirst := true
	proxy := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Connection") == "close" {
			closedSeen = true
		}
		if r.Header.Get("X-RACCOON-Session-ID") == "" || r.Header.Get("X-RACCOON-Turn-ID") == "" ||
			!strings.HasPrefix(r.Header.Get("User-Agent"), "AsyncOpenAI/Python") ||
			r.Header.Get("X-Stainless-Lang") != "python" {
			w.WriteHeader(http.StatusBadRequest)
			io.WriteString(w, "incomplete raccoon client fingerprint")
			return
		}
		if strings.Contains(r.Header.Get("Authorization"), "fixture-rc-bad") || (failFirst && strings.Contains(r.Header.Get("Authorization"), "fixture-rc-1")) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusTooManyRequests)
			io.WriteString(w, `{"error":{"code":200109,"message":"检测到异常调用，限制将在几小时后自动解除 [200109]","type":"rate_limit_error"}}`)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: {\"choices\":[{\"delta\":{\"content\":\"failover-ok\"},\"finish_reason\":\"stop\"}]}\n\ndata: {\"choices\":[],\"usage\":{\"prompt_tokens\":1,\"completion_tokens\":2,\"total_tokens\":3}}\n\ndata: [DONE]\n\n")
	}))
	defer proxy.Close()
	cfg["proxy_slots"] = []any{map[string]any{"id": "p", "url": proxy.URL}}
	cfg["api_keys"] = []any{map[string]any{"id": "local", "key": "fixture-key"}}

	// 1. Single Raccoon account hitting 429 [200109]: error body preserved, stored in SQLite,
	//    next request fails fast with 429 cooling message instead of waiting 30s.
	saveAuthority(t, filepath.Join(dir, "raccoon", "rc.json"), map[string]any{
		"uid": "rc", "access_token": "fixture-rc-bad", "expires_at": time.Now().Unix() + 300, "proxy_slot": "p",
	})
	p, rows := diskProviderPolicy(t, dir, cfg)
	if rows["rc"].MaxConcurrent != 2 {
		t.Fatalf("expected default Raccoon MaxConcurrent=2, got %d", rows["rc"].MaxConcurrent)
	}
	usageDir := t.TempDir()
	if err := ledger.InitializeEmpty(usageDir); err != nil {
		t.Fatal(err)
	}
	dbFile := filepath.Join(usageDir, "ledger.sqlite3")
	engine, err := openDeep(dbFile, "raccoon-200109-test")
	if err != nil {
		t.Fatal(err)
	}
	defer engine.store.Close()
	engine.standalone, engine.resident = true, true
	if !engine.install(p) {
		t.Fatal("policy not accepted")
	}
	g := newGateway(bootstrap{NativeRoutes: []string{"chat"}})
	g.deep = engine
	defer g.upstream.CloseIdleConnections()
	defer g.transport.CloseIdleConnections()

	postRaccoon := func() *httptest.ResponseRecorder {
		req := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"raccoon-8c4485","messages":[{"role":"user","content":"hi"}]}`))
		req.Header.Set("X-Realm", "raccoon")
		req.Header.Set("Authorization", "Bearer fixture-key")
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		g.deepServe(w, req)
		return w
	}

	w1 := postRaccoon()
	if w1.Code != 429 || !strings.Contains(w1.Body.String(), "200109") {
		t.Fatalf("expected upstream 200109 in client error, got %d: %s", w1.Code, w1.Body.String())
	}
	if !closedSeen {
		t.Fatal("expected Raccoon request to disable keep-alive (Connection: close)")
	}
	db, err := sql.Open("sqlite", dbFile)
	if err != nil {
		t.Fatal(err)
	}
	var rawBytes []byte
	err = db.QueryRow("SELECT raw FROM events ORDER BY id ASC LIMIT 1").Scan(&rawBytes)
	db.Close()
	if err != nil {
		t.Fatal(err)
	}
	ev := chatTestObject(t, rawBytes)
	if ev["error_code"] != "200109" || !strings.Contains(chatString(ev["message"]), "200109") {
		t.Fatalf("expected 200109 recorded in ledger events, got %v", ev)
	}

	start := time.Now()
	w2 := postRaccoon()
	if w2.Code != 429 || !strings.Contains(w2.Body.String(), "cooling down") || time.Since(start) > 2*time.Second {
		t.Fatalf("expected fast 429 cooling rejection, got %d in %v: %s", w2.Code, time.Since(start), w2.Body.String())
	}

	// 2. Multi-account 429 failover succeeds via the second healthy account.
	saveAuthority(t, filepath.Join(dir, "raccoon", "rc.json"), map[string]any{
		"uid": "rc1", "access_token": "fixture-rc-1", "expires_at": time.Now().Unix() + 300, "proxy_slot": "p",
	})
	saveAuthority(t, filepath.Join(dir, "raccoon", "rc2.json"), map[string]any{
		"uid": "rc2", "access_token": "fixture-rc-2", "expires_at": time.Now().Unix() + 300, "proxy_slot": "p",
	})
	p2, _ := diskProviderPolicy(t, dir, cfg)
	engine.pool = dispatch.New()
	if !engine.install(p2) {
		t.Fatal("failover policy not accepted")
	}
	w3 := postRaccoon()
	if w3.Code != 200 || !strings.Contains(w3.Body.String(), "failover-ok") {
		t.Fatalf("expected 429 failover to succeed via 2nd account, got %d: %s", w3.Code, w3.Body.String())
	}
}

func TestRaccoonClientAlignAndSanitize(t *testing.T) {
	cfg, err := diskThirdPartySettings("raccoon", diskFields{})
	if err != nil {
		t.Fatalf("diskThirdPartySettings: %v", err)
	}
	if cfg.version != "v1.3.2" {
		t.Fatalf("default version=%q, want v1.3.2", cfg.version)
	}
	acct, ok := cfg.account(diskCredential{
		UID:            "rc-dev",
		RaccoonToken:   "fixture-token",
		ClientDeviceID: "57710567-a5a5-4e92-8f64-2b89cb45d74b",
	}, "raccoon", "")
	if !ok {
		t.Fatal("expected valid raccoon account")
	}
	if v := acct.Headers["X-Client-Device-ID"]; v != "" {
		t.Fatalf("chat account headers leaked control-plane X-Client-Device-ID=%q", v)
	}
	if acct.Headers["x-client-version"] != "v1.3.2" {
		t.Fatalf("x-client-version=%q", acct.Headers["x-client-version"])
	}
	if !strings.Contains(acct.Headers["User-Agent"], "RaccoonDesktop/1.3.2") {
		t.Fatalf("User-Agent=%q, want RaccoonDesktop/1.3.2", acct.Headers["User-Agent"])
	}

	payload, err := providerChatBody("raccoon", "chat", "sn-deepseek-v4-1-flash-1214", providerObject{
		"messages": []any{
			map[string]any{"role": "system", "content": "You are Claude Code, Anthropic's official CLI for Claude."},
			map[string]any{"role": "user", "content": "hello"},
		},
		"tools": []any{
			map[string]any{
				"type": "function",
				"function": map[string]any{
					"name":        "run_cmd",
					"description": testClaudeIntro,
					"parameters":  map[string]any{"type": "object"},
				},
			},
		},
	})
	if err != nil {
		t.Fatalf("providerChatBody: %v", err)
	}
	msgs, _ := payload["messages"].([]any)
	sysText := chatString(chatMap(msgs[0])["content"])
	if strings.Contains(strings.ToLower(sysText), "claude code") {
		t.Fatalf("system prompt was not sanitized: %q", sysText)
	}
	tools, _ := payload["tools"].([]any)
	toolDesc := chatString(chatMap(chatMap(tools[0])["function"])["description"])
	if strings.Contains(strings.ToLower(toolDesc), "claude code") {
		t.Fatalf("tool description was not sanitized: %q", toolDesc)
	}
}

func TestRaccoonThinkingLevelMappingAndDefault(t *testing.T) {
	for _, tc := range []struct {
		effort string
		want   string
	}{
		{"minimal", "level_1"},
		{"low", "level_1"},
		{"medium", "level_3"},
		{"high", "level_5"},
		{"max", "level_5"},
		{"none", "off"},
		{"off", "off"},
	} {
		out, err := providerChatBody("raccoon", "chat", "sn-deepseek-v4-1-flash-1214", providerObject{
			"messages":         []any{map[string]any{"role": "user", "content": "hi"}},
			"reasoning_effort": tc.effort,
		})
		if err != nil {
			t.Fatalf("%s: %v", tc.effort, err)
		}
		if got := chatString(out["raccoon_thinking_level"]); got != tc.want {
			t.Fatalf("effort %q -> raccoon_thinking_level=%q, want %q", tc.effort, got, tc.want)
		}
		if _, leaked := out["reasoning_effort"]; leaked {
			t.Fatalf("effort %q leaked reasoning_effort", tc.effort)
		}
	}

	explicit, err := providerChatBody("raccoon", "chat", "sn-deepseek-v4-1-flash-1214", providerObject{
		"messages":               []any{map[string]any{"role": "user", "content": "hi"}},
		"reasoning_effort":       "max",
		"raccoon_thinking_level": "level_2",
	})
	if err != nil || explicit["raccoon_thinking_level"] != "level_2" || explicit["reasoning_effort"] != nil {
		t.Fatalf("explicit override mismatch: err=%v out=%v", err, explicit)
	}

	var gotBody map[string]any
	g, a := providerFixture(t, "raccoon", func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		_ = json.Unmarshal(raw, &gotBody)
		w.Header().Set("Content-Type", "application/json")
		io.WriteString(w, `{"choices":[{"message":{"role":"assistant","content":"ok"}}],"usage":{"total_tokens":1}}`)
	})
	g.deep = &deepEngine{}
	g.deep.policy.Store(&deepPolicy{
		ModelEfforts: map[string]string{"sn-deepseek-v4-1-flash-1214": "high"},
	})
	w := httptest.NewRecorder()
	if _, _, err := g.deepProvider(w, httptest.NewRequest("POST", "/", nil), a, "chat", providerInput(t, providerChatFixture), "sn-deepseek-v4-1-flash-1214"); err != nil {
		t.Fatalf("deepProvider: %v", err)
	}
	if gotBody["raccoon_thinking_level"] != "level_5" || gotBody["reasoning_effort"] != nil {
		t.Fatalf("policy default effort not mapped for raccoon: %v", gotBody)
	}
}
