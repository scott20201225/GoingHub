package main

import (
	"bytes"
	"compress/gzip"
	"encoding/json"
	"strings"
	"testing"
)

func TestDeepWire(t *testing.T) {
	base := map[string]string{"X-Conversation-Message-ID": "msg", "X-Request-ID": "msg", "X-Root-Request-ID": "turn", "X-Conversation-Request-ID": "turn", "X-Model-ID": "snapshot", "baggage": "request=turn"}
	last := ""
	lastTrace := ""
	for _, profile := range []string{"", "cli", "vscode", "desktop_compat"} {
		bodyMap := map[string]any{"messages": []any{map[string]any{"role": "user", "content": "hello"}}}
		if profile == "cli" {
			bodyMap["store"] = false
			bodyMap["prompt_cache_retention"] = "24h"
		}
		p, err := deepProtocol("chat", bodyMap, "deepseek-v4.1-flash-sg", "You are a helpful assistant.")
		if err != nil {
			t.Fatal(err)
		}
		if err = prepareDeepWire(&p, base, profile, p.Model); err != nil {
			t.Fatal(err)
		}
		h := p.Upstream.Headers
		id := h["X-Request-ID"]
		turn := h["X-Conversation-Request-ID"]
		if id == last || len(id) != 32 || len(turn) != 32 || h["X-Conversation-Message-ID"] != id || h["X-Root-Request-ID"] != turn || h["baggage"] != "request="+turn || h["X-Model-ID"] != p.Model || base["X-Request-ID"] != "msg" {
			t.Fatal(profile)
		}
		last = id
		trace := h["X-Trace-ID"]
		span := h["X-B3-SpanId"]
		if trace == "" || trace == lastTrace || len(trace) != 32 || len(span) != 16 || h["X-B3-TraceId"] != trace || h["X-B3-Sampled"] != "1" {
			t.Fatalf("%s: bad trace headers: %v", profile, h)
		}
		if _, leaked := base["X-Trace-ID"]; leaked {
			t.Fatalf("base map mutated: %v", base)
		}
		lastTrace = trace
		switch profile {
		case "vscode":
			parent := h["X-B3-ParentSpanId"]
			if _, hasTP := h["traceparent"]; hasTP {
				t.Fatalf("vscode must not send traceparent: %v", h)
			}
			if len(parent) != 16 || h["b3"] != trace+"-"+span+"-1-"+parent {
				t.Fatalf("vscode bad b3: %v", h)
			}
		case "cli", "desktop_compat":
			parent := h["X-B3-ParentSpanId"]
			if h["traceparent"] != "00-"+trace+"-"+span+"-01" {
				t.Fatalf("%s bad traceparent: %v", profile, h)
			}
			if len(parent) != 16 || h["b3"] != trace+"-"+span+"-1-"+parent {
				t.Fatalf("%s bad b3: %v", profile, h)
			}
		default:
			if _, hasParent := h["X-B3-ParentSpanId"]; hasParent {
				t.Fatalf("desktop must not send X-B3-ParentSpanId: %v", h)
			}
			if h["traceparent"] != "00-"+trace+"-"+span+"-01" || h["b3"] != trace+"-"+span+"-1" || len(strings.Split(h["b3"], "-")) != 3 {
				t.Fatalf("desktop bad traceparent/b3: %v", h)
			}
		}
		d := json.NewDecoder(bytes.NewReader(p.Upstream.Body))
		if profile == "cli" || profile == "vscode" || profile == "desktop_compat" {
			if p.Upstream.Encoding != "gzip" {
				t.Fatalf("%s expected gzip encoding, got %q", profile, p.Upstream.Encoding)
			}
			z, e := gzip.NewReader(bytes.NewReader(p.Upstream.Body))
			if e != nil {
				t.Fatal(e)
			}
			defer z.Close()
			d = json.NewDecoder(z)
		}
		var obj map[string]any
		if err = d.Decode(&obj); err != nil {
			t.Fatal(err)
		}
		msgs := chatList(obj["messages"])
		if len(msgs) != 2 || chatMap(msgs[0])["role"] != "system" || obj["model"] != p.Model {
			t.Fatal("body")
		}
		if profile == "cli" {
			if obj["cache_retention"] != "long" {
				t.Fatal("cli cache_retention")
			}
			if _, has := obj["store"]; has {
				t.Fatal("cli must strip store")
			}
			if _, has := obj["prompt_cache_retention"]; has {
				t.Fatal("cli must strip prompt_cache_retention")
			}
		}
		if profile == "desktop_compat" {
			if chatMap(msgs[1])["conversationRequestId"] != turn {
				t.Fatal("turn")
			}
			if obj["cache_retention"] != "long" {
				t.Fatalf("desktop_compat expected cache_retention=long, got %v", obj["cache_retention"])
			}
		}
		if profile == "" || profile == "cli" || profile == "desktop_compat" {
			if obj["cache_retention"] != "long" {
				t.Fatalf("%s expected cache_retention=long, got %v", profile, obj["cache_retention"])
			}
			ev := chatMap(obj["extra_vars"])
			if ev == nil || ev["initiator"] != "user" || ev["interactionType"] != "chat" {
				t.Fatalf("%s missing extra_vars: %v", profile, obj["extra_vars"])
			}
			var hm map[string]any
			if err := json.Unmarshal([]byte(chatString(ev["harnessMetadata"])), &hm); err != nil {
				t.Fatalf("%s bad harnessMetadata JSON: %v", profile, err)
			}
			if hm["schemaVersion"] != float64(1) || hm["contextWindowId"] == "" {
				t.Fatalf("%s bad harnessMetadata fields: %v", profile, hm)
			}
		}
	}
}

