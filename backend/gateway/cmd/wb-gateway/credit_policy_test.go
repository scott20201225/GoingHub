package main

import (
	"testing"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func TestCreditPolicyEstimateMinimum(t *testing.T) {
	p := &deepPolicy{Guards: creditScopes{"global": {Precheck: true, Fallback: 7}}}
	d := &deepEngine{}
	for _, route := range []string{"chat", "image", "video", "audio"} {
		for _, model := range []string{"paid", "free"} {
			cfg := dispatch.Config{Accounts: []dispatch.Account{{Realm: "intl", Guard: &dispatch.CreditGuard{Precheck: true, FreeModels: []string{"FREE"}}}}}
			in := dispatch.Input{Model: model}
			d.projectCreditCosts(p, &cfg, &in, route, route == "chat", false, nil)
			want := 7.0
			if model == "free" {
				want = 0
			}
			if got := cfg.Accounts[0].Guard.Cost; got != want {
				t.Fatalf("%s %s cost=%g", route, model, got)
			}
		}
	}
}
