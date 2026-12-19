package main

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
)

func TestRaccoonConversationIdentityStableAndFresh(t *testing.T) {
	raccoonSessions.entries = map[string]raccoonSessionEntry{}
	payload := providerObject{"messages": []any{
		providerObject{"role": "user", "content": "hello"},
	}}
	s1 := raccoonConversationID("u1", payload, providerObject{})
	s2 := raccoonConversationID("u1", payload, providerObject{})
	if s1 != s2 || !strings.HasPrefix(s1, "sess-0-") || len(s1) != len("sess-0-")+8 {
		t.Fatalf("session id should be stable, got %q then %q", s1, s2)
	}
	if t1, t2 := raccoonTurnID(), raccoonTurnID(); t1 == t2 {
		t.Fatal("turn ids must be fresh per request")
	}
	other := providerObject{"messages": []any{providerObject{"role": "user", "content": "another conversation"}}}
	if s3 := raccoonConversationID("u1", other, providerObject{}); s3 == s1 {
		t.Fatal("a different conversation must not reuse the session id")
	}
	if s4 := raccoonConversationID("u2", payload, providerObject{}); s4 == s1 {
		t.Fatal("different accounts must not share a conversation id")
	}
	if got := raccoonConversationID("u1", payload, providerObject{"conversation_id": "explicit"}); got == s1 {
		t.Fatal("an explicit conversation id should key its own session")
	}
}

func TestRaccoonRequestHeadersCompleteFingerprint(t *testing.T) {
	h := http.Header{}
	h.Set("Authorization", "Bearer tok")
	h.Set("x-client-name", "@raccoon/office-desktop")
	h.Set("x-client-platform", "desktop-windows-x64")
	h.Set("x-client-version", "v1.3.2")
	h.Set("x-client-channel", "official")
	h.Set("X-Client-Device-ID", "should-be-dropped")
	payload := providerObject{"messages": []any{providerObject{"role": "user", "content": "hi"}}}
	raccoonRequestHeaders(h, "uid1", payload, providerObject{})

	if got := h.Get("User-Agent"); got != "AsyncOpenAI/Python 2.8.0" {
		t.Fatalf("unexpected UA: %q", got)
	}
	required := map[string]string{
		"X-Stainless-Lang":            "python",
		"X-Stainless-Package-Version": "2.8.0",
		"X-Stainless-Runtime":         "CPython",
		"X-Stainless-Async":           "async:asyncio",
		"X-Stainless-Retry-Count":     "0",
		"X-RACCOON-Call-Kind":         "main",
	}
	for k, want := range required {
		if h.Get(k) != want {
			t.Errorf("%s = %q, want %q", k, h.Get(k), want)
		}
	}
	if h.Get("X-RACCOON-Session-ID") == "" || h.Get("X-RACCOON-Turn-ID") == "" {
		t.Fatal("conversation ids must be present on every completion")
	}
	if _, ok := h[http.CanonicalHeaderKey("X-Client-Device-ID")]; ok {
		t.Fatal("chat path must not carry the control-plane device id")
	}
	// Second call: same session, new turn.
	sess, turn := h.Get("X-RACCOON-Session-ID"), h.Get("X-RACCOON-Turn-ID")
	h2 := http.Header{}
	raccoonRequestHeaders(h2, "uid1", payload, providerObject{})
	if h2.Get("X-RACCOON-Session-ID") != sess || h2.Get("X-RACCOON-Turn-ID") == turn {
		t.Fatal("session must persist across turns while the turn id rotates")
	}
}

func TestCodeArtsParityHelpers(t *testing.T) {
	if !isCloudWAFMessage(`{"error_code":"InferHub.MaaS.003002002.502","error_msg":"请求被 CloudWAF 访问被拦截"}`) {
		t.Fatal("expected CloudWAF message detected")
	}
	if isCloudWAFMessage(`{"error_code":"InferHub.MaaS.003002002.502","error_msg":"upstream unavailable"}`) {
		t.Fatal("non-WAF 502 must not match")
	}
	for _, msg := range []string{
		"InferHub.001001014 invalid",
		"InferHub.001001017 length over limit",
		"InferHub.001001028 top_p cannot be zero",
		"tool type is invalid",
	} {
		if !isCodeArtsParamErrorMessage(msg) {
			t.Fatalf("expected param error for %q", msg)
		}
	}
	if isCodeArtsParamErrorMessage("InferHub.MaaS.003002002.502 cloudwaf") {
		t.Fatal("WAF block must not be classified as param error")
	}
	if got := canonicalCodeArtsModel("glm-5.2", nil); got != "GLM-5.2" {
		t.Fatalf("canonical model = %q", got)
	}
	if got := canonicalCodeArtsModel("custom-id", []string{"Custom-ID"}); got != "Custom-ID" {
		t.Fatalf("account model canonical = %q", got)
	}
	payload := providerObject{"max_tokens": float64(99999)}
	clampCodeArtsMaxTokens(payload, map[string]any{"maxOutputTokens": float64(8192)})
	if payload["max_tokens"] != float64(8192) {
		t.Fatalf("clamped max_tokens = %v", payload["max_tokens"])
	}
}

