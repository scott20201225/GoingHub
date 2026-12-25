package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

func diskSettingsEnv(t *testing.T) {
	t.Helper()
	t.Setenv("API_KEY", "")
	for _, name := range []string{"WB_MAX_CONCURRENT_CHAT", "WB_CHAT_SLOT_WAIT", "WB_ENABLE_ANTHROPIC_MESSAGES", "WB_PROXY_DEFAULT_REALM"} {
		t.Setenv(name, "")
	}
}

func TestDiskSettingsHarness(t *testing.T) {
	diskSettingsEnv(t)
	t.Setenv("WB_MAX_CONCURRENT_CHAT", "128")
	t.Setenv("WB_CHAT_SLOT_WAIT", "0.25")
	t.Setenv("WB_ENABLE_ANTHROPIC_MESSAGES", "1")
	const raw = `{"api_keys":[{"id":"k_test_1","name":"hybrid-test-key","key":"fixture","enabled":true,"realm":"cn","concurrency_limit":2,"daily_token_limit":1}],
 "scheduler_enabled":false,"daily_activity":false,"update_check_enabled":false,"credits_refresh_hours":0,"pricing_enabled":false,
 "gateway_engine":"go","gateway_native_routes":["messages"],"upstream":{"header_timeout_seconds":15.0,"idle_timeout_seconds":30,"body_timeout_seconds":30},"usage_storage":"sqlite"}`
	p := deepPolicy{Features: map[string]bool{"images": true}, Since: 1, ValidUntil: 2, Settings: "test", Digest: "digest"}
	if err := diskSettings([]byte("\xef\xbb\xbf"+raw), &p); err != nil {
		t.Fatal(err)
	}
	if len(p.Keys) != 1 || p.Keys[0].ID != "k_test_1" || p.Keys[0].Realm != "cn" || p.Keys[0].DailyTokens != 1000000 || p.Keys[0].Limit != 2 || !localSettings([]byte(raw), p.Keys) {
		t.Fatal("key mismatch")
	}
	if p.Limit != 128 || p.WaitMS != 250 || !p.Features["messages"] || !p.Features["images"] || p.Since != 1 || p.ValidUntil != 2 || p.Settings != "test" || p.Digest != "digest" {
		t.Fatal("policy mismatch")
	}
}

func TestDiskSettingsPermissions(t *testing.T) {
	diskSettingsEnv(t)
	const raw = `{"api_keys":[{"id":"test","key":"fixture","realm":"CN","models":"MODEL/*; foo,foo","accounts":["a","a","B"],"max_concurrency":3,"credit_limit":1.25},
 {"id":"disabled","key":"other","enabled":false},{"id":"old","key":"","deleted_at":"2026-01-01"}],
 "auth_disabled":false,"account_max_concurrent":4,"ip_blacklist":["127.0.0.9/24","127.0.0.0/24","2001:db8::1"],"enable_anthropic_messages":true,
 "model_aliases_enabled":true,"model_aliases":[{"alias":"SHORT","target":"Model/A"}],"prompt":{"mode":"custom","text":" hello ","file":"unused"}}`
	var p deepPolicy
	if err := diskSettings([]byte(raw), &p); err != nil {
		t.Fatal(err)
	}
	if len(p.Keys) != 1 || !localSettings([]byte(raw), p.Keys) {
		t.Fatal("inconsistent local authorization")
	}
	k := p.Keys[0]
	if !slices.Equal(k.Models, []string{"model/*", "foo"}) || !slices.Equal(k.Accounts, []string{"a", "B"}) || k.DailyCredit != 1.25 || k.Limit != 3 || p.AccountLimit != 4 {
		t.Fatal("restrictions")
	}
	if !slices.Equal(p.Deny, []string{"127.0.0.0/24", "2001:db8::1"}) || !p.denied("127.0.0.1:80") || p.denied("192.0.2.1:80") {
		t.Fatal("ip deny")
	}
	if !p.Features["messages"] || p.Aliases["short"] != "Model/A" || !p.ReplacePrompt || p.Prompt != " hello " {
		t.Fatal("features")
	}
	if err := diskSettings([]byte(`{"api_keys":[],"api_key_set":true,"api_key":"stale"}`), &p); err != nil || len(p.Keys) != 0 || p.Features["messages"] || p.ReplacePrompt || p.AccountLimit != 0 || len(p.Deny) != 0 || len(p.Aliases) != 0 {
		t.Fatal("stale permissions")
	}
}

