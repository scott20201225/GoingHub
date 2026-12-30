package main

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func diskFixtureAccount(t *testing.T, dir, id string, fields map[string]any) {
	t.Helper()
	doc := map[string]any{"uid": id, "realm": "cn", "product": "workbuddy", "accessToken": "mock-at-" + id, "refreshToken": "mock-rt-" + id, "expiresAt": time.Now().Unix() + 3600, "enabled": true, "credits": 500}
	for k, v := range fields {
		doc[k] = v
	}
	saveAuthority(t, filepath.Join(dir, id+".json"), doc)
}

func TestDiskAccountsColdRenew(t *testing.T) {
	t.Setenv("WB_CN_CHAT_UPSTREAM", "http://127.0.0.1:1")
	dir := t.TempDir()
	now := time.Now().Unix()
	for _, key := range []string{"enabled", "accountBanned", "refreshRevoked", "refreshToken", "expired"} {
		fields := map[string]any{"expiresAt": (now - 60) * 1000}
		switch key {
		case "expired":
			fields["tokenExpired"] = true
		case "enabled":
			fields[key] = false
		case "refreshToken":
			fields[key] = ""
		default:
			fields[key] = true
		}
		diskFixtureAccount(t, dir, key, fields)
	}
	saveAuthority(t, filepath.Join(dir, "settings.json"), map[string]any{"api_keys": []any{map[string]any{"id": "test-key", "key": "test-local-secret", "enabled": true, "realm": "cn"}}})
	p, err := readDiskPolicy(dir)
	if err != nil {
		t.Fatal(err)
	}
	d := &deepEngine{resident: true, standalone: true}
	if !d.install(p) || len(p.Accounts) != 0 || len(p.Renew) != 1 || p.Renew["expired"] != now-60 || d.renewDue(p, now) != "expired" || d.renewDue(p, now) != "" {
		t.Fatal("expired-only cold start cannot schedule exactly one renewal")
	}
}

func TestDiskAccountsHarness(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("WB_CN_CHAT_UPSTREAM", "http://127.0.0.1:12345/")
	diskFixtureAccount(t, dir, "mock-cn-acct-1", map[string]any{"priority": 7, "weight": 3, "domain": "copilot.tencent.com", "proxySlot": "slot-1", "disabledModels": []string{"GLM-5.3"}, "modelCaps": map[string]any{"glm-5.2": map[string]any{"reset": time.Now().Unix() + 600}}})
	settings := []byte(`{"proxy_slots":[{"id":"slot-1","url":"socks5h://127.0.0.1:1108"}],"desktop_chat_compat":true,"limits":{"daily_token_limit":{"global":4},"daily_credit_limit":{"cn":4},"model_daily_token_limit":{"global":3,"cn":2},"reserve_credits":{"global":600,"cn":20}}}`)
	p := &deepPolicy{Default: "cn", Features: map[string]bool{"messages": true}}
	if e := diskAccounts(dir, settings, p); e != nil || len(p.Accounts) != 1 {
		t.Fatal("harness rejected", e)
	}
	a := p.Accounts[0]
	if a.Proxy != "socks5h://127.0.0.1:1108" || a.URL != "http://127.0.0.1:12345/v2/chat/completions" || a.Priority != 7 || a.Weight != 3 || a.Headers["Authorization"] != "Bearer mock-at-mock-cn-acct-1" || p.Profiles[a.UID] != "desktop_compat" || p.Renew[a.UID] != a.Expires || !p.Features["messages"] || p.Default != "cn" {
		t.Fatal("harness routing")
	}
	if !slices.Contains(a.Models, "deepseek-v4.1-flash") || slices.Contains(a.Models, "glm-5.3") || slices.Contains(a.Models, "glm-5.2") || !slices.Equal(a.Models, p.RouteModels[a.UID]["chat"]) {
		t.Fatal("model permissions")
	}
	b, _ := json.Marshal(p)
	if strings.Contains(string(b), "mock-rt-") {
		t.Fatal("refresh token leaked")
	}
	for _, raw := range []string{"{}", `{"proxy_slots":[{"id":"slot-1","url":"http://127.0.0.1:9999","enabled":false}]}`, `{"proxy_slots":[{"id":"slot-1","url":"file:///tmp"}]}`} {
		if diskAccounts(dir, []byte(raw), p) != nil || len(p.Accounts) != 0 || len(p.Renew) != 0 {
			t.Fatal("invalid proxy fell back to direct")
		}
	}
}