func TestDiskIdentityCLIAndStainlessHeaders(t *testing.T) {
	t.Setenv("WB_IDENTITY_OS", "Linux")
	t.Setenv("WB_IDENTITY_ARCH", "arm64")
	t.Setenv("WB_IDENTITY_NODE_VERSION", "v20.11.0")
	doc := diskCredential{UID: "u1", AccessToken: "sk-test-token", Realm: "cn"}
	opts := &diskAccountOptions{}
	_, _, h, profile, ok := diskIdentity(doc, diskAccountDetails{Product: "cli"}, opts)
	if !ok || profile != "cli" {
		t.Fatalf("diskIdentity cli failed: ok=%v profile=%s", ok, profile)
	}
	if h["X-IDE-Version"] != "2.191.9" || h["User-Agent"] != "CLI/2.191.9 CodeBuddy/2.191.9" {
		t.Fatalf("unexpected CLI version headers: %v", h)
	}
	want := map[string]string{
		"x-stainless-lang":            "js",
		"x-stainless-package-version": "7.39.0",
		"x-stainless-os":              "Linux",
		"x-stainless-arch":            "arm64",
		"x-stainless-runtime":         "node",
		"x-stainless-runtime-version": "v20.11.0",
		"x-stainless-retry-count":     "0",
		"x-stainless-timeout":         "1200",
	}
	for k, v := range want {
		if h[k] != v {
			t.Fatalf("cli %s = %q, want %q", k, h[k], v)
		}
	}
	optsOverride := &diskAccountOptions{IdentityVersions: map[string]string{"cli": "2.200.0", "sdk": "7.40.0", "node": "v22.22.0"}}
	_, _, h2, _, ok2 := diskIdentity(doc, diskAccountDetails{Product: "cli"}, optsOverride)
	if !ok2 || h2["X-IDE-Version"] != "2.200.0" || h2["User-Agent"] != "CLI/2.200.0 CodeBuddy/2.200.0" ||
		h2["x-stainless-package-version"] != "7.40.0" || h2["x-stainless-runtime-version"] != "v22.22.0" {
		t.Fatalf("identity_versions override failed: %v", h2)
	}
	optsCompat := &diskAccountOptions{Compat: true}
	_, _, h3, profile3, ok3 := diskIdentity(doc, diskAccountDetails{Product: "workbuddy"}, optsCompat)
	if !ok3 || profile3 != "desktop_compat" {
		t.Fatalf("desktop_compat failed: ok=%v profile=%s", ok3, profile3)
	}
	if h3["x-stainless-package-version"] != "7.39.0" || h3["x-stainless-os"] != "Linux" || h3["x-stainless-arch"] != "arm64" {
		t.Fatalf("desktop_compat missing stainless headers: %v", h3)
	}
	if h3["X-Agent-Core"] != "agent-cli" {
		t.Fatalf("desktop_compat missing X-Agent-Core=agent-cli: %v", h3)
	}
	if h3["X-IDE-Version"] != "5.13.2" || h3["User-Agent"] != "WorkBuddy/5.13.2 WorkBuddy/5.13.2 CLI/2.185.0" {
		t.Fatalf("unexpected CN desktop version headers: %v", h3)
	}
	if _, has := h3["x-stainless-timeout"]; has {
		t.Fatalf("desktop_compat must not send x-stainless-timeout: %v", h3)
	}
	t.Setenv("WB_IDENTITY_OS", "MacOS")
	docIntl := diskCredential{UID: "u2", AccessToken: "sk-test-token", Realm: "intl"}
	_, _, h4, _, ok4 := diskIdentity(docIntl, diskAccountDetails{Product: "workbuddy"}, &diskAccountOptions{})
	if !ok4 || h4["X-IDE-Version"] != "5.13.4" || h4["User-Agent"] != "WorkBuddy/5.13.4 WorkBuddy/5.13.4 CLI/2.185.0" || h4["X-Client-Platform"] != "macos" {
		t.Fatalf("unexpected Intl desktop version/platform headers: %v", h4)
	}
	if h4["X-Client-Product"] != "workbuddy-ai" {
		t.Fatalf("unexpected Intl X-Client-Product: %v", h4["X-Client-Product"])
	}
	if h3["X-Auth-Method"] != "bearer" {
		t.Fatalf("desktop_compat expected X-Auth-Method=bearer, got %q", h3["X-Auth-Method"])
	}
	if h3["X-Userinfo"] == "" {
		t.Fatalf("desktop_compat expected X-Userinfo header")
	}
	_, _, hAPI, _, okAPI := diskIdentity(diskCredential{UID: "u3", AccessToken: "ck_test.secret", Realm: "cn"}, diskAccountDetails{Product: "workbuddy"}, optsCompat)
	if !okAPI || hAPI["X-Auth-Method"] != "api_key" || hAPI["X-Userinfo"] != "" {
		t.Fatalf("desktop_compat api_key headers mismatch: %v", hAPI)
	}
}