func TestDiskSettingsDailyGuards(t *testing.T) {
	diskSettingsEnv(t)
	for _, name := range []string{"daily_token_limit", "daily_credit_limit", "model_daily_token_limit", "reserve_credits"} {
		t.Run(name, func(t *testing.T) {
			for _, value := range []string{"0", "123", "0.25", "-1", "false", `"1"`, "[]", "null", "1e999"} {
				for _, scope := range []string{"", "global", "cn", "intl", "unknown"} {
					field := `"` + name + `":` + value
					if scope != "" {
						field = `"limits":{"` + name + `":{"` + scope + `":` + value + `}}`
					}
					raw := `{"api_keys":[],` + field + `}`
					ok := value == "0" || value == "123" || name == "reserve_credits" && value == "0.25" || scope != "" && value == "null"
					err := diskSettings([]byte(raw), new(deepPolicy))
					if (err == nil) != (ok && scope != "unknown") {
						t.Errorf("scope=%q value=%s err=%v", scope, value, err)
					}
				}
			}
		})
	}
}

func TestDiskSettingsFailClosed(t *testing.T) {
	diskSettingsEnv(t)
	p := deepPolicy{Default: "cn", Prompt: "original", Features: map[string]bool{"messages": true}}
	invalid := []string{`null`, `{}`, `{"api_keys":null}`, `{"api_keys":[]}{}`, `{"api_keys":[],"API_KEYS":[]}`, `{"api_keys":[{"key":"fixture"}]}`,
		`{"api_keys":[{"id":"a","key":"fixture"},{"id":"b","key":"fixture"}]}`, `{"api_keys":[{"id":"a","key":"fixture"},{"id":"a","key":"b"}]}`}
	for _, field := range []string{`"extra_permissions":[]`, `"realm":"other"`, `"Enabled":false`, `"enabled":null`, `"enabled":true,"enabled":false`, `"models":null`, `"models":[""]`, `"models":["["]`, `"accounts":{}`, `"accounts":[null]`, `"concurrency_limit":-1`, `"credit_limit":0.001`, `"daily_token_limit":9223372036855`} {
		invalid = append(invalid, `{"api_keys":[{"id":"k","key":"fixture",`+field+`}]}`)
	}
	for _, field := range []string{`"auth_disabled":true`, `"key_permissions":{}`, `"ip_allowlist":[]`, `"ip_blacklist":["bad"]`, `"enable_anthropic_messages":1`, `"account_max_concurrent":11`, `"limits":{"unknown":{}}`, `"prompt":{"mode":"invalid"}`, `"model_aliases_enabled":true,"model_aliases":{"a":null}`} {
		invalid = append(invalid, `{"api_keys":[],`+field+`}`)
	}
	for i, raw := range invalid {
		err := diskSettings([]byte(raw), &p)
		if err == nil || strings.Contains(err.Error(), "fixture") || p.Default != "cn" || p.Prompt != "original" || !p.Features["messages"] {
			t.Errorf("invalid case %d", i)
		}
	}
}

