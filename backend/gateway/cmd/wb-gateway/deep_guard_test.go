package main

import (
	"strings"
	"testing"
)

func TestModelContextLimitExactID(t *testing.T) {
	if got := modelContextLimit(nil, "deepseek-v4.1-flash-1017"); got != 1_048_576 {
		t.Fatalf("exact id window = %d, want 1048576", got)
	}
}

func TestModelContextLimitBaseName(t *testing.T) {
	// "deepseek-v4.1-flash" has its own entry, distinct from the -1017 variant.
	if got := modelContextLimit(nil, "deepseek-v4.1-flash"); got != 1_000_000 {
		t.Fatalf("base window = %d, want 1000000", got)
	}
}

func TestModelContextLimitFromCatalogue(t *testing.T) {
	models := map[string][]int{"some-model": {200_000, 8_000}}
	if got := modelContextLimit(models, "some-model"); got != 200_000 {
		t.Fatalf("catalogue window = %d, want 200000", got)
	}
}

func TestModelContextLimitUnknownFallsBack(t *testing.T) {
	if got := modelContextLimit(nil, "totally-unknown-model"); got != defaultContextWindow {
		t.Fatalf("unknown window = %d, want %d", got, defaultContextWindow)
	}
}

func TestEstimatePromptTokensTextOnly(t *testing.T) {
	p := providerObject{
		"messages": []any{
			providerObject{"role": "user", "content": strings.Repeat("a", 3600)},
		},
	}
	got := estimatePromptTokens(p)
	// ~3600 bytes / 3.6 = 1000 tokens, plus JSON overhead; assert the order.
	if got < 900 || got > 1300 {
		t.Fatalf("text estimate = %d, want ~1000", got)
	}
}

func TestEstimatePromptTokensCountsImagesSeparately(t *testing.T) {
	// 900 KB of base64 must not be charged at the text rate: it should cost
	// one image allowance instead of ~250k tokens.
	huge := strings.Repeat("A", 900_000)
	p := providerObject{
		"messages": []any{
			providerObject{"role": "user", "content": []any{
				providerObject{"type": "image_url", "image_url": providerObject{"url": huge}},
			}},
		},
	}
	got := estimatePromptTokens(p)
	if got > 5000 {
		t.Fatalf("image estimate = %d, want ~1500 (not the base64 length)", got)
	}
	if got < 1000 {
		t.Fatalf("image estimate = %d, want >= 1500-ish", got)
	}
}

func TestFitContextWindowShrinksReserve(t *testing.T) {
	// Prompt ~1.02M tokens on a 1,048,576 window: available is ~28k, below the
	// 65,536 default reserve but above the 1,024 floor, so the reserve must be
	// shrunk rather than refused.
	body := strings.Repeat("a", int(1_020_000*promptBytesPerToken))
	p := providerObject{"messages": []any{providerObject{"role": "user", "content": body}}}
	msg := fitContextWindow(p, "deepseek-v4.1-flash-1017", nil)
	if msg != "" {
		t.Fatalf("should have shrunk, got error: %s", msg)
	}
	v, ok := p["max_tokens"].(float64)
	if !ok || v <= 0 {
		t.Fatalf("max_tokens not set to a positive number: %#v", p["max_tokens"])
	}
	if int(v) >= defaultOutputReserve {
		t.Fatalf("max_tokens not shrunk: %v", v)
	}
}

func TestFitContextWindowRefusesWhenImpossible(t *testing.T) {
	// ~1.1M tokens on a 1M window: even minOutputReserve does not fit.
	body := strings.Repeat("a", int(1_100_000*3.6))
	p := providerObject{"messages": []any{providerObject{"role": "user", "content": body}}}
	msg := fitContextWindow(p, "deepseek-v4.1-flash-1017", nil)
	if msg == "" {
		t.Fatalf("expected a refusal message")
	}
	if !strings.Contains(msg, "上下文") {
		t.Fatalf("message not user-facing: %q", msg)
	}
}

func TestFitContextWindowExplicitMaxHonouredAsUpperBound(t *testing.T) {
	// Client asked for 8k output; that already fits, so nothing should change.
	p := providerObject{
		"messages":   []any{providerObject{"role": "user", "content": "hi"}},
		"max_tokens": float64(8000),
	}
	msg := fitContextWindow(p, "deepseek-v4.1-flash-1017", nil)
	if msg != "" {
		t.Fatalf("unexpected error: %s", msg)
	}
	if v, _ := p["max_tokens"].(float64); v != 8000 {
		t.Fatalf("max_tokens changed: %v", p["max_tokens"])
	}
}

func TestStripTrailingDigits(t *testing.T) {
	cases := map[string]string{
		"deepseek-v4.1-flash-1017": "deepseek-v4.1-flash",
		"deepseek-v4.1-flash":      "deepseek-v4.1-flash",
		"-1017":                    "-1017",
		"glm-5.3":                  "glm-5.3",
	}
	for in, want := range cases {
		if got := stripTrailingDigits(in); got != want {
			t.Fatalf("stripTrailingDigits(%q) = %q, want %q", in, got, want)
		}
	}
}
