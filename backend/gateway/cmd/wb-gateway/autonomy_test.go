package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func saveAuthority(t *testing.T, path string, obj any) string {
	t.Helper()
	raw, err := json.Marshal(obj)
	if err != nil {
		t.Fatal(err)
	}
	if err = os.WriteFile(path, raw, 0600); err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:])
}

func authorityFixture(t *testing.T) (*deepPolicy, map[string]any) {
	t.Helper()
	root := t.TempDir()
	p := &deepPolicy{AccountsDir: root, Settings: filepath.Join(root, "settings.json"), ValidUntil: time.Now().Unix() + 10}
	p.Digest = saveAuthority(t, p.Settings, map[string]any{"api_keys": []any{map[string]any{"id": "one", "key": "local-client", "enabled": true}}})
	p.Keys = []dispatch.Key{{ID: "one", Secret: "local-client", Enabled: true}}
	expiry := time.Now().Unix() + 900
	doc := map[string]any{"uid": "a", "realm": "cn", "enabled": true, "accessToken": "fixture-a", "expiresAt": expiry * 1000, "weight": 5}
	saveAuthority(t, filepath.Join(root, "unrelated-name.json"), doc)
	p.Accounts = []dispatch.Account{{UID: "a", Realm: "cn", Enabled: true, Models: []string{"demo", "other"}, Headers: map[string]string{"Authorization": "Bearer fixture-a"}, URL: "http://127.0.0.1:1/chat", Expires: expiry + 100}}
	p.local = newAutonomy(root)
	p.local.capture(p)
	return p, doc
}

func TestAutonomyAuthoritativeChanges(t *testing.T) {
	p, doc := authorityFixture(t)
	p.ValidUntil = time.Now().Unix() - 1
	cfg := p.local.filter(p, p.Config)
	if !p.local.current(p) || len(cfg.Accounts) != 1 || cfg.Accounts[0].Weight != 5 || cfg.Accounts[0].Expires != doc["expiresAt"].(int64)/1000 {
		t.Fatal("unchanged account unavailable")
	}
	path := filepath.Join(p.AccountsDir, "unrelated-name.json")
	st, _ := os.Stat(path)
	doc["accessToken"] = "fixture-b"
	saveAuthority(t, path, doc)
	if err := os.Chtimes(path, st.ModTime(), st.ModTime()); err != nil {
		t.Fatal(err)
	}
	if p.local.current(p) || len(p.local.filter(p, p.Config).Accounts) != 0 {
		t.Fatal("same-size replacement bypassed revocation")
	}
	lease, status, _ := dispatch.New().Acquire(context.Background(), cfg, dispatch.Input{Secret: "local-client", Model: "demo"}, nil)
	if lease != nil || status != 503 {
		t.Fatal("stale queued credential admitted")
	}
	p.local.capture(p)
	if p.local.current(p) {
		t.Fatal("file alone activated new credential")
	}
	p.Accounts[0].Headers["Authorization"] = "Bearer fixture-b"
	p.local.capture(p)
	if !p.local.current(p) {
		t.Fatal("publisher refresh not activated")
	}
	doc["enabled"] = false
	saveAuthority(t, path, doc)
	if p.local.current(p) {
		t.Fatal("disabled account still active")
	}
	p.local.capture(p)
	if p.local.current(p) {
		t.Fatal("stale publisher overrode disk disable")
	}
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	if p.local.current(p) {
		t.Fatal("deleted account admitted")
	}
}

func TestAutonomyFailClosed(t *testing.T) {
	for _, field := range []string{"expiry", "ban", "cooldown", "settings", "wrong-dir", "duplicate", "missing", "disabled-key", "media"} {
		t.Run(field, func(t *testing.T) {
			p, doc := authorityFixture(t)
			path := filepath.Join(p.AccountsDir, "unrelated-name.json")
			switch field {
			case "expiry":
				doc["expiresAt"] = time.Now().Unix() - 1
				saveAuthority(t, path, doc)
			case "cooldown":
				doc["cooldownUntil"] = time.Now().Unix() + 60
				saveAuthority(t, path, doc)
			case "ban":
				doc["accountBanned"] = true
				saveAuthority(t, path, doc)
			case "settings":
				p.Digest = saveAuthority(t, p.Settings, []int{1})
			case "wrong-dir":
				p.local = newAutonomy(t.TempDir())
			case "duplicate":
				saveAuthority(t, filepath.Join(p.AccountsDir, "second.json"), doc)
			case "missing":
				if err := os.Remove(path); err != nil {
					t.Fatal(err)
				}
			case "disabled-key":
				p.Digest = saveAuthority(t, p.Settings, map[string]any{"api_keys": []any{map[string]any{"id": "one", "key": "local-client", "enabled": false}}})
			case "media":
				p.Headers = map[string]map[string]string{"a": {"Authorization": "Bearer wrong"}}
			}
			p.local.capture(p)
			if p.local.current(p) || len(p.local.filter(p, p.Config).Accounts) != 0 {
				t.Fatal("invalid policy accepted")
			}
		})
	}
}