func TestDiskPromptUnreadableFileFailsOpen(t *testing.T) {
	diskSettingsEnv(t)
	dir := t.TempDir()
	gbk := filepath.Join(dir, "gbk.txt")
	if err := os.WriteFile(gbk, []byte{0xc4, 0xe3, 0xba, 0xc3}, 0600); err != nil {
		t.Fatal(err)
	}
	valid := filepath.Join(dir, "valid.txt")
	if err := os.WriteFile(valid, []byte("custom\r\nprompt"), 0600); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name string
		file string
		ok   bool
	}{
		{"missing file fails open", filepath.Join(dir, "missing.txt"), true},
		{"gbk non-utf8 fails open", gbk, true},
		{"unc path fails open", `\\server\share\prompt.txt`, true},
		{"valid utf8 file loads", valid, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := deepPolicy{Prompt: "sentinel", ReplacePrompt: true}
			pj, _ := json.Marshal(map[string]any{"mode": "append", "text": "", "file": tc.file})
			raw := []byte(`{"api_keys":[],"prompt":` + string(pj) + `}`)
			err := diskSettings(raw, &p)
			if tc.ok {
				if err != nil {
					t.Fatalf("unreadable prompt file must fail open like Python, got err=%v", err)
				}
				if p.Prompt != "" || p.ReplacePrompt {
					t.Fatalf("fail-open must not inject prompt or remove system: Prompt=%q Replace=%v", p.Prompt, p.ReplacePrompt)
				}
				body := map[string]any{"model": "demo", "messages": []any{
					map[string]any{"role": "system", "content": "CLIENT-SYS"},
					map[string]any{"role": "user", "content": "hi"},
				}}
				plan, perr := deepProtocolPolicy("chat", body, "demo", &p)
				if perr != nil {
					t.Fatalf("protocol plan failed: %v", perr)
				}
				var decoded map[string]any
				if uerr := json.Unmarshal(plan.Upstream.Body, &decoded); uerr != nil {
					t.Fatal(uerr)
				}
				msgs := decoded["messages"].([]any)
				if len(msgs) != 2 || msgs[0].(map[string]any)["content"] != "CLIENT-SYS" {
					t.Fatalf("client system altered by fail-open: %v", msgs)
				}
			} else if err != nil || p.Prompt != "custom\nprompt" || p.ReplacePrompt {
				t.Fatalf("valid prompt file not loaded: err=%v Prompt=%q Replace=%v", err, p.Prompt, p.ReplacePrompt)
			}
		})
	}
	// Invalid mode must still be rejected (pinned by TestDiskSettingsFailClosed).
	if err := diskSettings([]byte(`{"api_keys":[],"prompt":{"mode":"invalid"}}`), new(deepPolicy)); err == nil {
		t.Fatal("invalid prompt mode must still fail")
	}
	// Single non-duplicate uppercase key in timeout map must pass both unambiguousJSON and diskSettings.
	singleUpper := []byte(`{"api_keys":[],"upstream":{"body_timeout_by_model":{"GLM-5.4":600}}}`)
	if !unambiguousJSON(singleUpper) {
		t.Fatal("single uppercase model key must be unambiguous JSON")
	}
	if err := diskSettings(singleUpper, new(deepPolicy)); err != nil {
		t.Fatalf("single uppercase model key rejected by diskSettings: %v", err)
	}
}

func TestDiskSettingsLocalSources(t *testing.T) {
	diskSettingsEnv(t)
	dir := t.TempDir()
	p := deepPolicy{AccountsDir: dir}
	t.Setenv("WB_PROXY_DEFAULT_REALM", "intl")
	file := filepath.Join(dir, "prompt.txt")
	if err := os.WriteFile(file, []byte("one\r\ntwo"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "active_realm.json"), []byte(`{"realm":"cn"}`), 0600); err != nil {
		t.Fatal(err)
	}
	pathJSON, _ := json.Marshal(file)
	raw := `{"api_key_set":true,"api_key":"legacy-test","prompt":{"mode":"append","file":` + string(pathJSON) + `},"model_aliases_enabled":true,"model_aliases":{"A":"Target"}}`
	if err := diskSettings([]byte(raw), &p); err != nil {
		t.Fatal(err)
	}
	if p.Default != "cn" || p.Aliases["a"] != "Target" || p.Prompt != "one\ntwo" || p.ReplacePrompt || len(p.Keys) != 1 || p.Keys[0].ID != "legacy" {
		t.Fatal("legacy settings mismatch")
	}
}

func TestDiskSettingsScopedLimitsIntegration(t *testing.T) {
	diskSettingsEnv(t)
	raw := []byte(`{"api_keys":[{"id":"test","key":"fixture","daily_token_limit":1}],
        "daily_token_limit":20,"daily_credit_limit":30,"model_daily_token_limit":40,"reserve_credits":1.5,
        "limits":{"daily_token_limit":{"global":50,"cn":0,"intl":null},
        "daily_credit_limit":{"cn":60},"model_daily_token_limit":{"intl":70},
        "reserve_credits":{"global":0.5,"cn":null,"intl":0}}}`)
	var p deepPolicy
	if err := diskSettings(raw, &p); err != nil {
		t.Fatal(err)
	}
	if err := p.localLimits(raw); err != nil {
		t.Fatal(err)
	}
	if p.Keys[0].DailyTokens != 1000000 || p.daily["cn"] != (dailyGuard{credits: 60, model: 40}) ||
		p.daily["intl"] != (dailyGuard{tokens: 50, credits: 30, model: 70}) {
		t.Fatal("daily scope precedence")
	}
}