func TestDiskAccountsGuards(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("WB_CN_CHAT_UPSTREAM", "")
	for i, fields := range []map[string]any{
		{"dailyTokenLimit": 1}, {"dailyCreditLimit": 1}, {"modelDailyTokenLimit": 2}, {"daily_token_limit": 1},
		{"permissions": []string{"unknown"}}, {"poolScope": "media"}, {"realm": "unknown"}, {"tokenExpired": true}, {"enabled": false}, {"product": "unknown"},
		{"credits": map[string]any{"remain": 40}}, {"credits": nil}, {"reserveCreditsOverride": 600}, {"accessToken": "bad\r\nInjected: x"},
		{"models": []string{"not-in-catalog"}}, {"cooldownUntil": time.Now().Unix() + 60}, {"modelCaps": nil}, {"accessToken": "bad", "expiresAt": 0},
	} {
		diskFixtureAccount(t, dir, string(rune('a'+i)), fields)
	}
	diskFixtureAccount(t, dir, "valid", map[string]any{"credits": map[string]any{"remain": 41}})
	raw := []byte(`{"daily_token_limit":7,"daily_credit_limit":3,"model_daily_token_limit":1,"pool_separation_enabled":true,"reserve_credits":40}`)
	p := &deepPolicy{}
	if err := diskAccounts(dir, raw, p); err != nil || len(p.Accounts) != 1 || p.Accounts[0].UID != "valid" {
		t.Fatal("incorrect account guards", err)
	}
	for _, raw := range []string{"null", "{", `{"proxy_slots":[{"id":"a"},{"id":"a"}]}`, `{"identity":{"private_data":"?"}}`} {
		if diskAccounts(dir, []byte(raw), &deepPolicy{}) == nil {
			t.Fatal("invalid settings accepted")
		}
	}
}

func TestDiskAccountsStaticAndIntl(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("WB_CN_CHAT_UPSTREAM", "")
	t.Setenv("WB_INTL_MODEL_ALIAS", "on")
	saveAuthority(t, filepath.Join(dir, "imported.json"), map[string]any{"source": "api_key", "apiKey": true, "accessToken": "ck_fixture.secret", "expiresAt": 0, "product": "vscode"})
	exp := time.Now().Unix() + 300
	payload, _ := json.Marshal(map[string]any{"sub": "intl-1", "exp": exp, "iss": "https://www.workbuddy.ai", "enterprise_id": "test-org"})
	token := "header." + base64.RawURLEncoding.EncodeToString(payload) + ".sig"
	saveAuthority(t, filepath.Join(dir, "intl.json"), map[string]any{"accessToken": token, "product": "cli", "deviceToken": "cn-only", "disabledModels": []string{"deepseek-v4.1-flash-sg"}})
	p := &deepPolicy{}
	if e := diskAccounts(dir, []byte("{}"), p); e != nil || len(p.Accounts) != 2 {
		t.Fatal("missing account", e)
	}
	a, b := p.Accounts[0], p.Accounts[1]
	if a.UID != "apikey-fixture" || a.Headers["X-API-Key"] != "ck_fixture.secret" || a.Realm != "cn" || a.Expires != 0 || p.Profiles[a.UID] != "vscode" || a.URL != "https://www.workbuddy.cn/v2/chat/completions" {
		t.Fatal("static key routing")
	}
	if b.UID != "intl-1" || b.Expires != exp || b.Realm != "intl" || b.Headers["X-Enterprise-Id"] != "test-org" || b.Headers["X-Device-Token"] != "" || p.Profiles[b.UID] != "cli" || b.URL != "https://www.workbuddy.ai/v2/chat/completions" || slices.Contains(b.Models, "deepseek-v4.1-flash") || len(p.Renew) > 0 {
		t.Fatal("intl routing")
	}
}

