package main

import "strings"

// Bundled defaults from wb_catalog.STATIC_{CN,INTL}_MODELS. No discovery,
// account data or runtime settings are consulted by the protocol converter.
type protocolDefaults struct {
	maxOutput             int
	level, pinned, levels string
	mandatory             bool
}

func protocolModelDefaults(model string) protocolDefaults {
	switch model {
	case "default-1.2", "default-model":
		return protocolDefaults{24000, "", "", "", false}
	case "balanced-model", "deepseek-v3-2-volc", "fast-model", "glm-4.6v", "kimi-k2-thinking", "kimi-k2.5", "kimi-k2.6", "kimi-k2.7", "kimi-k3":
		return protocolDefaults{32000, "", "medium", "", false}
	case "primary-model":
		return protocolDefaults{72000, "", "high", "", false}
	case "deepseek-v4.1-flash", "deepseek-v4.1-flash-sg":
		return protocolDefaults{128000, "high", "", "low high max", false}
	case "glm-5.3-flash", "kimi-k2.8-preview":
		return protocolDefaults{32000, "high", "", "low high max", false}
	case "gpt-5.6-luna", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-6-astra":
		return protocolDefaults{128000, "high", "", "low medium high xhigh max", false}
	case "hy4-preview", "hy4-preview-dev", "hy4-preview-f", "hy4-preview-x":
		return protocolDefaults{64000, "high", "", "high", true}
	case "glm-5.3", "glm-5.4":
		return protocolDefaults{48000, "high", "", "low high max", false}
	case "minimax-m3.1-flash":
		return protocolDefaults{128000, "max", "", "low medium high xhigh max", true}
	case "kimi-k3.1-pro", "kimi-k3.1-pro-highspeed":
		return protocolDefaults{32000, "high", "", "low high max", true}
	case "gpt-6-luna", "gpt-6-sol", "gpt-6.1-sol", "grok-4.7":
		return protocolDefaults{128000, "high", "", "low medium high xhigh", false}
	case "gemini-3.8-flash":
		return protocolDefaults{65536, "medium", "", "low medium high", false}
	case "hy3-x":
		return protocolDefaults{64000, "high", "", "low high", true}
	case "glm-5.0-turbo", "glm-5.1", "minimax-m2.5", "minimax-m2.7":
		return protocolDefaults{48000, "", "medium", "", false}
	case "glm-5v-turbo":
		return protocolDefaults{64000, "", "medium", "", false}
	case "glm-5.2":
		return protocolDefaults{48000, "high", "", "high xhigh", false}
	case "kimi-k3-1":
		return protocolDefaults{32000, "high", "", "low high xhigh", false}
	case "minimax-m3":
		return protocolDefaults{128000, "", "medium", "", false}
	case "deepseek-v3-1", "deepseek-v3-1-lkeap", "deepseek-v3-1-volc", "glm-4.6":
		return protocolDefaults{32000, "", "", "", false}
	case "deepseek-v4-flash", "deepseek-v4-pro":
		return protocolDefaults{50000, "high", "", "high xhigh", false}
	case "deepseek-r1-0528-lkeap", "deepseek-v3-0324-lkeap":
		return protocolDefaults{16000, "", "", "", false}
	case "deepseek-r1-0528", "deepseek-v3-0324", "default-1.1", "hunyuan-chat", "kimi-k2-instruct-taiji":
		return protocolDefaults{8192, "", "", "", false}
	case "hunyuan-2.0-instruct":
		return protocolDefaults{16000, "", "medium", "", false}
	}
	return protocolDefaults{}
}

func protocolEffort(out protocolObject, model string) string {
	model = strings.ToLower(model)
	spec := protocolModelDefaults(model)
	if out["max_tokens"] == nil && spec.maxOutput > 0 {
		out["max_tokens"] = spec.maxOutput
	}
	key := "reasoning_effort"
	if out["reasoningEffort"] != nil {
		key = "reasoningEffort"
	}
	level := strings.TrimSpace(strings.ToLower(chatString(out[key])))
	off := level == "off" || level == "none" || level == "disabled" || level == "disable"
	// The effort alias table is an operator opt-in. In standalone mode,
	// retain published levels and map others to the catalog default.
	if level != "" {
		switch {
		case off && !spec.mandatory:
			level = "none"
		case spec.pinned != "":
			level = spec.pinned
		case spec.levels != "" && !strings.Contains(" "+spec.levels+" ", " "+level+" "):
			level = spec.level
		}
		out[key] = level
	}
	disabled := chatMap(out["thinking"])["type"] == "disabled"
	if disabled {
		if spec.mandatory {
			delete(out, "thinking")
			if level == "" || off {
				level = spec.level
				if level != "" {
					out[key] = level
				}
			}
			disabled = false
		} else if level != "" && !off {
			level = "none"
			out[key] = "none"
		}
	} else if level == "none" && chatMap(out["thinking"])["type"] == "enabled" {
		out["thinking"] = protocolObject{"type": "disabled"}
		disabled = true
	}
	if model == "glm-5.1" {
		if disabled {
			delete(out, "thinking")
		}
		if level == "" || off {
			out[key] = "medium"
		}
		return "medium"
	}
	if strings.HasPrefix(model, "deepseek") && !disabled && level != "none" {
		if out["thinking"] == nil {
			out["thinking"] = protocolObject{"type": "enabled"}
		}
		if level == "" {
			level = spec.level
			if level == "" {
				level = "high"
			}
			out[key] = level
		}
	}
	if spec.pinned != "" {
		return spec.pinned
	}
	if disabled {
		return "none"
	}
	if level != "" {
		return level
	}
	return spec.level
}
