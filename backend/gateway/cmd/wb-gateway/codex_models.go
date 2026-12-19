package main

import (
	"encoding/json"
	"net/http"
	"strconv"
	"strings"
)

var codexEffortDescs = map[string]string{
	"none":    "Disable extended reasoning.",
	"minimal": "Minimal reasoning for fastest responses.",
	"low":     "Light reasoning for simple tasks.",
	"medium":  "Balanced reasoning depth.",
	"high":    "Deep reasoning for complex problems.",
	"xhigh":   "Maximum reasoning depth for the hardest tasks.",
	"max":     "Maximum reasoning depth.",
}

var codexUniversalEfforts = map[string]bool{
	"none": true, "minimal": true, "low": true, "medium": true, "high": true, "xhigh": true,
}

var codexMediaModes = map[string]bool{
	"image_generation": true, "video_generation": true,
	"audio_transcription": true, "text_to_speech": true, "embeddings": true,
}

func parseCodexSemver(raw string) (int, int, int, bool) {
	s := strings.TrimSpace(raw)
	s = strings.TrimPrefix(strings.TrimPrefix(s, "v"), "V")
	if i := strings.IndexAny(s, "-+"); i >= 0 {
		s = s[:i]
	}
	parts := strings.Split(s, ".")
	if len(parts) < 2 {
		return 0, 0, 0, false
	}
	maj, err := strconv.Atoi(parts[0])
	if err != nil || maj < 0 {
		return 0, 0, 0, false
	}
	min, err := strconv.Atoi(parts[1])
	if err != nil || min < 0 {
		return 0, 0, 0, false
	}
	pat := 0
	if len(parts) >= 3 && parts[2] != "" {
		pat, err = strconv.Atoi(parts[2])
		if err != nil || pat < 0 {
			return 0, 0, 0, false
		}
	}
	return maj, min, pat, true
}

func codexAllowsCustomEfforts(clientVersion string) bool {
	maj, min, _, ok := parseCodexSemver(clientVersion)
	if !ok {
		return false
	}
	return maj > 0 || min >= 138
}

func isCodexMediaModel(entry map[string]any) bool {
	for _, k := range []string{"mode", "type"} {
		if m := strings.ToLower(strings.TrimSpace(chatString(entry[k]))); codexMediaModes[m] {
			return true
		}
	}
	if caps := chatMap(entry["capabilities"]); caps != nil {
		chatCap, _ := caps["chat"].(bool)
		if !chatCap {
			for _, flag := range []string{"image_generation", "video_generation", "audio_transcription", "text_to_speech"} {
				if v, _ := caps[flag].(bool); v {
					return true
				}
			}
		}
	}
	return false
}

func codexInputModalities(entry map[string]any) []string {
	if raw, ok := entry["input_modalities"].([]any); ok {
		for _, item := range raw {
			if strings.EqualFold(strings.TrimSpace(chatString(item)), "image") {
				return []string{"text", "image"}
			}
		}
	} else if raw, ok := entry["input_modalities"].([]string); ok {
		for _, item := range raw {
			if strings.EqualFold(strings.TrimSpace(item), "image") {
				return []string{"text", "image"}
			}
		}
	}
	for _, k := range []string{"supports_vision", "supports_images", "vision", "multimodal"} {
		if v, _ := entry[k].(bool); v {
			return []string{"text", "image"}
		}
	}
	return []string{"text"}
}

func codexStringSlice(v any) []string {
	switch a := v.(type) {
	case []string:
		return a
	case []any:
		out := make([]string, 0, len(a))
		for _, x := range a {
			if s, ok := x.(string); ok {
				out = append(out, s)
			}
		}
		return out
	default:
		return nil
	}
}

func codexPositiveInt(v any) int {
	switch n := v.(type) {
	case int:
		if n > 0 {
			return n
		}
	case int64:
		if n > 0 {
			return int(n)
		}
	case float64:
		if n > 0 {
			return int(n)
		}
	case json.Number:
		if i, err := n.Int64(); err == nil && i > 0 {
			return int(i)
		}
	}
	return 0
}

func codexModelList(entries []map[string]any, clientVersion string) []map[string]any {
	allowCustom := codexAllowsCustomEfforts(clientVersion)
	out := make([]map[string]any, 0, len(entries))
	for _, item := range entries {
		if item == nil || isCodexMediaModel(item) {
			continue
		}
		slug := strings.TrimSpace(chatString(item["id"]))
		if slug == "" {
			continue
		}
		display := strings.TrimSpace(chatString(item["name"]))
		if display == "" {
			display = slug
		}
		rawEfforts := codexStringSlice(item["reasoning_efforts"])
		if len(rawEfforts) == 0 {
			if fixed := strings.TrimSpace(chatString(item["reasoning_fixed_effort"])); fixed != "" {
				rawEfforts = []string{fixed}
			}
		}
		levels := make([]map[string]string, 0, len(rawEfforts))
		seen := map[string]bool{}
		for _, raw := range rawEfforts {
			lvl := strings.ToLower(strings.TrimSpace(raw))
			if lvl == "" {
				continue
			}
			if !allowCustom {
				if lvl == "off" || lvl == "disabled" {
					lvl = "none"
				}
				if !codexUniversalEfforts[lvl] {
					continue
				}
			}
			if seen[lvl] {
				continue
			}
			seen[lvl] = true
			desc := codexEffortDescs[lvl]
			if desc == "" {
				desc = "Reasoning effort level: " + lvl + "."
			}
			levels = append(levels, map[string]string{"effort": lvl, "description": desc})
		}
		entry := map[string]any{
			"slug":                         slug,
			"display_name":                 display,
			"supported_reasoning_levels":   levels,
			"shell_type":                   "shell_command",
			"visibility":                   "list",
			"supported_in_api":             true,
			"priority":                     len(out),
			"support_verbosity":            false,
			"truncation_policy":            map[string]any{"mode": "tokens", "limit": 10000},
			"experimental_supported_tools": []any{},
			"input_modalities":             codexInputModalities(item),
			"base_instructions":            "Help the user with their coding tasks.",
			"supports_reasoning_summaries": false,
			"supports_parallel_tool_calls": false,
		}
		for _, dk := range []string{"description_en", "description", "description_zh"} {
			if d := strings.TrimSpace(chatString(item[dk])); d != "" {
				entry["description"] = d
				break
			}
		}
		defaultLvl := ""
		for _, lk := range []string{"default_reasoning_effort", "reasoning_default_effort", "reasoning_fixed_effort"} {
			if d := strings.ToLower(strings.TrimSpace(chatString(item[lk]))); d != "" {
				defaultLvl = d
				break
			}
		}
		if defaultLvl != "" && !allowCustom && (defaultLvl == "off" || defaultLvl == "disabled") {
			defaultLvl = "none"
		}
		if defaultLvl != "" && seen[defaultLvl] {
			entry["default_reasoning_level"] = defaultLvl
		}
		if ctx := codexPositiveInt(item["context_length"]); ctx > 0 {
			entry["context_window"] = ctx
		}
		out = append(out, entry)
	}
	return out
}

func (d *deepEngine) codexCatalog(w http.ResponseWriter, r *http.Request) {
	data, _, _, status, errMsg := d.buildCatalog(r)
	if status != 200 {
		nativeError(streamWriter{w}, "chat", status, false, errMsg)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(map[string]any{
		"models": codexModelList(data, r.URL.Query().Get("client_version")),
	})
}