func TestDiskAccountsIntlFlashAliasDefault(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("WB_CN_CHAT_UPSTREAM", "")
	exp := time.Now().Unix() + 300
	payload, _ := json.Marshal(map[string]any{"sub": "intl-flash", "exp": exp, "iss": "https://www.workbuddy.ai"})
	token := "header." + base64.RawURLEncoding.EncodeToString(payload) + ".sig"
	saveAuthority(t, filepath.Join(dir, "intl.json"), map[string]any{"accessToken": token, "product": "cli", "disabledModels": []string{"deepseek-v4.1-flash-sg"}})
	for _, env := range []string{"", "auto", "0", "false"} {
		t.Setenv("WB_INTL_MODEL_ALIAS", env)
		p := &deepPolicy{}
		if e := diskAccounts(dir, []byte("{}"), p); e != nil || len(p.Accounts) != 1 {
			t.Fatalf("env=%q failed: %v", env, e)
		}
		if got := p.IntlModels["deepseek-v4.1-flash"]; got != "" {
			t.Fatalf("env=%q unexpectedly mapped flash -> %q", env, got)
		}
		if !slices.Contains(p.Accounts[0].Models, "deepseek-v4.1-flash") {
			t.Fatalf("env=%q dropped free deepseek-v4.1-flash when -sg disabled: %v", env, p.Accounts[0].Models)
		}
	}
	for _, env := range []string{"1", "force", "on"} {
		t.Setenv("WB_INTL_MODEL_ALIAS", env)
		p := &deepPolicy{}
		if e := diskAccounts(dir, []byte("{}"), p); e != nil {
			t.Fatalf("env=%q failed: %v", env, e)
		}
		if got := p.IntlModels["deepseek-v4.1-flash"]; got != "deepseek-v4.1-flash-sg" {
			t.Fatalf("env=%q expected flash-sg alias, got %q", env, got)
		}
	}
}

func TestDiskAccountsUsesActiveAgentModels(t *testing.T) {
	dir := t.TempDir()
	catDir := t.TempDir()
	t.Setenv("WB_CN_CHAT_UPSTREAM", "")
	t.Setenv("WB_PROXY_CATALOG_DIR", catDir)
	exp := time.Now().Unix() + 300
	payload, _ := json.Marshal(map[string]any{"sub": "intl-active", "exp": exp, "iss": "https://www.workbuddy.ai"})
	token := "header." + base64.RawURLEncoding.EncodeToString(payload) + ".sig"
	saveAuthority(t, filepath.Join(dir, "intl.json"), map[string]any{"accessToken": token, "product": "cli"})
	saveAuthority(t, filepath.Join(catDir, "product-config-intl.json"), map[string]any{
		"data": map[string]any{
			"agents": []map[string]any{{
				"name":   "cli",
				"models": []string{"deepseek-v4.1-flash", "future-chat-v9", "auto", "kling-video-v3"},
			}},
			"models": []map[string]any{
				{"id": "deepseek-v4.1-flash"},
				{"id": "future-chat-v9"},
				{"id": "deepseek-r1-0528"},
				{"id": "auto"},
				{"id": "kling-video-v3"},
			},
		},
	})
	p := &deepPolicy{}
	if e := diskAccounts(dir, []byte("{}"), p); e != nil || len(p.Accounts) != 1 {
		t.Fatalf("active catalog failed: %v", e)
	}
	if got, want := p.Accounts[0].Models, []string{"deepseek-v4.1-flash", "future-chat-v9"}; !slices.Equal(got, want) {
		t.Fatalf("active agent models=%v, want %v", got, want)
	}
}

