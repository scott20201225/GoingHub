package main

import (
	"encoding/json"
	"path/filepath"
	"strings"
	"unicode/utf8"
)

const diskProviderCatalogFile = "provider-catalog.json"

type diskProviderCatalog struct {
	Version  int                                   `json:"version"`
	Accounts map[string]diskProviderCatalogAccount `json:"accounts"`
}

type diskProviderCatalogAccount struct {
	FetchedAt int64    `json:"fetched_at"`
	Models    []string `json:"models"`
}

func diskProviderCatalogUID(raw string) bool {
	return len(raw) > 0 && len(raw) <= 128 && strings.TrimSpace(raw) == raw &&
		diskProviderText(raw) && !strings.ContainsAny(raw, " \t\r\n")
}

func diskProviderCatalogModel(raw string) bool {
	return len(raw) > 0 && len(raw) <= 128 && strings.TrimSpace(raw) == raw &&
		diskProviderText(raw) && !strings.ContainsAny(raw, " \t\r\n*?[]")
}

// readProviderCatalogModels reads the per-account discovery catalog written by
// Python.  Missing, corrupt or empty catalogs return nil so callers fall back
// to their existing seed list and fail closed on invalid entries.
func readProviderCatalogModels(dir string) map[string][]string {
	raw, ok := localRead(filepath.Join(dir, diskProviderCatalogFile))
	if !ok || len(raw) > 1<<20 || !utf8.Valid(raw) || !unambiguousJSON(raw) {
		return nil
	}
	var doc diskProviderCatalog
	if json.Unmarshal(raw, &doc) != nil || doc.Version != 1 || len(doc.Accounts) == 0 {
		return nil
	}
	out := make(map[string][]string, len(doc.Accounts))
	for uid, row := range doc.Accounts {
		if !diskProviderCatalogUID(uid) || len(row.Models) == 0 {
			continue
		}
		seen := make(map[string]bool, len(row.Models))
		models := make([]string, 0, min(len(row.Models), 512))
		for _, model := range row.Models {
			if !diskProviderCatalogModel(model) {
				continue
			}
			key := strings.ToLower(model)
			if seen[key] {
				continue
			}
			seen[key] = true
			models = append(models, model)
			if len(models) == 512 {
				break
			}
		}
		if len(models) > 0 {
			out[uid] = models
		}
	}
	if len(out) == 0 {
		return nil
	}
	return out
}
