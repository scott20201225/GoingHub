package main

import (
	"fmt"
	"os"
	"path/filepath"
	"testing"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func TestDiskConcurrencyModes(t *testing.T) {
	diskSettingsEnv(t)
	for _, tc := range []struct {
		name, envLimit, envWait, config string
		accounts, limit, wait           int
	}{
		{"legacy-default", "", "", "", 2, 32, 30000},
		{"legacy-fixed", "128", "0.125", "", 40, 128, 125},
		{"legacy-auto", "auto", "0", "", 41, 41, 0},
		{"inherit-alias", " Pool ", "0.25", `{"mode":"inherit","limit":2,"wait_seconds":1}`, 40, 40, 250},
		{"inherit-fixed", "3", "4.125", `{"mode":"inherit"}`, 40, 3, 4125},
		{"inherit-dynamic", "dynamic", "", `{"mode":"inherit"}`, 1, 32, 30000},
		{"auto-floor", "99", "bad", `{"mode":"auto","wait_seconds":0}`, 1, 32, 0},
		{"auto-count", "bad", "bad", `{"mode":"auto","limit":1,"wait_seconds":0.125}`, 40, 40, 125},
		{"fixed-min", "auto", "1", `{"mode":"fixed","limit":1,"wait_seconds":3600}`, 42, 1, 3600000},
		{"fixed-max", "bad", "NaN", `{"mode":"fixed","limit":4096,"wait_seconds":0.001}`, 1, 4096, 1},
		{"fixed-no-wait", "2", "30", `{"mode":"fixed","limit":3,"wait_seconds":0}`, 1, 3, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv("WB_MAX_CONCURRENT_CHAT", tc.envLimit)
			t.Setenv("WB_CHAT_SLOT_WAIT", tc.envWait)
			var p deepPolicy
			p.Accounts = make([]dispatch.Account, tc.accounts)
			raw := `{"api_keys":[],"account_max_concurrent":4`
			if tc.config != "" {
				raw += `,"chat_concurrency":` + tc.config
			}
			if err := diskSettings([]byte(raw+"}"), &p); err != nil {
				t.Fatal(err)
			}
			if p.Limit != tc.limit || p.WaitMS != tc.wait || p.AccountLimit != 4 {
				t.Fatalf("got limit=%d wait=%d account=%d; want %d, %d, 4", p.Limit, p.WaitMS, p.AccountLimit, tc.limit, tc.wait)
			}
		})
	}
}

func TestDiskConcurrencyInvalid(t *testing.T) {
	diskSettingsEnv(t)
	var p deepPolicy
	p.Limit, p.WaitMS, p.AccountLimit = 7, 80, 2
	reject := func(field string) {
		t.Helper()
		raw := `{"api_keys":[],` + field + `}`
		if diskSettings([]byte(raw), &p) == nil || p.Limit != 7 || p.WaitMS != 80 || p.AccountLimit != 2 {
			t.Errorf("accepted invalid settings or changed previous policy: %s", field)
		}
	}
	for _, cfg := range []string{
		`null`, `[]`, `false`, `"auto"`, `{}`, `{"limit":5}`, `{"mode":null}`, `{"mode":"pool"}`,
		`{"mode":"fixed","limit":1}`, `{"mode":"auto"}`, `{"mode":"fixed","wait_seconds":1}`, `{"mode":"auto","limit":0,"wait_seconds":1}`, `{"mode":"inherit","limit":4097}`,
		`{"mode":"auto","mode":"inherit","wait_seconds":1}`, `{"mode":"auto","wait_seconds":1,"account_max_concurrent":1}`,
		`{"mode":"inherit","wait_seconds":-1}`, `{"mode":"auto","Wait_Seconds":1}`,
	} {
		reject(`"chat_concurrency":` + cfg)
	}
	for _, v := range []string{`0`, `4097`, `-1`, `1.5`, `true`, `"1"`, `null`, `1e999`} {
		reject(`"chat_concurrency":{"mode":"fixed","wait_seconds":1,"limit":` + v + `}`)
	}
	for _, v := range []string{`-0.01`, `3600.01`, `"1"`, `true`, `null`, `1e999`, `NaN`} {
		reject(`"chat_concurrency":{"mode":"auto","wait_seconds":` + v + `}`)
	}
	reject(`"CHAT_CONCURRENCY":{"mode":"auto","wait_seconds":1}`)
	reject(`"account_max_concurrent":11,"chat_concurrency":{"mode":"auto","wait_seconds":1}`)
	t.Setenv("WB_CHAT_SLOT_WAIT", "NaN")
	reject(`"chat_concurrency":{"mode":"inherit"}`)
	t.Setenv("WB_CHAT_SLOT_WAIT", "0")
	t.Setenv("WB_MAX_CONCURRENT_CHAT", "bad")
	reject(`"chat_concurrency":{"mode":"inherit"}`)
}

func TestDiskConcurrencyReload(t *testing.T) {
	diskSettingsEnv(t)
	t.Setenv("WB_CN_CHAT_UPSTREAM", "http://127.0.0.1:1")
	t.Setenv("WB_MAX_CONCURRENT_CHAT", "auto")
	t.Setenv("WB_CHAT_SLOT_WAIT", "2.5")
	dir := t.TempDir()
	for i := 0; i < 33; i++ {
		diskFixtureAccount(t, dir, fmt.Sprintf("fixture-%d", i), nil)
	}
	diskFixtureAccount(t, dir, "disabled", map[string]any{"enabled": false})
	diskFixtureAccount(t, dir, "expired", map[string]any{"expiresAt": time.Now().Unix() - 60})
	w := diskWatcher{dir: dir, engine: &deepEngine{resident: true, standalone: true}}
	write := func(cfg string) {
		t.Helper()
		raw := `{"api_keys":[],"account_max_concurrent":3,"chat_concurrency":` + cfg + `}`
		if err := os.WriteFile(filepath.Join(dir, "settings.json"), []byte(raw), 0600); err != nil {
			t.Fatal(err)
		}
	}
	check := func(limit, wait int) {
		t.Helper()
		if !w.reload(time.Now()) {
			t.Fatal("policy reload failed")
		}
		p := w.engine.policy.Load()
		if p.Limit != limit || p.WaitMS != wait || p.AccountLimit != 3 {
			t.Fatalf("got limit=%d wait=%d account=%d; want %d, %d, 3", p.Limit, p.WaitMS, p.AccountLimit, limit, wait)
		}
	}
	write(`{"mode":"fixed","limit":5,"wait_seconds":0}`)
	check(5, 0)
	write(`{"mode":"inherit"}`)
	check(33, 2500)
	write(`{"mode":"auto","wait_seconds":0.125}`)
	check(33, 125)
	diskFixtureAccount(t, dir, "disabled", nil)
	check(34, 125)
	write(`{"mode":"fixed","limit":0,"wait_seconds":1}`)
	if w.reload(time.Now()) || w.engine.policy.Load() != nil {
		t.Fatal("invalid revision retained a live policy")
	}
	write(`{"mode":"fixed","limit":5,"wait_seconds":0}`)
	check(5, 0)
}