func TestDiskAccountsKeepsMetaDefaultAndFreeModels(t *testing.T) {
	dir := t.TempDir()
	catDir := t.TempDir()
	t.Setenv("WB_CN_CHAT_UPSTREAM", "")
	t.Setenv("WB_PROXY_CATALOG_DIR", catDir)
	exp := time.Now().Unix() + 300
	payload, _ := json.Marshal(map[string]any{"sub": "cn-keep", "exp": exp, "iss": "https://www.workbuddy.cn"})
	token := "header." + base64.RawURLEncoding.EncodeToString(payload) + ".sig"
	// The live agents[].models list omits hy4flash / hy4flash-free, but the
	// models[] metadata still defines them (isDefault / confirmed-free). They
	// must stay in the advertised catalogue instead of being dropped like
	// legacy ids.
	saveAuthority(t, filepath.Join(dir, "cn.json"), map[string]any{"accessToken": token, "product": "cli", "realm": "cn"})
	saveAuthority(t, filepath.Join(catDir, "product-config-cn.json"), map[string]any{
		"data": map[string]any{
			"agents": []map[string]any{{
				"name":   "cli",
				"models": []string{"deepseek-v4.1-flash", "hy4.1-flash", "auto", "kling-video-v3"},
			}},
			"models": []map[string]any{
				{"id": "deepseek-v4.1-flash"},
				{"id": "hy4.1-flash"},
				{"id": "hy4flash", "isDefault": true},
				{"id": "hy4flash-free"},
				{"id": "auto"},
				{"id": "kling-video-v3"},
			},
		},
	})
	p := &deepPolicy{}
	if e := diskAccounts(dir, []byte("{}"), p); e != nil || len(p.Accounts) != 1 {
		t.Fatalf("catalog keep failed: %v", e)
	}
	models := p.Accounts[0].Models
	for _, want := range []string{"deepseek-v4.1-flash", "hy4.1-flash", "hy4flash", "hy4flash-free"} {
		if !slices.Contains(models, want) {
			t.Fatalf("expected %q in cn models, got %v", want, models)
		}
	}
	for _, reject := range []string{"auto", "kling-video-v3"} {
		if slices.Contains(models, reject) {
			t.Fatalf("rejected %q, got %v", reject, models)
		}
	}
}

func TestDiskAccountsDynamicCatalogAndNewModels(t *testing.T) {
	dir := t.TempDir()
	catDir := t.TempDir()
	t.Setenv("WB_CN_CHAT_UPSTREAM", "")
	t.Setenv("WB_PROXY_CATALOG_DIR", catDir)
	exp := time.Now().Unix() + 300
	payload, _ := json.Marshal(map[string]any{"sub": "intl-cat", "exp": exp, "iss": "https://www.workbuddy.ai"})
	token := "header." + base64.RawURLEncoding.EncodeToString(payload) + ".sig"
	saveAuthority(t, filepath.Join(dir, "intl.json"), map[string]any{"accessToken": token, "product": "cli"})
	saveAuthority(t, filepath.Join(catDir, "product-config-intl.json"), map[string]any{
		"data": map[string]any{
			"models": []map[string]any{
				{"id": "hy4flash"},
				{"id": "hy4flash-free"},
				{"id": "future-chat-v9"},
				{"id": "auto"},
				{"id": "wb-lite"},
				{"id": "codewise-jump"},
				{"id": "kling-video-v3"},
				{"id": "minimax-video-h3", "tags": []string{"text-to-video"}},
				{"id": "img-only", "imageGeneration": map[string]any{}},
			},
		},
	})
	p := &deepPolicy{}
	if e := diskAccounts(dir, []byte("{}"), p); e != nil || len(p.Accounts) != 1 {
		t.Fatalf("dynamic catalog failed: %v", e)
	}
	models := p.Accounts[0].Models
	for _, want := range []string{"hy4flash", "hy4flash-free", "hy4std", "minimax-m4", "glm-5.4", "future-chat-v9"} {
		if !slices.Contains(models, want) {
			t.Fatalf("expected %q in intl models, got %v", want, models)
		}
	}
	for _, reject := range []string{"auto", "wb-lite", "codewise-jump", "kling-video-v3", "minimax-video-h3", "img-only"} {
		if slices.Contains(models, reject) {
			t.Fatalf("non-chat model %q leaked into intl models: %v", reject, models)
		}
	}
}

