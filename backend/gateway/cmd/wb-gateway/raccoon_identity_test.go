package main

import (
	"encoding/json"
	"net/http"
	"strings"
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

func TestRaccoonThirdPartyHourlyLimitDefaultsAndOverride(t *testing.T) {
	cfg, err := diskThirdPartySettings("raccoon", diskFields{})
	if err != nil {
		t.Fatal(err)
	}
	if cfg.hourlyLimit != 40 || cfg.maxConcurrent != 2 {
		t.Fatalf("expected 40/h and maxConcurrent=2, got %+v", cfg)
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
