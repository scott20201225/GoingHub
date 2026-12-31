package main

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"slices"
	"testing"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func TestDiskSettingsKeyPoolScopeValidation(t *testing.T) {
	p := &deepPolicy{}
	raw := []byte(`{"api_keys":[
		{"id":"k0","key":"sk-def-1234","realm":"cn"},
		{"id":"k1","key":"sk-med-1234","realm":"cn","pool_scope":"media"},
		{"id":"k2","key":"sk-all-1234","realm":"intl","pool_scope":"all"}
	]}`)
	if err := diskSettings(raw, p); err != nil {
		t.Fatalf("valid pool_scope rejected: %v", err)
	}
	if p.Keys[0].PoolScope != "" || p.Keys[1].PoolScope != "media" || p.Keys[2].PoolScope != "all" {
		t.Fatalf("unexpected pool_scopes: %+v", p.Keys)
	}

	invalid := []string{
		`{"api_keys":[{"id":"x","key":"sk-1234","realm":"cn","pool_scope":"bogus"}]}`,
		`{"api_keys":[{"id":"x","key":"sk-1234","realm":"codearts","pool_scope":"media"}]}`,
	}
	for _, s := range invalid {
		if err := diskSettings([]byte(s), &deepPolicy{}); err == nil {
			t.Fatalf("expected invalid pool_scope rejected: %s", s)
		}
	}
}

func TestDeepCatalogKeyPoolScope(t *testing.T) {
	kling := &mediaPrice{tags: []string{"text-to-video", "image-to-video"}}
	kling.Generation.MinSeconds = 3
	kling.Generation.MaxSeconds = 15
	kling.Generation.Resolutions = []string{"720P"}
	p := &deepPolicy{
		Default: "cn",
		RouteModels: map[string]map[string][]string{
			"cn-txt": {"chat": {"deepseek-v4.1-flash"}},
			"cn-med": {"image": {"hunyuan-image-alpha"}, "video": {"kling-video-v3"}},
			"intl-m": {"chat": {"gpt-6-sol"}, "image": {"hy-image-3.5"}},
		},
		MediaBudgets: map[string]deepMediaBudget{
			"cn-med": {
				"hunyuan-image-alpha": {Image: 5.7, tags: []string{"text-to-image"}},
				"kling-video-v3":      *kling,
			},
			"intl-m": {
				"hy-image-3.5": {Image: 5.7, tags: []string{"text-to-image", "image-to-image"}},
			},
		},
		Config: dispatch.Config{
			Keys: []dispatch.Key{
				{ID: "k-def", Enabled: true, Secret: "sk-def", Realm: "cn", PoolScope: ""},
				{ID: "k-med-cn", Enabled: true, Secret: "sk-med-cn", Realm: "cn", PoolScope: "media"},
				{ID: "k-med-intl", Enabled: true, Secret: "sk-med-intl", Realm: "intl", PoolScope: "media"},
				{ID: "k-all-cn", Enabled: true, Secret: "sk-all-cn", Realm: "cn", PoolScope: "all"},
			},
			Accounts: []dispatch.Account{
				{UID: "cn-txt", Realm: "cn", PoolScope: "text", Enabled: true, Models: []string{"deepseek-v4.1-flash"}},
				{UID: "cn-med", Realm: "cn", PoolScope: "media", Enabled: true, Models: []string{"hunyuan-image-alpha", "kling-video-v3"}},
				{UID: "intl-m", Realm: "intl", PoolScope: "media", Enabled: true, Models: []string{"gpt-6-sol", "hy-image-3.5"}},
			},
		},
	}
	p.ValidUntil = time.Now().Add(time.Minute).Unix()
	d := &deepEngine{}
	d.policy.Store(p)

	fetch := func(secret string) ([]string, string, string) {
		r := httptest.NewRequest("GET", "/v1/models", nil)
		r.Header.Set("Authorization", "Bearer "+secret)
		w := httptest.NewRecorder()
		d.catalog(w, r)
		if w.Code != 200 {
			t.Fatalf("secret=%s status=%d body=%s", secret, w.Code, w.Body.String())
		}
		var out struct {
			Data      []map[string]any `json:"data"`
			Realm     string           `json:"realm"`
			PoolScope string           `json:"pool_scope"`
		}
		if err := json.Unmarshal(w.Body.Bytes(), &out); err != nil {
			t.Fatalf("unmarshal: %v", err)
		}
		ids := make([]string, 0, len(out.Data))
		for _, m := range out.Data {
			ids = append(ids, chatString(m["id"]))
		}
		return ids, out.Realm, out.PoolScope
	}

	if ids, realm, scope := fetch("sk-def"); !slices.Equal(ids, []string{"deepseek-v4.1-flash"}) || realm != "cn" || scope != "" {
		t.Fatalf("default key got ids=%v realm=%q scope=%q", ids, realm, scope)
	}
	if ids, realm, scope := fetch("sk-med-cn"); !slices.Equal(ids, []string{"hunyuan-image-alpha", "kling-video-v3"}) || realm != "cn" || scope != "media" {
		t.Fatalf("media cn key got ids=%v realm=%q scope=%q", ids, realm, scope)
	}
	if ids, realm, scope := fetch("sk-med-intl"); !slices.Equal(ids, []string{"hy-image-3.5"}) || realm != "intl" || scope != "media" {
		t.Fatalf("media intl key got ids=%v realm=%q scope=%q", ids, realm, scope)
	}
	if ids, realm, scope := fetch("sk-all-cn"); !slices.Equal(ids, []string{"deepseek-v4.1-flash", "hunyuan-image-alpha", "kling-video-v3"}) || realm != "cn" || scope != "all" {
		t.Fatalf("all cn key got ids=%v realm=%q scope=%q", ids, realm, scope)
	}
}

func TestDeepMediaKeyBlocksChat(t *testing.T) {
	p := &deepPolicy{
		Default:  "cn",
		Features: map[string]bool{"chat": true, "image": true},
		Config: dispatch.Config{
			Keys: []dispatch.Key{
				{ID: "k-med", Enabled: true, Secret: "sk-med", Realm: "cn", PoolScope: "media"},
			},
			Accounts: []dispatch.Account{
				{UID: "cn-txt", Realm: "cn", PoolScope: "text", Enabled: true, Models: []string{"deepseek-v4.1-flash"}},
			},
		},
	}
	p.ValidUntil = time.Now().Add(time.Minute).Unix()
	d := &deepEngine{pool: dispatch.New()}
	d.policy.Store(p)
	g := &gateway{deep: d, hits: map[string]map[string]uint64{"rejected": {}}}

	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(`{"model":"deepseek-v4.1-flash","messages":[{"role":"user","content":"hi"}]}`))
	r.Header.Set("Authorization", "Bearer sk-med")
	r.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	g.deepRequest(w, r, "chat")
	if w.Code != http.StatusForbidden {
		t.Fatalf("expected 403 for media-only key calling chat, got %d body=%s", w.Code, w.Body.String())
	}
}