func TestProviderFailureWAFAndParamStatus(t *testing.T) {
	if st := providerFailure(providerObject{"error_code": "InferHub.MaaS.003002002.502", "error_msg": "CloudWAF 访问被拦截"}); st != 400 {
		t.Fatalf("WAF stream failure status=%d want 400", st)
	}
	if st := providerFailure(providerObject{"error_code": "InferHub.001001028", "error_msg": "top_p cannot be zero"}); st != 400 {
		t.Fatalf("param stream failure status=%d want 400", st)
	}
}

func TestCodeArtsProviderWAFAndImagePrecheck(t *testing.T) {
	// WAF error returns 400 with waf flag so engine releases account neutrally.
	g, a := providerFixture(t, "codearts", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusForbidden)
		io.WriteString(w, `{"error_code":"InferHub.MaaS.003002002.502","error_msg":"CloudWAF 访问被拦截"}`)
	})
	w := httptest.NewRecorder()
	_, status, err := g.deepProvider(w, httptest.NewRequest("POST", "/", nil), a, "chat", providerInput(t, providerChatFixture), "GLM-5.2")
	var httpErr *providerHTTPError
	if status != 400 || !errors.As(err, &httpErr) || !httpErr.waf {
		t.Fatalf("expected 400 waf providerHTTPError, got status=%d err=%#v", status, err)
	}

	// Oversized encoded image payload is rejected before hitting upstream.
	var called atomic.Int32
	g2, a2 := providerFixture(t, "codearts", func(w http.ResponseWriter, r *http.Request) {
		called.Add(1)
		w.WriteHeader(http.StatusOK)
	})
	big := strings.Repeat("A", maxCodeArtsImageBytes+16)
	imgBody := providerObject{"messages": []any{providerObject{"role": "user", "content": []any{
		providerObject{"type": "image_url", "image_url": providerObject{"url": "data:image/png;base64," + big}},
	}}}}
	_, status2, err2 := g2.deepProvider(httptest.NewRecorder(), httptest.NewRequest("POST", "/", nil), a2, "chat", imgBody, "GLM-5.2")
	if status2 != 400 || err2 == nil || !strings.Contains(err2.Error(), "image_payload_too_large") || called.Load() != 0 {
		t.Fatalf("expected local image_payload_too_large rejection, got status=%d err=%v calls=%d", status2, err2, called.Load())
	}
}

func TestRaccoonThirdPartyHourlyLimitDefaultsAndOverride(t *testing.T) {
	cfg, err := diskThirdPartySettings("raccoon", diskFields{})
	if err != nil {
		t.Fatal(err)
	}
	if cfg.hourlyLimit != 0 || cfg.maxConcurrent != 2 {
		t.Fatalf("expected 0/h default and maxConcurrent=2, got %+v", cfg)
	}
	t.Setenv("WB_RACCOON_HOURLY_LIMIT", "25")
	cfg, err = diskThirdPartySettings("raccoon", diskFields{})
	if err != nil {
		t.Fatal(err)
	}
	if cfg.hourlyLimit != 25 {
		t.Fatalf("env override not applied: %d", cfg.hourlyLimit)
	}
	t.Setenv("WB_RACCOON_HOURLY_LIMIT", "0")
	cfg, err = diskThirdPartySettings("raccoon", diskFields{})
	if err != nil || cfg.hourlyLimit != 0 {
		t.Fatalf("0 must disable the budget: %v %+v", err, cfg)
	}
	// Settings-file value wins when no env override.
	t.Setenv("WB_RACCOON_HOURLY_LIMIT", "")
	raw := diskFields{"hourly_limit": json.RawMessage("45")}
	cfg, err = diskThirdPartySettings("raccoon", raw)
	if err != nil {
		t.Fatal(err)
	}
	if cfg.hourlyLimit != 45 {
		t.Fatalf("settings hourly_limit not honored: %d", cfg.hourlyLimit)
	}
}
