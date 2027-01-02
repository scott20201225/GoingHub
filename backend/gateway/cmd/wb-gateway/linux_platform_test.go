package main

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"io"
	"net/http"
	"regexp"
	"strings"
	"testing"
	"time"
)

var uuidV7Re = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$`)

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestLinuxClientPlatformCNDesktop(t *testing.T) {
	t.Setenv("WB_CN_CLIENT_PLATFORM", "")
	doc := diskCredential{UID: "u-cn-1", Realm: "cn", AccessToken: "at-cn"}
	opts := &diskAccountOptions{
		Upstream: diskUpstreamDeviceConfig{
			ClientPlatform: "linux",
			DeviceToken:    "v3:must-not-be-sent",
		},
	}

	realm, _, h, _, ok := diskIdentity(doc, diskAccountDetails{Product: "workbuddy"}, opts)
	if !ok || realm != "cn" {
		t.Fatalf("diskIdentity failed: ok=%v realm=%q", ok, realm)
	}
	checks := map[string]string{
		"X-Client-Platform":    "linux",
		"X-Client-Version":     "5.11.8",
		"X-Client-Product":     "WorkBuddy",
		"X-IDE-Version":        "5.11.8",
		"User-Agent":           "WorkBuddy/5.11.8 WorkBuddy/5.11.8 CLI/2.176.0",
		"X-Device-Token":       "",
		"X-Device-Token-Error": linuxDeviceTokenError,
		"X-Agent-Core":         "",
		"X-Feature-Module":     "",
		"X-Userinfo":           "",
		"X-Auth-Method":        "",
		"X-Requested-With":     "XMLHttpRequest",
		"X-CodeBuddy-Request":  "1",
	}
	for k, want := range checks {
		if got := h[k]; got != want {
			t.Errorf("%s=%q want %q", k, got, want)
		}
	}
	if len(linuxDeviceTokenError) != 64 {
		t.Errorf("linuxDeviceTokenError length=%d want 64", len(linuxDeviceTokenError))
	}
	if got := h["acp-connection-id"]; !uuidV7Re.MatchString(got) {
		t.Errorf("acp-connection-id=%q want UUIDv7", got)
	}
	if reqID, rootID := h["X-Conversation-Request-ID"], h["X-Root-Request-ID"]; reqID == "" || reqID != rootID {
		t.Errorf("X-Conversation-Request-ID=%q X-Root-Request-ID=%q want equal non-empty", reqID, rootID)
	}
	wantBag := "buddyId=,buddyName=,codebuddy.session_id=" + h["X-Conversation-ID"] + ",codebuddy.conversation_request_id=" + h["X-Conversation-Request-ID"]
	if got := h["baggage"]; got != wantBag {
		t.Errorf("baggage=%q want %q", got, wantBag)
	}
}

func TestLinuxClientPlatformCNDesktopCompat(t *testing.T) {
	t.Setenv("WB_CN_CLIENT_PLATFORM", "")
	doc := diskCredential{UID: "u-cn-2", Realm: "cn", AccessToken: "at-cn"}
	opts := &diskAccountOptions{
		Compat: true,
		Upstream: diskUpstreamDeviceConfig{
			ClientPlatform: "linux",
			DeviceToken:    "v3:must-not-be-sent",
		},
	}

	_, _, h, profile, ok := diskIdentity(doc, diskAccountDetails{Product: "workbuddy"}, opts)
	if !ok || profile != "desktop_compat" {
		t.Fatalf("diskIdentity failed: ok=%v profile=%q", ok, profile)
	}
	if h["x-stainless-os"] != "Linux" || h["x-stainless-package-version"] != "6.25.0" {
		t.Fatalf("unexpected linux stainless headers: os=%q pkg=%q", h["x-stainless-os"], h["x-stainless-package-version"])
	}
	for _, absent := range []string{"X-Device-Token", "X-Agent-Core", "X-Feature-Module", "X-Userinfo", "X-Auth-Method"} {
		if h[absent] != "" {
			t.Errorf("%s should be absent in Linux 5.11.8 mode, got %q", absent, h[absent])
		}
	}
	if h["X-Device-Token-Error"] != linuxDeviceTokenError {
		t.Errorf("X-Device-Token-Error=%q want %q", h["X-Device-Token-Error"], linuxDeviceTokenError)
	}
}

func TestLinuxClientPlatformScopeIsolation(t *testing.T) {
	t.Setenv("WB_CN_CLIENT_PLATFORM", "")
	opts := &diskAccountOptions{
		Upstream: diskUpstreamDeviceConfig{
			ClientPlatform: "linux",
			DeviceToken:    "v3:cn-win-token",
		},
	}

	// International desktop stays unaffected.
	_, _, intlH, _, ok := diskIdentity(diskCredential{UID: "u-intl", Realm: "intl", AccessToken: "at-intl"}, diskAccountDetails{Product: "workbuddy"}, opts)
	if !ok {
		t.Fatal("intl diskIdentity failed")
	}
	if intlH["X-Client-Version"] != "5.13.4" || intlH["X-Device-Token-Error"] != "" || intlH["acp-connection-id"] != "" {
		t.Fatalf("intl desktop polluted by CN linux flag: ver=%q err=%q acp=%q", intlH["X-Client-Version"], intlH["X-Device-Token-Error"], intlH["acp-connection-id"])
	}

	// CN CLI stays unaffected.
	_, _, cliH, cliProf, ok := diskIdentity(diskCredential{UID: "u-cli", Realm: "cn", AccessToken: "at-cli"}, diskAccountDetails{Product: "cli"}, opts)
	if !ok || cliProf != "cli" {
		t.Fatalf("cn cli diskIdentity failed: ok=%v profile=%q", ok, cliProf)
	}
	if cliH["X-IDE-Version"] != "2.192.0" || cliH["X-Device-Token"] != "v3:cn-win-token" || cliH["X-Device-Token-Error"] != "" {
		t.Fatalf("cn cli polluted by linux flag: ver=%q tok=%q err=%q", cliH["X-IDE-Version"], cliH["X-Device-Token"], cliH["X-Device-Token-Error"])
	}

	// Default (empty client_platform) stays Windows/host 5.13.2 with device token.
	defOpts := &diskAccountOptions{Upstream: diskUpstreamDeviceConfig{DeviceToken: "v3:cn-win-token"}}
	// CN desktop X-Domain aligns to www.workbuddy.cn while base stays copilot.tencent.com;
	// CN CLI X-Domain aligns to www.codebuddy.cn.
	_, baseCN, winH, _, ok := diskIdentity(diskCredential{UID: "u-win", Realm: "cn", AccessToken: "at-win"}, diskAccountDetails{Product: "workbuddy"}, defOpts)
	if !ok {
		t.Fatal("default cn diskIdentity failed")
	}
	if baseCN != "https://copilot.tencent.com" || winH["X-Domain"] != "www.workbuddy.cn" {
		t.Fatalf("unexpected CN desktop base/X-Domain: base=%q domain=%q", baseCN, winH["X-Domain"])
	}
	if winH["X-Client-Version"] != "5.13.2" || winH["X-Device-Token"] != "v3:cn-win-token" || winH["X-Device-Token-Error"] != "" {
		t.Fatalf("default cn changed unexpectedly: ver=%q tok=%q err=%q", winH["X-Client-Version"], winH["X-Device-Token"], winH["X-Device-Token-Error"])
	}
	_, baseCLI, cliDomH, _, ok := diskIdentity(diskCredential{UID: "u-cli2", Realm: "cn", AccessToken: "at-cli2"}, diskAccountDetails{Product: "cli"}, defOpts)
	if !ok || baseCLI != "https://copilot.tencent.com" || cliDomH["X-Domain"] != "www.codebuddy.cn" {
		t.Fatalf("unexpected CN CLI base/X-Domain: base=%q domain=%q", baseCLI, cliDomH["X-Domain"])
	}
}

func TestLinuxClientPlatformRefreshHeaders(t *testing.T) {
	t.Setenv("WB_CN_CHAT_UPSTREAM", "")
	t.Setenv("WB_TLS_FINGERPRINT", "")
	claimsRaw, _ := json.Marshal(map[string]any{
		"sub": "u-cn-1",
		"iss": "https://www.workbuddy.cn/auth/realms/copilot",
		"exp": time.Now().Add(time.Hour).Unix(),
	})
	mockJWT := base64.RawURLEncoding.EncodeToString([]byte(`{"alg":"none"}`)) + "." +
		base64.RawURLEncoding.EncodeToString(claimsRaw) + ".sig"
	var captured *http.Request
	tr := roundTripFunc(func(r *http.Request) (*http.Response, error) {
		captured = r.Clone(r.Context())
		body := `{"code":0,"data":{"accessToken":"` + mockJWT + `","refreshToken":"new-rt"}}`
		return &http.Response{
			StatusCode: http.StatusOK,
			Header:     http.Header{"Content-Type": []string{"application/json"}},
			Body:       io.NopCloser(strings.NewReader(body)),
		}, nil
	})
	a := refreshAccount{
		UID:            "u-cn-1",
		Realm:          "cn",
		Product:        "workbuddy",
		AccessToken:    "old-at",
		RefreshToken:   "old-rt",
		DeviceToken:    "v3:must-not-be-sent",
		ClientPlatform: "linux",
	}
	if _, _, _, err := exchangeRefresh(context.Background(), a, "", tr); err != nil {
		t.Fatalf("exchangeRefresh failed: %v", err)
	}
	if captured == nil {
		t.Fatal("no request captured")
	}
	if got := captured.Header.Get("X-Client-Platform"); got != "linux" {
		t.Errorf("X-Client-Platform=%q want linux", got)
	}
	if got := captured.Header.Get("X-Client-Version"); got != "5.11.8" {
		t.Errorf("X-Client-Version=%q want 5.11.8", got)
	}
	if got := captured.Header.Get("User-Agent"); got != "WorkBuddy/5.11.8 WorkBuddy/5.11.8 CLI/2.176.0" {
		t.Errorf("User-Agent=%q want Linux 5.11.8 UA", got)
	}
	if got := captured.Header.Get("X-Device-Token"); got != "" {
		t.Errorf("X-Device-Token should be omitted on Linux refresh, got %q", got)
	}
	if got := captured.Header.Get("X-Device-Token-Error"); got != "" {
		t.Errorf("X-Device-Token-Error should be omitted on Linux refresh, got %q", got)
	}
	if got := captured.Header.Get("X-Requested-With"); got != "XMLHttpRequest" {
		t.Errorf("X-Requested-With=%q want XMLHttpRequest", got)
	}
}

func TestLegacy279ClientPlatformCNDesktop(t *testing.T) {
	t.Setenv("WB_CN_CLIENT_PLATFORM", "")
	doc := diskCredential{UID: "u-cn-legacy", Realm: "cn", AccessToken: "tok-cn"}
	opts := &diskAccountOptions{
		Compat: true,
		Upstream: diskUpstreamDeviceConfig{
			ClientPlatform: "legacy_279",
			DeviceToken:    "v3:must-not-be-sent",
		},
	}
	realm, base, h, profile, ok := diskIdentity(doc, diskAccountDetails{Product: "workbuddy"}, opts)
	if !ok || realm != "cn" {
		t.Fatalf("diskIdentity failed for CN legacy_279 desktop: ok=%v realm=%q", ok, realm)
	}
	if profile != "legacy_279" {
		t.Fatalf("profile=%q want legacy_279", profile)
	}
	if !strings.HasPrefix(base, "https://copilot.tencent.com") {
		t.Fatalf("unexpected base=%q", base)
	}
	want := map[string]string{
		"X-Client-Version": "5.11.3",
		"X-IDE-Version":    "5.11.3",
		"X-Domain":         "copilot.tencent.com",
		"User-Agent":       "WorkBuddy/5.11.3 WorkBuddy/5.11.3 CLI/2.176.0",
	}
	for k, v := range want {
		if h[k] != v {
			t.Errorf("%s=%q want %q", k, h[k], v)
		}
	}
	for _, absent := range []string{"X-Device-Token", "X-Device-Token-Error", "X-Auth-Method", "X-Userinfo", "X-Feature-Module", "baggage", "x-stainless-lang"} {
		if h[absent] != "" {
			t.Errorf("%s should be absent in legacy_279 mode, got %q", absent, h[absent])
		}
	}
	// Wire check: no extra_vars, no cache_retention, no gzip even if X-Client-Platform is linux.
	h["X-Client-Platform"] = "linux"
	plan, err := deepProtocol("chat", map[string]any{"messages": []any{map[string]any{"role": "user", "content": "hi"}}}, "deepseek-v4.1-flash", "")
	if err != nil {
		t.Fatalf("deepProtocol failed: %v", err)
	}
	if err := prepareDeepWire(&plan, h, profile, "deepseek-v4.1-flash"); err != nil {
		t.Fatalf("prepareDeepWire failed: %v", err)
	}
	if plan.Upstream.Encoding == "gzip" {
		t.Fatalf("legacy_279 must not gzip outbound body")
	}
	if strings.Contains(string(plan.Upstream.Body), "extra_vars") || strings.Contains(string(plan.Upstream.Body), "cache_retention") {
		t.Fatalf("legacy_279 must not inject extra_vars/cache_retention: %s", string(plan.Upstream.Body))
	}
	if plan.Upstream.Headers["X-B3-ParentSpanId"] != "" {
		t.Fatalf("legacy_279 must not emit X-B3-ParentSpanId: %q", plan.Upstream.Headers["X-B3-ParentSpanId"])
	}
}

func TestLegacy279ClientPlatformRefreshHeaders(t *testing.T) {
	claimsRaw, _ := json.Marshal(map[string]any{
		"sub": "u-cn-legacy",
		"iss": "https://copilot.tencent.com/auth/realms/copilot",
		"exp": time.Now().Add(time.Hour).Unix(),
	})
	mockJWT := base64.RawURLEncoding.EncodeToString([]byte(`{"alg":"none"}`)) + "." +
		base64.RawURLEncoding.EncodeToString(claimsRaw) + ".sig"
	var captured *http.Request
	tr := roundTripFunc(func(r *http.Request) (*http.Response, error) {
		captured = r.Clone(r.Context())
		body := `{"code":0,"data":{"accessToken":"` + mockJWT + `","refreshToken":"new-rt"}}`
		return &http.Response{
			StatusCode: http.StatusOK,
			Header:     http.Header{"Content-Type": []string{"application/json"}},
			Body:       io.NopCloser(strings.NewReader(body)),
		}, nil
	})
	a := refreshAccount{
		UID:            "u-cn-legacy",
		Realm:          "cn",
		Product:        "workbuddy",
		AccessToken:    "old-at",
		RefreshToken:   "old-rt",
		DeviceToken:    "v3:must-not-be-sent",
		ClientPlatform: "legacy_279",
	}
	if _, _, _, err := exchangeRefresh(context.Background(), a, "", tr); err != nil {
		t.Fatalf("exchangeRefresh failed: %v", err)
	}
	if captured.URL.Host != "copilot.tencent.com" {
		t.Errorf("host=%q want copilot.tencent.com", captured.URL.Host)
	}
	if got := captured.Header.Get("X-Domain"); got != "copilot.tencent.com" {
		t.Errorf("X-Domain=%q want copilot.tencent.com", got)
	}
	if got := captured.Header.Get("User-Agent"); got != "WorkBuddy/5.11.3" {
		t.Errorf("User-Agent=%q want WorkBuddy/5.11.3", got)
	}
	if got := captured.Header.Get("X-Client-Version"); got != "5.11.3" {
		t.Errorf("X-Client-Version=%q want 5.11.3", got)
	}
	if got := captured.Header.Get("X-Device-Token"); got != "" {
		t.Errorf("X-Device-Token should be omitted on legacy_279 refresh, got %q", got)
	}
	if got := captured.Header.Get("X-B3-ParentSpanId"); got != "" {
		t.Errorf("X-B3-ParentSpanId should be omitted on legacy_279 refresh, got %q", got)
	}
}

func TestLinuxClientPlatformHarnessVersion2176(t *testing.T) {
	plan, err := deepProtocol("chat", map[string]any{"messages": []any{map[string]any{"role": "user", "content": "hi"}}}, "deepseek-v4.1-flash", "")
	if err != nil {
		t.Fatalf("deepProtocol failed: %v", err)
	}
	base := map[string]string{
		"X-Client-Platform": "linux",
		"X-Client-Version":  "5.11.8",
		"User-Agent":        "WorkBuddy/5.11.8 WorkBuddy/5.11.8 CLI/2.176.0",
	}
	if err := prepareDeepWire(&plan, base, "", "deepseek-v4.1-flash"); err != nil {
		t.Fatalf("prepareDeepWire failed: %v", err)
	}
	var payload map[string]any
	if err := json.Unmarshal(plan.Upstream.RawBody, &payload); err != nil {
		t.Fatalf("unmarshal RawBody failed: %v", err)
	}
	ev, _ := payload["extra_vars"].(map[string]any)
	hmRaw, _ := ev["harnessMetadata"].(string)
	if !strings.Contains(hmRaw, `"harnessVersion":"2.176.0"`) {
		t.Fatalf("expected harnessVersion 2.176.0 in Linux 5.11.8 body, got %s", hmRaw)
	}
}

func TestDeviceTokenStrictGate(t *testing.T) {
	t.Setenv("WB_CN_CLIENT_PLATFORM", "")
	dir := t.TempDir()
	cfg := diskUpstreamDeviceConfig{DeviceTokenStrict: true}

	// Missing token blocks CN desktop.
	if reason := diskDeviceTokenGateBlock(dir, cfg, "cn", "", "u-strict", "", "", "Bearer tok"); reason == "" {
		t.Fatal("expected block for missing X-Device-Token")
	}
	// Exemptions: linux, legacy_279, intl, enterprise, static key, disabled flag.
	if reason := diskDeviceTokenGateBlock(dir, diskUpstreamDeviceConfig{DeviceTokenStrict: false}, "cn", "", "u-strict", "", "", "Bearer tok"); reason != "" {
		t.Fatalf("disabled gate must not block, got %q", reason)
	}
	if reason := diskDeviceTokenGateBlock(dir, diskUpstreamDeviceConfig{DeviceTokenStrict: true, ClientPlatform: "linux"}, "cn", "", "u-strict", "", "", "Bearer tok"); reason != "" {
		t.Fatalf("linux must be exempt, got %q", reason)
	}
	if reason := diskDeviceTokenGateBlock(dir, diskUpstreamDeviceConfig{DeviceTokenStrict: true, ClientPlatform: "legacy_279"}, "cn", "", "u-strict", "", "", "Bearer tok"); reason != "" {
		t.Fatalf("legacy_279 must be exempt, got %q", reason)
	}
	if reason := diskDeviceTokenGateBlock(dir, cfg, "intl", "", "u-strict", "", "", "Bearer tok"); reason != "" {
		t.Fatalf("intl must be exempt, got %q", reason)
	}
	if reason := diskDeviceTokenGateBlock(dir, cfg, "cn", "", "u-strict", "", "ent-1", "Bearer tok"); reason != "" {
		t.Fatalf("enterprise must be exempt, got %q", reason)
	}
	if reason := diskDeviceTokenGateBlock(dir, cfg, "cn", "", "u-strict", "", "", "Bearer ck_static"); reason != "" {
		t.Fatalf("static key must be exempt, got %q", reason)
	}
}

func TestLegacy279ClientPlatformCoversCNCLI(t *testing.T) {
	t.Setenv("WB_CN_CLIENT_PLATFORM", "")
	t.Setenv("WB_CN_CHAT_UPSTREAM", "")
	dir := t.TempDir()
	doc := diskCredential{UID: "u-cli-leg", Realm: "cn", AccessToken: "cn-cli-tok"}
	info := diskAccountDetails{
		Product:     "cli",
		DeviceToken: "v3:should-be-omitted-cli-legacy",
	}
	opts := &diskAccountOptions{
		AccountsDir: dir,
		Upstream: diskUpstreamDeviceConfig{
			ClientPlatform:    "legacy_279",
			DeviceToken:       "v3:should-be-omitted-global",
			DeviceTokenStrict: true,
		},
	}
	realm, _, h, profile, ok := diskIdentity(doc, info, opts)
	if !ok || realm != "cn" {
		t.Fatalf("diskIdentity failed for CN legacy_279 cli: ok=%v realm=%q", ok, realm)
	}
	if profile != "cli_legacy_279" {
		t.Fatalf("profile=%q want cli_legacy_279", profile)
	}
	if h["X-IDE-Version"] != "2.168.2" {
		t.Errorf("X-IDE-Version=%q want 2.168.2", h["X-IDE-Version"])
	}
	if h["User-Agent"] != "CLI/2.168.2 CodeBuddy/2.168.2" {
		t.Errorf("User-Agent=%q", h["User-Agent"])
	}
	if h["x-stainless-package-version"] != "6.25.0" {
		t.Errorf("x-stainless-package-version=%q want 6.25.0", h["x-stainless-package-version"])
	}
	if h["X-Domain"] != "copilot.tencent.com" {
		t.Errorf("X-Domain=%q want copilot.tencent.com", h["X-Domain"])
	}
	for _, absent := range []string{"X-Agent-Core", "X-Device-Token", "X-Device-Token-Error"} {
		if _, exists := h[absent]; exists {
			t.Errorf("%s should be absent in CLI legacy_279 mode, got %q", absent, h[absent])
		}
	}
	if reason := diskDeviceTokenGateBlock(dir, opts.Upstream, "cn", "cli", "u-cli-leg", "", "", "Bearer tok"); reason != "" {
		t.Fatalf("CLI legacy_279 must be exempt from strict gate, got %q", reason)
	}
	plan, err := deepProtocol("chat", map[string]any{"messages": []any{map[string]any{"role": "user", "content": "hi"}}}, "deepseek-v4.1-flash", "")
	if err != nil {
		t.Fatalf("deepProtocol failed: %v", err)
	}
	if err := prepareDeepWire(&plan, h, profile, "deepseek-v4.1-flash"); err != nil {
		t.Fatalf("prepareDeepWire failed: %v", err)
	}
	if plan.Upstream.Encoding != "gzip" {
		t.Fatalf("CLI legacy_279 should keep gzip encoding, got %q", plan.Upstream.Encoding)
	}
	raw := string(plan.Upstream.RawBody)
	if !strings.Contains(raw, `"cache_retention":"long"`) || strings.Contains(raw, "extra_vars") {
		t.Fatalf("unexpected CLI legacy_279 body: %s", raw)
	}
	if plan.Upstream.Headers["X-B3-ParentSpanId"] == "" {
		t.Fatalf("CLI legacy_279 should keep X-B3-ParentSpanId")
	}

	claimsRaw, _ := json.Marshal(map[string]any{
		"sub": "u-cli-leg",
		"iss": "https://copilot.tencent.com/auth/realms/copilot",
		"exp": time.Now().Add(time.Hour).Unix(),
	})
	mockJWT := base64.RawURLEncoding.EncodeToString([]byte(`{"alg":"none"}`)) + "." +
		base64.RawURLEncoding.EncodeToString(claimsRaw) + ".sig"
	var captured *http.Request
	tr := roundTripFunc(func(req *http.Request) (*http.Response, error) {
		captured = req.Clone(req.Context())
		return &http.Response{
			StatusCode: http.StatusOK,
			Header:     http.Header{"Content-Type": []string{"application/json"}},
			Body:       io.NopCloser(strings.NewReader(`{"code":0,"data":{"accessToken":"` + mockJWT + `","refreshToken":"new-rt"}}`)),
		}, nil
	})
	if _, _, _, err := exchangeRefresh(context.Background(), refreshAccount{
		UID:            "u-cli-leg",
		Realm:          "cn",
		Product:        "cli",
		ClientPlatform: "legacy_279",
		AccessToken:    "old-at",
		RefreshToken:   "rt-1",
		DeviceToken:    "v3:must-not-send",
	}, "", tr); err != nil {
		t.Fatalf("exchangeRefresh failed: %v", err)
	}
	if captured.Header.Get("User-Agent") != "WorkBuddy/5.11.3" || captured.Header.Get("X-Domain") != "copilot.tencent.com" || captured.Header.Get("X-Device-Token") != "" {
		t.Fatalf("unexpected CLI legacy_279 refresh headers: ua=%q domain=%q dt=%q",
			captured.Header.Get("User-Agent"), captured.Header.Get("X-Domain"), captured.Header.Get("X-Device-Token"))
	}
}