func TestDiskDeviceTokenPrecedenceAndIntlOptIn(t *testing.T) {
	resetDiskDeviceTokenCache()
	t.Cleanup(resetDiskDeviceTokenCache)
	dir := t.TempDir()
	tokFile := filepath.Join(dir, "device-token.txt")
	if err := os.WriteFile(tokFile, []byte("  v3:from-file\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg := diskUpstreamDeviceConfig{DeviceToken: "from-literal", DeviceTokenFile: tokFile}
	if got := resolveDiskDeviceToken(dir, cfg, "cn", "u1", "from-acct", "from-legacy"); got != "v3:from-file" {
		t.Fatalf("expected file token to win for cn, got %q", got)
	}
	if got := resolveDiskDeviceToken(dir, cfg, "intl", "u1", "from-acct", "from-legacy"); got != "" {
		t.Fatalf("expected intl disabled by default, got %q", got)
	}
	cfg.DeviceTokenIntl = true
	if got := resolveDiskDeviceToken(dir, cfg, "intl", "u1", "from-acct", "from-legacy"); got != "v3:from-file" {
		t.Fatalf("expected intl opt-in to send file token, got %q", got)
	}
	if err := os.WriteFile(tokFile, []byte(""), 0o600); err != nil {
		t.Fatal(err)
	}
	resetDiskDeviceTokenCache()
	if got := resolveDiskDeviceToken(dir, cfg, "cn", "u1", "from-acct", "from-legacy"); got != "from-acct" {
		t.Fatalf("expected account fallback when file empty, got %q", got)
	}
	if got := resolveDiskDeviceToken(dir, cfg, "cn", "u1", "", "from-legacy"); got != "from-legacy" {
		t.Fatalf("expected legacy fallback, got %q", got)
	}
	if got := resolveDiskDeviceToken(dir, cfg, "cn", "u1", "", ""); got != "from-literal" {
		t.Fatalf("expected global literal fallback, got %q", got)
	}
}

func TestDiskDeviceTokenAcceptsSDKLengthTokens(t *testing.T) {
	resetDiskDeviceTokenCache()
	t.Cleanup(resetDiskDeviceTokenCache)
	dir := t.TempDir()
	tokFile := filepath.Join(dir, "device-token.txt")
	// #264 / 128 KiB: 官方 native/turing-sdk 产出的 v3 令牌常见 1054-1222 字节，Windows 5.13.2 实测可达 28-38 KB。
	for _, length := range []int{1054, 1222, 38322, 98304} {
		token := "v3:" + strings.Repeat("A", length-3)
		if err := os.WriteFile(tokFile, []byte(token+"\n"), 0o600); err != nil {
			t.Fatal(err)
		}
		resetDiskDeviceTokenCache()
		if got := readDiskDeviceTokenFile(tokFile); got != token {
			t.Fatalf("expected %d-byte token to load, got len=%d", length, len(got))
		}
	}
	if err := os.WriteFile(tokFile, []byte("v3:"+strings.Repeat("B", diskDeviceTokenMaxBytes)), 0o600); err != nil {
		t.Fatal(err)
	}
	resetDiskDeviceTokenCache()
	if got := readDiskDeviceTokenFile(tokFile); got != "" {
		t.Fatalf("expected oversized token to be rejected, got len=%d", len(got))
	}
}

func TestDiskDeviceTokenDirectoryPushAndValidation(t *testing.T) {
	resetDiskDeviceTokenCache()
	t.Cleanup(resetDiskDeviceTokenCache)
	dir := t.TempDir()
	tokDir := filepath.Join(dir, "tokens")
	if err := os.MkdirAll(tokDir, 0o700); err != nil {
		t.Fatal(err)
	}
	_ = os.WriteFile(filepath.Join(tokDir, "default.txt"), []byte("v3:default\n"), 0o600)
	_ = os.WriteFile(filepath.Join(tokDir, "u1.txt"), []byte("v3:u1-file\n"), 0o600)
	_ = os.WriteFile(filepath.Join(tokDir, "bad.txt"), []byte("v3:bad space\n"), 0o600)

	if got := readDiskDeviceTokenFile(filepath.Join(tokDir, "bad.txt")); got != "" {
		t.Fatalf("expected invalid visible-ASCII token to be rejected, got %q", got)
	}
	cfg := diskUpstreamDeviceConfig{DeviceToken: "v3:literal", DeviceTokenFile: tokDir}
	if got := resolveDiskDeviceToken(dir, cfg, "cn", "u1", "v3:acct", ""); got != "v3:u1-file" {
		t.Fatalf("expected dir u1.txt, got %q", got)
	}
	if got := resolveDiskDeviceToken(dir, cfg, "cn", "missing", "v3:acct", ""); got != "" {
		t.Fatalf("expected strict no-fallback for missing UID in directory mode, got %q", got)
	}
	if got := resolveDiskDeviceToken(dir, cfg, "cn", "", "", ""); got != "v3:default" {
		t.Fatalf("expected default.txt for empty UID, got %q", got)
	}

	// Shared pushed state (.wb-device-tokens.state)
	now := float64(time.Now().Unix())
	state := diskPushedState{
		Accounts: map[string]diskPushedTokenEntry{
			"u1":  {Token: "v3:push-u1", UpdatedAt: now, ExpiresAt: now + 600},
			"exp": {Token: "v3:expired", UpdatedAt: now - 100, ExpiresAt: now - 10},
		},
	}
	raw, _ := json.Marshal(state)
	if err := os.WriteFile(filepath.Join(dir, diskDeviceTokenPushFile), raw, 0o600); err != nil {
		t.Fatal(err)
	}
	resetDiskDeviceTokenCache()
	if got := resolveDiskDeviceToken(dir, cfg, "cn", "u1", "v3:acct", ""); got != "v3:push-u1" {
		t.Fatalf("expected per-UID push to beat directory file, got %q", got)
	}
	cfgNoDir := diskUpstreamDeviceConfig{DeviceToken: "v3:literal"}
	if got := resolveDiskDeviceToken(dir, cfgNoDir, "cn", "u2", "", ""); got != "" {
		t.Fatalf("expected perUIDOnly to suppress global literal fallback, got %q", got)
	}
	if got := resolveDiskDeviceToken(dir, cfgNoDir, "cn", "exp", "", ""); got != "" {
		t.Fatalf("expected expired pushed token to be dropped, got %q", got)
	}
}

func TestDiskDeviceTokenCLIDefaultAndIntlGate(t *testing.T) {
	dir := t.TempDir()
	cfg := diskUpstreamDeviceConfig{DeviceToken: "v3:cli-tok"}
	if !diskDeviceTokenAllowed(cfg, "cn") {
		t.Fatal("expected CN device token enabled by default")
	}
	if diskDeviceTokenAllowed(cfg, "intl") {
		t.Fatal("expected Intl device token disabled by default")
	}
	opts := &diskAccountOptions{AccountsDir: dir, Upstream: cfg}
	doc := diskCredential{UID: "u-cli", Realm: "cn", AccessToken: "tok-1"}
	info := diskAccountDetails{Product: "cli", Domain: "copilot.tencent.com"}
	if _, _, h, _, ok := diskIdentity(doc, info, opts); !ok || h["X-Device-Token"] != "v3:cli-tok" {
		t.Fatalf("expected X-Device-Token for CN CLI by default, ok=%v tok=%q", ok, h["X-Device-Token"])
	}
	docIntl := diskCredential{UID: "u-cli-intl", Realm: "intl", AccessToken: "tok-2"}
	infoIntl := diskAccountDetails{Product: "cli", Domain: "www.workbuddy.ai"}
	if _, _, h, _, ok := diskIdentity(docIntl, infoIntl, opts); !ok || h["X-Device-Token"] != "" {
		t.Fatalf("expected no X-Device-Token for Intl CLI when DeviceTokenIntl=false, ok=%v tok=%q", ok, h["X-Device-Token"])
	}
	opts.Upstream.DeviceTokenIntl = true
	if _, _, h, _, ok := diskIdentity(docIntl, infoIntl, opts); !ok || h["X-Device-Token"] != "v3:cli-tok" {
		t.Fatalf("expected X-Device-Token for Intl CLI when DeviceTokenIntl=true, ok=%v tok=%q", ok, h["X-Device-Token"])
	}
}

func TestDiskDeviceTokenLargeV3Limit(t *testing.T) {
	dir := t.TempDir()
	tokFile := filepath.Join(dir, "device-token.txt")
	large := "v3:" + strings.Repeat("A", 38319)
	if err := os.WriteFile(tokFile, []byte(large+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	resetDiskDeviceTokenCache()
	cfg := diskUpstreamDeviceConfig{DeviceTokenFile: tokFile}
	if got := resolveDiskDeviceToken(dir, cfg, "cn", "u1", "", ""); got != large {
		t.Fatalf("expected 38KB token accepted, got len=%d", len(got))
	}
	tooBig := "v3:" + strings.Repeat("B", diskDeviceTokenMaxBytes)
	if err := os.WriteFile(tokFile, []byte(tooBig+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	resetDiskDeviceTokenCache()
	if got := resolveDiskDeviceToken(dir, cfg, "cn", "u1", "", ""); got != "" {
		t.Fatalf("expected >64KB token rejected, got len=%d", len(got))
	}
}

func TestDiskAccountsAllowUnlistedChatModelsSafely(t *testing.T) {
	dir := t.TempDir()
	// Catalog omits hy4flash-free completely (neither agents[].models nor models[]).
	catDir := filepath.Join(dir, "catalog")
	if err := os.MkdirAll(catDir, 0o700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("WB_PROXY_CATALOG_DIR", catDir)
	cat := `{"data":{"agents":[{"name":"cli","models":["hy4.1-flash","deepseek-v4.1-flash"]}],"models":[{"id":"hy4.1-flash"},{"id":"deepseek-v4.1-flash"}]}}`
	if err := os.WriteFile(filepath.Join(catDir, "product-config-cn.json"), []byte(cat), 0o600); err != nil {
		t.Fatal(err)
	}
	exp := time.Now().Add(time.Hour).Unix()
	future := time.Now().Add(30 * time.Minute).Unix()
	writeAcct := func(uid, extra string) {
		body := fmt.Sprintf(`{"uid":%q,"accessToken":"tok-%s","domain":"copilot.tencent.com","expiresAt":%d%s}`, uid, uid, exp, extra)
		if err := os.WriteFile(filepath.Join(dir, uid+".json"), []byte(body), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	writeAcct("cn-open", "")
	writeAcct("cn-cool", fmt.Sprintf(`,"modelCooldowns":{"hy4flash-free":%d}`, future))
	writeAcct("cn-allow", `,"allowedModels":["hy4.1-flash"]`)

	p := &deepPolicy{}
	if err := diskAccounts(dir, []byte(`{}`), p); err != nil {
		t.Fatalf("diskAccounts failed: %v", err)
	}
	byUID := map[string]dispatch.Account{}
	for _, a := range p.Accounts {
		byUID[a.UID] = a
	}
	openAcct := byUID["cn-open"]
	if slices.Contains(openAcct.Models, "*") || slices.Contains(openAcct.Models, "hy4flash-free") {
		t.Fatalf("catalog Models must stay clean without wildcard or removed IDs: %v", openAcct.Models)
	}
	if !openAcct.AllowUnlistedChat {
		t.Fatal("expected WorkBuddy cn account to have AllowUnlistedChat=true")
	}

	pool := dispatch.New()
	cfg := dispatch.Config{
		Accounts: p.Accounts,
		Keys: []dispatch.Key{
			{ID: "k-all", Secret: "s-all", Enabled: true},
			{ID: "k-only", Secret: "s-only", Enabled: true, Models: []string{"hy4.1-flash"}},
		},
	}
	// Unrestricted key succeeds on unlisted hy4flash-free and future promo model, and picks cn-open only.
	for _, unlisted := range []string{"hy4flash-free", "future-promo-free"} {
		lease, code, err := pool.Acquire(context.Background(), cfg, dispatch.Input{Secret: "s-all", Model: unlisted, Realm: "cn"}, nil)
		if err != nil || code != 200 {
			t.Fatalf("expected unlisted model %q admitted, got code=%d err=%v", unlisted, code, err)
		}
		if unlisted == "hy4flash-free" && lease.Account.UID != "cn-open" {
			t.Fatalf("expected cooling/allowlist accounts skipped for hy4flash-free, got %s", lease.Account.UID)
		}
		lease.Release(200)
	}
	// Restricted API key is still rejected with 403.
	if _, code, err := pool.Acquire(context.Background(), cfg, dispatch.Input{Secret: "s-only", Model: "hy4flash-free", Realm: "cn"}, nil); code != 403 || err == nil {
		t.Fatalf("expected restricted key rejected with 403, got code=%d err=%v", code, err)
	}
	// CodeArts/non-WorkBuddy accounts without AllowUnlistedChat must still reject unlisted models.
	ca := dispatch.Account{UID: "ca-1", Realm: "codearts", Enabled: true, URL: "https://example.com/v2/chat/completions", Models: []string{"glm-5.2"}}
	if ca.AllowsModel("hy4flash-free") {
		t.Fatal("codearts account must not accept unlisted models")
	}
	// Clear error message helper check.
	if msg := admissionRejectMessage(403, errors.New("model not permitted")); msg != "model not permitted for this api key" {
		t.Fatalf("unexpected error message: %q", msg)
	}
	if msg := admissionRejectMessage(503, errors.New("no eligible account")); msg != "no eligible account for requested model" {
		t.Fatalf("unexpected error message: %q", msg)
	}
}

func TestDiskAccountsApiDynamicProxySlot(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("WB_CN_CHAT_UPSTREAM", "http://127.0.0.1:12345")
	diskFixtureAccount(t, dir, "api-ready", map[string]any{"domain": "copilot.tencent.com", "proxySlot": "slot-1"})
	diskFixtureAccount(t, dir, "api-pending", map[string]any{"domain": "copilot.tencent.com", "proxySlot": "slot-2"})
	diskFixtureAccount(t, dir, "direct-ok", map[string]any{"domain": "copilot.tencent.com"})

	settings := []byte(`{"proxy_slots":[` +
		`{"id":"slot-1","name":"91http-active","url":"http://u1:p1@1.2.3.4:8888","enabled":true,"api_url":"http://api.example.com/get-ip?secret=abc&num=1","api_ttl":300,"api_protocol":"http","api_refreshed_at":1700000000,"api_expires_at":1700000300,"api_error":""},` +
		`{"id":"slot-2","name":"91http-pending","url":"","enabled":true,"api_url":"http://api.example.com/get-ip?secret=xyz&num=1","api_ttl":300,"api_protocol":"","api_refreshed_at":0,"api_expires_at":0,"api_error":"timeout"}` +
		`]}`)
	p := &deepPolicy{Default: "cn"}
	if err := diskAccounts(dir, settings, p); err != nil {
		t.Fatalf("diskAccounts rejected API dynamic slot metadata: %v", err)
	}
	byUID := make(map[string]dispatch.Account, len(p.Accounts))
	for _, a := range p.Accounts {
		byUID[a.UID] = a
	}
	if _, ok := byUID["api-pending"]; ok {
		t.Fatal("account bound to unextracted API slot must not fall back to direct")
	}
	if got := byUID["api-ready"].Proxy; got != "http://u1:p1@1.2.3.4:8888" {
		t.Fatalf("expected api-ready proxy http://u1:p1@1.2.3.4:8888, got %q", got)
	}
	if _, ok := byUID["direct-ok"]; !ok {
		t.Fatal("direct account should remain admitted alongside pending API slot")
	}
}
