package main

import (
	"net/http/httptest"
	"os"
	"slices"
	"testing"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func TestUnifiedRouting(t *testing.T) {
	diskSettingsEnv(t)
	t.Setenv("WB_GO_AUTO_ROUTE", "")
	if err := os.Unsetenv("WB_GO_AUTO_ROUTE"); err != nil {
		t.Fatal(err)
	}
	p := &deepPolicy{}
	raw := []byte(`{"api_keys":[{"id":"test","key":"fixture"}],"default_realm":"cn","go_auto_route":true,"realm_priority":["raccoon","intl"],"realm_fallback_chain":"raccoon>codearts,raccoon>cn,raccoon>cn","unified_models_enabled":true,"unified_models":{"Public":{"cn":"A","intl":"B","codearts":"C","raccoon":"D"}}}`)
	if err := diskSettings(raw, p); err != nil {
		t.Fatal(err)
	}
	p.Aliases = map[string]string{"alias": "public"}
	for realm, target := range p.UnifiedModels["public"] {
		p.Accounts = append(p.Accounts, dispatch.Account{UID: realm, Realm: realm, Models: []string{target}, Enabled: true})
		if got := routeModel(p, "ALIAS", realm); got != target {
			t.Fatal(realm, got)
		}
		ids, ok := dispatch.Catalog(p.Config, "fixture", realm, catalogAliases(p, realm))
		if !ok || !slices.Contains(ids, "public") || !slices.Contains(ids, "alias") {
			t.Fatal(ids)
		}
	}
	check := func(explicit string, want ...string) {
		t.Helper()
		if got := routeCandidates(p, p.Config, "fixture", "alias", explicit); !slices.Equal(got, want) {
			t.Fatal(got, want)
		}
	}
	check("", "raccoon", "codearts", "cn")
	check("intl", "intl")
	p.Keys[0].Models = []string{"A"}
	check("", "cn")
	ids, ok := dispatch.Catalog(p.Config, "fixture", "intl", catalogAliases(p, "intl"))
	if !ok || len(ids) != 0 {
		t.Fatal("forbidden target advertised", ids)
	}
	p.Keys[0].Models = nil
	p.Keys[0].Realm = "raccoon"
	check("", "raccoon")
	p.KeyFallback = p.fallbacks()
	check("", "raccoon", "codearts", "cn")
	check("intl", "raccoon")
	p.Keys[0].Realm = ""
	p.Keys[0].Accounts = []string{"intl"}
	check("", "intl")
	p.Keys[0].Realm = "cn"
	check("raccoon", "cn")
	if routeModel(p, "C", "cn") != "A" {
		t.Fatal("reverse")
	}
	p.UnifiedModels["other"] = map[string]string{"codearts": "C", "cn": "different"}
	if routeModel(p, "C", "cn") != "C" {
		t.Fatal("ambiguous")
	}
	p.UnifiedModelsEnabled = false
	if routeModel(p, "alias", "cn") != "public" {
		t.Fatal("disabled")
	}
}
func TestRoutingSession(t *testing.T) {
	t.Setenv("WB_AFFINITY_BY_PREFIX", "1")
	t.Setenv("WB_AFFINITY_STABLE_KEY", "1")
	r := httptest.NewRequest("POST", "/", nil)
	body := map[string]any{"messages": []any{
		map[string]any{"role": "system", "content": "s"},
		map[string]any{"role": "user", "content": "a"},
	}}
	first := requestSession(r, body)
	if first == "" {
		t.Fatal("empty prefix key")
	}
	body["messages"] = append(body["messages"].([]any),
		map[string]any{"role": "assistant", "content": "b"},
		map[string]any{"role": "user", "content": "c"})
	second, base := requestSessionWithCarry(r, body)
	if second == "" || second == first || base != first {
		t.Fatalf("second turn: session=%q first=%q base=%q", second, first, base)
	}
	// Later turns stay on the stable key (first assistant reply only).
	body["messages"] = append(body["messages"].([]any),
		map[string]any{"role": "assistant", "content": "d"},
		map[string]any{"role": "user", "content": "e"})
	if got, _ := requestSessionWithCarry(r, body); got != second {
		t.Fatalf("third turn drifted: %q != %q", got, second)
	}
	// Stable-key switch off restores the prefix-only behaviour.
	t.Setenv("WB_AFFINITY_STABLE_KEY", "0")
	if got, _ := requestSessionWithCarry(r, body); got != first {
		t.Fatalf("stable-off key %q != %q", got, first)
	}
	// conversation ids are deterministic per (uid, session) and never empty.
	if conversationIDFor("u", "s1") == conversationIDFor("u", "s2") {
		t.Fatal("conversation id collision")
	}
	if conversationIDFor("u", "s1") != conversationIDFor("u", "s1") {
		t.Fatal("conversation id unstable")
	}
	if accountConversationID("u", true) != accountConversationID("u", true) {
		t.Fatal("account conversation id unstable")
	}
	body["metadata"] = map[string]any{"session_id": "meta"}
	if requestSession(r, body) != "meta" {
		t.Fatal("metadata")
	}
	r.Header.Set("Session-ID", "head")
	if requestSession(r, body) != "head" {
		t.Fatal("header")
	}
}
func TestRoutingCredit(t *testing.T) {
	now := time.Unix(10000, 0)
	s := creditSchedule([]byte(`{"remain":5,"used":95,"updated_at":10000,"packages":[{"remain":5,"days_left":1},{"remain":3,"days_left":0.5,"status":3}]}`), now, 7, 70, true)
	if s.Until != 96400 || s.ShareCap != 70 || s.Weight != 4 || s.Urgency != 8 {
		t.Fatal(s)
	}
}

func TestRoutingCreditWindowRisk(t *testing.T) {
	now := time.Unix(10000, 0)
	raw := []byte(`{"packages":[
		{"remain":462,"days_left":4},{"remain":0.11,"days_left":1},
		{"remain":99999,"days_left":4.1},{"remain":99999,"days_left":0},
		{"remain":99999,"days_left":1,"status":3},
		{"remain":99999,"days_left":1,"no_expiry":true},
		{"remain":99999,"days_left":1,"is_expired":true},
		{"remain":99999,"days_left":1,"package_code":"enterprise"}
	]}`)
	s := creditSchedule(raw, now, 4, 0, false)
	later := creditSchedule([]byte(`{"packages":[{"remain":5.65,"days_left":3}]}`), now, 4, 0, false)
	if s.Until != 96400 || s.ShareCap != 0 || s.Urgency != 10 || later.Urgency != 4 {
		t.Fatal(s, later)
	}
}

func TestRoutingCreditTinyFirstPackage(t *testing.T) {
	now := time.Unix(10000, 0)
	urgency := func(packages string) int {
		return creditSchedule([]byte(`{"packages":[`+packages+`]}`), now, 7, 0, false).Urgency
	}
	first := `{"remain":0.11,"days_left":4.456667}`
	many := first
	for i := 0; i < 12; i++ {
		many += `,{"remain":38.5,"days_left":6.25}`
	}
	later := urgency(`{"remain":5.65,"days_left":6.456667}`)
	if urgency(first) >= later || urgency(many) <= later {
		t.Fatal(urgency(first), later, urgency(many))
	}
}

func TestRoutingCreditTodayUntil(t *testing.T) {
	now := time.Date(2026, 12, 19, 10, 0, 0, 0, time.Local)
	soon := now.Add(2 * time.Hour).Format(time.RFC3339)
	tomorrow := now.Add(20 * time.Hour).Format(time.RFC3339)
	raw := []byte(`{"packages":[
		{"remain":10,"expire_time":"` + tomorrow + `","status":0},
		{"remain":5,"expire_time":"` + soon + `","status":0},
		{"remain":99,"expire_time":"` + now.Add(time.Hour).Format(time.RFC3339) + `","status":3}
	]}`)
	s := creditSchedule(raw, now, 0, 0, false)
	want := now.Add(2 * time.Hour).Unix()
	if s.TodayUntil != want {
		t.Fatalf("expected TodayUntil=%d even with window=0, got %d", want, s.TodayUntil)
	}
}
