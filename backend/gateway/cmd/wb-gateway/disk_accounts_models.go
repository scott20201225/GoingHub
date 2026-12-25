package main

import (
	"encoding/json"
	"slices"
	"sort"
	"strings"
)

// Offline chat IDs from wb_catalog.py, excluding the virtual presets and
// default-* entries filtered by wb_classic_catalog. Never use wildcard access.
var diskChatModels = map[string][]string{
	"cn": {
		"hy3-x",
		"hy4std",
		"hy4flash",
		"hy4flash-free",
		"hy4free",
		"hy4ctrl",
		"hy4-preview",
		"hy4-preview-dev",
		"hy4-preview-f",
		"hy4-preview-x",
		"minimax-m4",
		"minimax-m3.1-flash",
		"minimax-m3",
		"minimax-m2.7",
		"minimax-m2.5",
		"glm-5.4",
		"glm-5.3",
		"glm-5.3-flash",
		"glm-5.2",
		"glm-5.1",
		"glm-5.0-turbo",
		"glm-5v-turbo",
		"glm-4.6v",
		"glm-4.6",
		"kimi-k3.1-pro",
		"kimi-k3-1",
		"kimi-k2.8-preview",
		"kimi-k2.7",
		"kimi-k2.6",
		"kimi-k2.5",
		"kimi-k2-thinking",
		"kimi-k2-instruct-taiji",
		"deepseek-v4.1-flash",
		"deepseek-v4-flash",
		"deepseek-v4-pro",
		"deepseek-v3-2-volc",
		"deepseek-v3-1-volc",
		"deepseek-v3-1-lkeap",
		"deepseek-v3-1",
		"deepseek-v3-0324-lkeap",
		"deepseek-r1-0528-lkeap",
		"deepseek-r1-0528",
		"deepseek-v3-0324",
		"space-bunny",
		"step-5",
		"mimo-v2.6-pro",
		"hunyuan-2.0-instruct",
		"hunyuan-chat",
	},
	"intl": {
		"hy4std",
		"hy4flash",
		"hy4flash-free",
		"hy4-preview",
		"hy4-preview-f",
		"deepseek-v4.1-flash",
		"deepseek-v4.1-flash-sg",
		"glm-5.4",
		"glm-5.3-flash",
		"glm-5.3",
		"gpt-6.2-astra",
		"gpt-6-astra",
		"gpt-6.2-sol",
		"gpt-6.1-sol",
		"gpt-6-sol",
		"gpt-6.1-terra",
		"gpt-6-luna",
		"gpt-5.6-sol",
		"gpt-5.6-terra",
		"gpt-5.6-luna",
		"minimax-m4",
		"minimax-m3.1-flash",
		"kimi-k3.1-pro",
		"kimi-k3.1-pro-highspeed",
		"kimi-k3",
		"grok-4.7",
		"gemini-3.8-flash",
		"gemini-4-hydrogen",
		"gemini-4-argon",
		"step-5",
	},
}

func isDiskChatModel(id string, tags []string, hasMediaSpec bool) bool {
	if id == "" || len(id) > 128 || strings.ContainsAny(id, " \t\r\n") || hasMediaSpec {
		return false
	}
	switch id {
	case "lite", "wb-lite", "default-model", "fast-model", "balanced-model", "primary-model", "deep-model", "quick-answer", "auto":
		return false
	case "hy-image-3.5", "kling-video-v3":
		return false
	}
	for _, prefix := range []string{"codewise-", "completion-", "default-"} {
		if strings.HasPrefix(id, prefix) {
			return false
		}
	}
	for _, suffix := range []string{"-image-alpha", "-image-alpha-edit", "-taco-completion"} {
		if strings.HasSuffix(id, suffix) {
			return false
		}
	}
	for _, tag := range tags {
		switch strings.ToLower(strings.TrimSpace(tag)) {
		case "text-to-image", "image-to-image", "text-to-video", "image-to-video", "text-to-speech", "speech-to-text":
			return false
		}
	}
	return true
}

type diskCatalogItem struct {
	ID              string   `json:"id"`
	Tags            []string `json:"tags"`
	VideoGeneration any      `json:"videoGeneration"`
	ImageGeneration any      `json:"imageGeneration"`
	IsDefault       bool     `json:"isDefault"`
}

// diskConfirmedFreeModels mirrors wb_accounts.CONFIRMED_FREE_MODEL_IDS: models
// the gateway keeps available even when the live agents[].models list does not
// name them (the upstream answers them, it just does not list them as picker
// defaults).
var diskConfirmedFreeModels = map[string]bool{"hy4flash-free": true, "hy4free": true}

type diskProductCatalog struct {
	Agents any               `json:"agents"`
	Models []diskCatalogItem `json:"models"`
	Data   struct {
		Agents any               `json:"agents"`
		Models []diskCatalogItem `json:"models"`
	} `json:"data"`
}