func TestAutonomyFilterAndEmbedding(t *testing.T) {
	p, doc := authorityFixture(t)
	doc["disabledModels"] = []string{"OTHER"}
	saveAuthority(t, filepath.Join(p.AccountsDir, "unrelated-name.json"), doc)
	embed := p.Accounts[0]
	embed.UID = "embeddings:a"
	embed.Realm = "embeddings"
	embed.URL = "https://fixture.invalid/embeddings"
	p.EmbeddingRealms = map[string]string{embed.UID: "cn"}
	p.Accounts = append(p.Accounts, embed)
	p.local.capture(p)
	cfg := p.Config
	embed.UID = "a"
	embed.Realm = "cn"
	cfg.Accounts = []dispatch.Account{embed}
	got := p.local.filter(p, cfg)
	if len(got.Accounts) != 1 || len(got.Accounts[0].Models) != 1 || got.Accounts[0].Models[0] != "demo" || len(p.Accounts[0].Models) != 2 {
		t.Fatal("lost source binding or broadened authorization")
	}
}

func TestAutonomyProviderState(t *testing.T) {
	p, _ := authorityFixture(t)
	dir := filepath.Join(p.AccountsDir, "raccoon")
	if err := os.Mkdir(dir, 0700); err != nil {
		t.Fatal(err)
	}
	saveAuthority(t, filepath.Join(dir, "test.json"), map[string]any{"uid": "r", "access_token": "r-test", "expires_at": time.Now().Unix() + 60})
	p.Accounts = append(p.Accounts, dispatch.Account{UID: "r", Realm: "raccoon", Enabled: true, Headers: map[string]string{"Authorization": "Bearer r-test"}, URL: "https://local.invalid"})
	p.local.capture(p)
	if len(p.local.filter(p, p.Config).Accounts) != 2 {
		t.Fatal("missing provider")
	}
	saveAuthority(t, filepath.Join(dir, "state.json"), []any{map[string]any{"name": "r", "manual_disabled": true}})
	if !p.local.current(p) || len(p.local.filter(p, p.Config).Accounts) != 1 {
		t.Fatal("provider revoke not isolated")
	}
	p.local.capture(p)
	if len(p.local.filter(p, p.Config).Accounts) != 1 {
		t.Fatal("revoked provider reactivated")
	}
}

func TestAutonomyCacheIsNotAuthority(t *testing.T) {
	p, _ := authorityFixture(t)
	path := filepath.Join(p.AccountsDir, ".wb-gateway-cache", "authority-v1.json")
	b, err := os.ReadFile(path)
	if err != nil || !json.Valid(b) || len(b) <= 2 {
		t.Fatal("missing index", err)
	}
	for _, secret := range []string{p.Keys[0].Secret, p.Accounts[0].Headers["Authorization"][7:], "unrelated-name.json"} {
		if bytes.Contains(b, []byte(secret)) {
			t.Fatal("sensitive cache")
		}
	}
	if err := os.WriteFile(path, []byte("invalid"), 0600); err != nil {
		t.Fatal(err)
	}
	if !p.local.current(p) {
		t.Fatal("cache corruption invalidated valid source")
	}
	if err := os.Remove(filepath.Join(p.AccountsDir, "unrelated-name.json")); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, b, 0600); err != nil {
		t.Fatal(err)
	}
	if p.local.current(p) || len(p.local.filter(p, p.Config).Accounts) > 0 {
		t.Fatal("cache restored deleted account")
	}
}

func TestAutonomyKeyRestrictions(t *testing.T) {
	p, _ := authorityFixture(t)
	digest := saveAuthority(t, p.Settings, map[string]any{"api_keys": []any{map[string]any{
		"id": "one", "key": p.Keys[0].Secret, "models": " DEMO;demo", "accounts": []string{"a"}, "daily_token_limit": 2, "credit_limit": 0.5, "concurrency_limit": 1,
	}}})
	if p.local.current(p) {
		t.Fatal("settings changed without invalidation")
	}
	p.Digest = digest
	p.local.capture(p)
	if p.local.current(p) {
		t.Fatal("publisher bypassed key restrictions")
	}
	k := &p.Keys[0]
	k.Models = []string{"demo"}
	k.Accounts = []string{"a"}
	k.DailyTokens = 2000000
	k.DailyCredit = .5
	k.Limit = 1
	p.local.capture(p)
	if !p.local.current(p) {
		t.Fatal("normalized permissions rejected")
	}
	for _, raw := range []string{`{"enabled":false,"Enabled":true}`, `{"enabled":null}`, `{"uid":"a","uid":"b"}`} {
		if unambiguousJSON([]byte(raw)) {
			t.Fatal("accepted ambiguous configuration")
		}
	}
}

func TestAutonomyCodeArts(t *testing.T) {
	p, _ := authorityFixture(t)
	dir := filepath.Join(p.AccountsDir, "codearts")
	if err := os.Mkdir(dir, 0700); err != nil {
		t.Fatal(err)
	}
	saveAuthority(t, filepath.Join(dir, "codearts-c.json"), map[string]any{"user_id": "c", "cloud_dragon_token": "cloud", "access_key_id": "ak", "secret_access_key": "sk", "expiration": time.Now().Add(time.Hour).UTC().Format(time.RFC3339)})
	p.Accounts = []dispatch.Account{{UID: "c", Realm: "codearts", Enabled: true, Headers: map[string]string{"X-Auth-Token": "cloud"}, Signing: map[string]string{"access_key_id": "ak", "secret_access_key": "sk", "security_token": "cloud"}}}
	p.local.capture(p)
	if !p.local.current(p) {
		t.Fatal("valid signing plan rejected")
	}
	p.Accounts[0].Signing["secret_access_key"] = "changed"
	if len(p.local.filter(p, p.Config).Accounts) != 0 {
		t.Fatal("changed signing plan accepted")
	}
	p.local.capture(p)
	if p.local.current(p) {
		t.Fatal("publisher overrode signing authority")
	}
}
