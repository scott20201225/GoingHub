package main

import (
	"testing"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func accountsFixture() []dispatch.Account {
	return []dispatch.Account{
		{UID: "cn-acct-1", Realm: "cn", Enabled: true,
			Models: []string{"hy4flash-free", "hy3", "deepseek-v4.1-flash", "glm-5.3"}},
		{UID: "codearts-acct-1", Realm: "codearts", Enabled: true,
			Models: []string{"deepseek-v4.1-flash-1017", "kimi-k3.1-pro", "glm-5.3", "deepseek-v4.1-flash"}},
	}
}

func TestAutoRouteFreeModelGoesCN(t *testing.T) {
	for _, model := range []string{"hy4flash-free", "hy3", "hy4-preview-f", "hy4free"} {
		if got := autoRouteRealm(model, accountsFixture(), nil, "codearts"); got != "cn" {
			t.Fatalf("%s routed to %q, want cn", model, got)
		}
	}
}

func TestAutoRouteCodeArtsOnlyModel(t *testing.T) {
	for _, model := range []string{"deepseek-v4.1-flash-1017", "kimi-k3.1-pro"} {
		if got := autoRouteRealm(model, accountsFixture(), nil, "cn"); got != "codearts" {
			t.Fatalf("%s routed to %q, want codearts", model, got)
		}
	}
}

func TestAutoRouteSharedModelFollowsDefault(t *testing.T) {
	// glm-5.3 exists on both sides; the panel default decides.
	if got := autoRouteRealm("glm-5.3", accountsFixture(), nil, "codearts"); got != "codearts" {
		t.Fatalf("shared model should follow default codearts, got %q", got)
	}
	if got := autoRouteRealm("glm-5.3", accountsFixture(), nil, "cn"); got != "cn" {
		t.Fatalf("shared model should follow default cn, got %q", got)
	}
}

func TestAutoRouteUnknownModelFollowsDefault(t *testing.T) {
	if got := autoRouteRealm("never-heard-of-this", accountsFixture(), nil, "codearts"); got != "codearts" {
		t.Fatalf("unknown model should follow default, got %q", got)
	}
}

func TestAutoRouteEmptyCatalogueFallsBack(t *testing.T) {
	// A cold process has no catalogues yet; routing must not guess.
	if got := autoRouteRealm("deepseek-v4.1-flash-1017", nil, nil, "cn"); got != "cn" {
		t.Fatalf("empty catalogue should follow default, got %q", got)
	}
}

func TestAutoRouteUsesRouteModelsWhenAccountListEmpty(t *testing.T) {
	// Account has no Models but the per-route catalogue knows it.
	accts := []dispatch.Account{
		{UID: "a", Realm: "codearts", Enabled: true},
	}
	routes := map[string]map[string][]string{"a": {"chat": {"special-model"}}}
	if got := autoRouteRealm("special-model", accts, routes, "cn"); got != "codearts" {
		t.Fatalf("route catalogue should have been used, got %q", got)
	}
}

func TestAutoRouteIgnoresDisabledAccounts(t *testing.T) {
	accts := []dispatch.Account{
		{UID: "a", Realm: "codearts", Enabled: false, Models: []string{"only-model"}},
	}
	if got := autoRouteRealm("only-model", accts, nil, "cn"); got != "cn" {
		t.Fatalf("disabled account should not sway routing, got %q", got)
	}
}