func diskCatalogModelLists(agents any) (cli, other [][]string) {
	add := func(name string, entry any) {
		obj := chatMap(entry)
		if obj == nil {
			return
		}
		rows := chatList(obj["models"])
		if len(rows) == 0 {
			return
		}
		if _, ok := rows[0].(string); !ok {
			return
		}
		ids := make([]string, 0, len(rows))
		for _, row := range rows {
			if text, ok := row.(string); ok {
				if text = strings.TrimSpace(text); text != "" {
					ids = append(ids, text)
				}
			}
		}
		if len(ids) == 0 {
			return
		}
		if strings.EqualFold(strings.TrimSpace(name), "cli") {
			cli = append(cli, ids)
		} else {
			other = append(other, ids)
		}
	}
	switch value := agents.(type) {
	case []any:
		for _, entry := range value {
			obj := chatMap(entry)
			if obj == nil {
				continue
			}
			add(chatString(obj["name"]), obj)
		}
	case map[string]any:
		names := make([]string, 0, len(value))
		for name := range value {
			names = append(names, name)
		}
		sort.Strings(names)
		for _, name := range names {
			add(name, value[name])
		}
	}
	return cli, other
}

// diskActiveAgentModels mirrors wb_classic_catalog.parse_remote_catalog: the
// picker's live membership is the longest agents[].models list, preferring an
// agent named "cli". The models[] array is metadata only and may keep legacy
// entries that are no longer advertised upstream.
func diskActiveAgentModels(roots ...any) []string {
	var cli, other [][]string
	for _, root := range roots {
		c, o := diskCatalogModelLists(root)
		cli = append(cli, c...)
		other = append(other, o...)
	}
	pool := cli
	if len(pool) == 0 {
		pool = other
	}
	var best []string
	for _, ids := range pool {
		if len(ids) > len(best) {
			best = ids
		}
	}
	return best
}

// diskRealmChatModels returns the realm's chat catalog. When the cached
// upstream product-config carries an agents[].models list, that list is the
// live source of truth and legacy static-only IDs are not re-added. The
// bundled snapshot is only the fallback when no live membership is available.
func diskRealmChatModels(dir, realm string) []string {
	static := slices.Clone(diskChatModels[realm])
	raw, err := diskMediaFile(diskMediaDir(dir, "WB_PROXY_CATALOG_DIR", "catalog"), "product-config-"+realm+".json")
	if err != nil || len(raw) == 0 {
		return static
	}
	var doc diskProductCatalog
	if json.Unmarshal(raw, &doc) != nil {
		return static
	}
	models := doc.Data.Models
	if models == nil {
		models = doc.Models
	}
	meta := make(map[string]diskCatalogItem, len(models))
	for _, item := range models {
		if id := strings.ToLower(strings.TrimSpace(item.ID)); id != "" {
			if _, exists := meta[id]; !exists {
				meta[id] = item
			}
		}
	}
	if active := diskActiveAgentModels(doc.Agents, doc.Data.Agents); len(active) > 0 {
		out := make([]string, 0, len(active))
		seen := make(map[string]bool, len(active))
		for _, id := range active {
			id = strings.TrimSpace(id)
			key := strings.ToLower(id)
			if id == "" || seen[key] {
				continue
			}
			item, ok := meta[key]
			tags := []string(nil)
			hasMedia := false
			if ok {
				tags = item.Tags
				hasMedia = item.VideoGeneration != nil || item.ImageGeneration != nil
			}
			if !isDiskChatModel(id, tags, hasMedia) {
				continue
			}
			seen[key] = true
			out = append(out, id)
		}
		// A few live models (hy4flash-free / hy4flash) appear in the models[]
		// metadata as current defaults or confirmed-free entries but not in
		// agents[].models. They are still live, so keep them alongside the
		// active membership instead of dropping them like legacy ids.
		for _, id := range static {
			key := strings.ToLower(strings.TrimSpace(id))
			if id == "" || seen[key] {
				continue
			}
			item, ok := meta[key]
			if !ok {
				continue
			}
			if !item.IsDefault && !diskConfirmedFreeModels[key] {
				continue
			}
			hasMedia := item.VideoGeneration != nil || item.ImageGeneration != nil
			if !isDiskChatModel(id, item.Tags, hasMedia) {
				continue
			}
			seen[key] = true
			out = append(out, id)
		}
		if len(out) > 0 {
			return out
		}
	}
	// Legacy cache without agents membership keeps the old merge behavior.
	out := static
	seen := make(map[string]bool, len(out))
	for _, id := range out {
		seen[strings.ToLower(id)] = true
	}
	for _, item := range models {
		id := strings.TrimSpace(item.ID)
		hasMedia := item.VideoGeneration != nil || item.ImageGeneration != nil
		if !isDiskChatModel(id, item.Tags, hasMedia) {
			continue
		}
		key := strings.ToLower(id)
		if !seen[key] {
			seen[key] = true
			out = append(out, id)
		}
	}
	return out
}

func diskAgentModels(m diskFields) []string {
	raw, ok := m["agent_models"]
	if !ok || len(raw) == 0 || string(raw) == "null" {
		return nil
	}
	var rows []any
	if json.Unmarshal(raw, &rows) != nil {
		return nil
	}
	out := make([]string, 0, len(rows))
	seen := make(map[string]bool, len(rows))
	for _, row := range rows {
		text, ok := row.(string)
		if !ok {
			continue
		}
		text = strings.TrimSpace(text)
		if text == "" || seen[text] {
			continue
		}
		seen[text] = true
		out = append(out, text)
		if len(out) >= 200 {
			break
		}
	}
	return out
}
