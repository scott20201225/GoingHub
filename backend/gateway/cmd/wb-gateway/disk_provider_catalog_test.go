package main

import (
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
