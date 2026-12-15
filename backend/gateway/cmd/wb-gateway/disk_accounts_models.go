package main

import (
	"encoding/json"
	"slices"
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

// diskRealmChatModels returns the realm's bundled chat catalog merged with any
// new chat models advertised by the cached upstream product-config JSON.
func diskRealmChatModels(dir, realm string) []string {
	out := slices.Clone(diskChatModels[realm])
	seen := make(map[string]bool, len(out))
	for _, id := range out {
		seen[strings.ToLower(id)] = true
	}
	raw, err := diskMediaFile(diskMediaDir(dir, "WB_PROXY_CATALOG_DIR", "catalog"), "product-config-"+realm+".json")
	if err != nil || len(raw) == 0 {
		return out
	}
	type catalogItem struct {
		ID              string   `json:"id"`
		Tags            []string `json:"tags"`
		VideoGeneration any      `json:"videoGeneration"`
		ImageGeneration any      `json:"imageGeneration"`
	}
	var doc struct {
		Data   struct{ Models []catalogItem } `json:"data"`
		Models []catalogItem                  `json:"models"`
	}
	if json.Unmarshal(raw, &doc) != nil {
		return out
	}
	models := doc.Data.Models
	if models == nil {
		models = doc.Models
	}
	for _, m := range models {
		id := strings.TrimSpace(m.ID)
		hasMedia := m.VideoGeneration != nil || m.ImageGeneration != nil
		if !isDiskChatModel(id, m.Tags, hasMedia) {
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