func TestDeepReasoningRequestedAndWireCaseInsensitive(t *testing.T) {
	if deepReasoningRequested(map[string]any{"reasoning_effort": "none"}) {
		t.Fatal("reasoning_effort=none must not request reasoning_summary")
	}
	if deepReasoningRequested(map[string]any{"reasoning_effort": ""}) {
		t.Fatal("empty reasoning_effort must not request reasoning_summary")
	}
	if deepReasoningRequested(map[string]any{"thinking": map[string]any{"type": "disabled"}, "reasoning_effort": "high"}) {
		t.Fatal("thinking.type=disabled must disable reasoning_summary")
	}
	if !deepReasoningRequested(map[string]any{"reasoning_effort": "high"}) {
		t.Fatal("reasoning_effort=high should request reasoning_summary")
	}
	plan, err := deepProtocol("chat", map[string]any{
		"messages":         []any{map[string]any{"role": "user", "content": "hi"}},
		"reasoning_effort": "none",
	}, "demo", "")
	if err != nil {
		t.Fatal(err)
	}
	base := map[string]string{"x-ide-version": "9.9.9", "x-conversation-id": "conv-lower"}
	if err := prepareDeepWire(&plan, base, "cli", "demo", ""); err != nil {
		t.Fatal(err)
	}
	var out map[string]any
	zr, err := gzip.NewReader(bytes.NewReader(plan.Upstream.Body))
	if err != nil {
		t.Fatal(err)
	}
	defer zr.Close()
	if err := json.NewDecoder(zr).Decode(&out); err != nil {
		t.Fatal(err)
	}
	if _, has := out["reasoning_summary"]; has {
		t.Fatalf("unexpected reasoning_summary injected when disabled: %v", out["reasoning_summary"])
	}
	ev, _ := out["extra_vars"].(map[string]any)
	hmStr, _ := ev["harnessMetadata"].(string)
	if !strings.Contains(hmStr, `"harnessVersion":"9.9.9"`) {
		t.Fatalf("expected dynamic x-ide-version 9.9.9 in harnessMetadata, got %s", hmStr)
	}
	if !strings.Contains(hmStr, deepContextWindowID("conv-lower")) {
		t.Fatalf("expected lowercase x-conversation-id seed in harnessMetadata, got %s", hmStr)
	}
}
