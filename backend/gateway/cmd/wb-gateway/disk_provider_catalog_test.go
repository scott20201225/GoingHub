package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"testing"
	"time"
)

func TestDiskProviderCatalogReplacesSeeds(t *testing.T) {
	dir, cfg := diskProviderFixture(t)
	saveAuthority(t, filepath.Join(dir, "codearts", "provider-catalog.json"), map[string]any{
		"version": 1, "updated_at": 1,
		"accounts": map[string]any{
			"ca": map[string]any{
				"fetched_at": 1,
				"models": []any{
					"deepseek-v4.1-flash-1017", "GLM-5.2", "deepseek-v4.1-flash-1017",
					"bad*model", "bad model",
				},
			},
		},
	})
	saveAuthority(t, filepath.Join(dir, "raccoon", "provider-catalog.json"), map[string]any{
		"version": 1, "updated_at": 1,
		"accounts": map[string]any{
			"rc": map[string]any{
				"fetched_at": 1, "models": []any{
					"raccoon-090dd3", "sn-deepseek-v4-1-flash-1214",
				},
			},
		},
	})
	_, rows := diskProviderPolicy(t, dir, cfg)
	ca := rows["ca"]
	if !slices.Equal(ca.Models, []string{"deepseek-v4.1-flash-1017", "GLM-5.2"}) {
		t.Fatalf("CodeArts catalog not used: %#v", ca.Models)
	}
	rc := rows["rc"]
	if !slices.Equal(rc.Models, []string{"raccoon-090dd3", "sn-deepseek-v4-1-flash-1214"}) {
		t.Fatalf("Raccoon catalog not used: %#v", rc.Models)
	}

	// Existing state denials and disabled models still apply to catalog IDs.
	saveAuthority(t, filepath.Join(dir, "codearts", "state.json"), []any{map[string]any{
		"name": "ca", "disabled_models": []string{"GLM-5.2"},
		"model_unusable": map[string]any{"deepseek-v4.1-flash-1017": []any{"denied", time.Now().Unix()}},
	}})
	_, rows = diskProviderPolicy(t, dir, cfg)
	if len(rows["ca"].Models) != 0 {
		t.Fatalf("disabled catalog model published: %#v", rows["ca"].Models)
	}
}

func TestDiskProviderCatalogFallbackAndRevision(t *testing.T) {
	dir, cfg := diskProviderFixture(t)
	before, err := diskRevision(dir)
	if err != nil {
		t.Fatal(err)
	}
	saveAuthority(t, filepath.Join(dir, "codearts", "provider-catalog.json"), map[string]any{
		"version": 1, "accounts": map[string]any{
			"ca": map[string]any{"models": []any{"deepseek-v4.1-flash-1017"}},
		},
	})
	after, err := diskRevision(dir)
	if err != nil {
		t.Fatal(err)
	}
	if before == after {
		t.Fatal("catalog change did not change disk revision")
	}
	_, rows := diskProviderPolicy(t, dir, cfg)
	if !slices.Equal(rows["ca"].Models, []string{"deepseek-v4.1-flash-1017"}) {
		t.Fatalf("catalog not loaded: %#v", rows["ca"].Models)
	}

	// Corrupt or future-version catalog falls back to the old seed policy.
	writeRaw := func(p string, raw string) {
		t.Helper()
		if err := os.WriteFile(p, []byte(raw), 0600); err != nil {
			t.Fatal(err)
		}
	}
	writeRaw(filepath.Join(dir, "codearts", "provider-catalog.json"), "{")
	writeRaw(filepath.Join(dir, "raccoon", "provider-catalog.json"), `{"version":2,"accounts":{"rc":{"models":["sn-x"]}}}`)
	_, rows = diskProviderPolicy(t, dir, cfg)
	if !slices.Contains(rows["ca"].Models, "GLM-5.2") || slices.Contains(rows["ca"].Models, "deepseek-v4.1-flash-1017") {
		t.Fatalf("corrupt CodeArts catalog did not fall back: %#v", rows["ca"].Models)
	}
	if !slices.Contains(rows["rc"].Models, "sn-?*") || slices.Contains(rows["rc"].Models, "sn-x") {
		t.Fatalf("unsupported Raccoon catalog did not fall back: %#v", rows["rc"].Models)
	}
}

func TestCodeArtsSelectedCatalogIncludesGLMFlash(t *testing.T) {
	dir, cfg := diskProviderFixture(t)
	cfg["default_realm"] = "codearts"
	cfg["agent_models"] = []string{"deepseek-v4.1-flash-1017", "kimi-k3.1-pro", "glm-5.3", "glm-5.3-flash"}
	cfg["api_keys"] = []any{map[string]any{
		"id": "ca-key", "key": "ca-secret", "realm": "codearts", "enabled": true,
	}}
	saveAuthority(t, filepath.Join(dir, "codearts", "provider-catalog.json"), map[string]any{
		"version": 1, "updated_at": 1,
		"accounts": map[string]any{
			"ca": map[string]any{
				"fetched_at": 1,
				"models": []any{
					"deepseek-v4.1-flash-1017", "kimi-k3.1-pro", "glm-5.3", "glm-5.3-flash",
				},
			},
		},
		"metadata": map[string]any{
			"glm-5.3-flash": map[string]any{
				"name": "glm-5.3-flash", "supportsToolCall": true,
				"supportsReasoning": true, "onlyReasoning": true,
				"reasoning": map[string]any{
					"supportedEfforts": []string{"low", "high", "max"}, "canDisableThinking": false,
				},
			},
		},
	})
	p, _ := diskProviderPolicy(t, dir, cfg)
	d := &deepEngine{}
	d.policy.Store(p)
	r := httptest.NewRequest("GET", "/v1/models", nil)
	r.Header.Set("Authorization", "Bearer ca-secret")
	w := httptest.NewRecorder()
	d.catalog(w, r)
	if w.Code != http.StatusOK {
		t.Fatalf("catalog status=%d body=%s", w.Code, w.Body.String())
	}
	var payload struct {
		Data []map[string]any `json:"data"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &payload); err != nil || len(payload.Data) != 4 {
		t.Fatalf("catalog entries=%d err=%v body=%s", len(payload.Data), err, w.Body.String())
	}
	found := false
	for _, item := range payload.Data {
		if item["id"] != "glm-5.3-flash" {
			continue
		}
		found = true
		if item["reasoning_can_disable"] != false || item["always_reasoning"] != true {
			t.Fatalf("glm-5.3-flash reasoning metadata mismatch: %#v", item)
		}
	}
	if !found {
		t.Fatalf("glm-5.3-flash missing from catalog: %s", w.Body.String())
	}
}
