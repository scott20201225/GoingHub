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
