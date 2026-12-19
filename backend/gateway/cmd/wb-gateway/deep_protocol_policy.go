package main

import (
	"math"
	"strings"
)

// Affinity, cache and scheduling hints are local. Never synthesize an upstream
// user from a session, safety identifier, or routing hint.
func protocolHints(route string, body, out protocolObject) error {
	for _, k := range []string{"session_id", "conversation_id", "safety_identifier", "user", "prompt_cache_key"} {
		if v := body[k]; v != nil {
			if _, ok := v.(string); !ok {
				return errProtocolInput
			}
		}
	}
	if v := body["metadata"]; v != nil && chatMap(v) == nil {
		return errProtocolInput
	}
	switch body["service_tier"] {
	case nil, "auto", "default":
	case "standard_only":
		if route != "messages" {
			return errProtocolField
		}
	default:
		return errProtocolField
	}
	switch route {
	case "chat":
		if v := body["modalities"]; v != nil {
			a := chatList(v)
			if len(a) != 1 || a[0] != "text" {
				return errProtocolField
			}
		}
		if v := body["reasoning"]; v != nil {
			r := chatMap(v)
			if r == nil || !protocolKeys(r, "effort summary generate_summary exclude max_tokens") {
				return errProtocolField
			}
			if r["effort"] != nil && body["reasoning_effort"] == nil && body["reasoningEffort"] == nil {
				out["reasoning_effort"] = r["effort"]
			}
		}
		if v := body["enable_thinking"]; v != nil {
			enabled, ok := v.(bool)
			if !ok {
				return errProtocolInput
			}
			if body["thinking"] == nil {
				kind := "disabled"
				if enabled {
					kind = "enabled"
				}
				out["thinking"] = protocolObject{"type": kind}
			}
		}
	case "responses":
		if v := body["background"]; v != nil && v != false {
			return errProtocolField
		}
		if v := body["enable_thinking"]; v != nil {
			enabled, ok := v.(bool)
			if !ok {
				return errProtocolInput
			}
			if body["thinking"] == nil && out["thinking"] == nil {
				kind := "disabled"
				if enabled {
					kind = "enabled"
				}
				out["thinking"] = protocolObject{"type": kind}
			}
		}
		// max_tool_calls limits hosted tool invocations. Only client-executed
		// definitions pass protocolTools, so the hosted count is always zero.
		if v := body["max_tool_calls"]; v != nil {
			n, ok := protocolNumber(v)
			if !ok || n < 1 || n != math.Trunc(n) || n > math.MaxInt32 {
				return errProtocolInput
			}
		}
	case "messages":
		if v := body["speed"]; v != nil {
			if _, ok := v.(string); !ok {
				return errProtocolField
			}
		}
		if v := body["cache_control"]; v != nil {
			m := chatMap(v)
			if !protocolKeys(m, "type ttl") || m["type"] != "ephemeral" || (m["ttl"] != nil && m["ttl"] != "5m" && m["ttl"] != "1h") {
				return errProtocolField
			}
		}
		if v := body["context_management"]; v != nil {
			m := chatMap(v)
			edits, ok := m["edits"].([]any)
			if !ok || !protocolKeys(m, "edits") {
				return errProtocolField
			}
			for _, item := range edits {
				if chatMap(item) == nil {
					return errProtocolField
				}
			}
		}
		if v := chatMap(body["metadata"])["user_id"]; v != nil {
			if _, ok := v.(string); !ok {
				return errProtocolInput
			}
		}
		// Anthropic Messages API (effort beta): top-level effort mirrors the
		// chat route's reasoning.effort. Newer Claude Code sends both
		// thinking: {"type":"adaptive"} and top-level effort together, so do
		// not reject when thinking is also present.
		if v := body["effort"]; v != nil {
			s, ok := v.(string)
			if !ok || strings.TrimSpace(s) == "" {
				return errProtocolInput
			}
			if out["reasoning_effort"] == nil {
				out["reasoning_effort"] = strings.ToLower(strings.TrimSpace(s))
			}
		}
	}
	return nil
}

func protocolPolicyEffort(out protocolObject, model string, p *deepPolicy, body protocolObject) {
	model = strings.ToLower(model)
	key := "reasoning_effort"
	if out["reasoningEffort"] != nil {
		key = "reasoningEffort"
	}
	level := strings.ToLower(strings.TrimSpace(chatString(out[key])))
	// A leading ! marks a forced rule. Plain values fill an omitted effort.
	rule, force := strings.CutPrefix(strings.ToLower(strings.TrimSpace(p.ModelEfforts[model])), "!")
	if rule != "" && (force || level == "" && body["thinking"] == nil && body["enable_thinking"] == nil) {
		delete(out, "reasoningEffort")
		delete(out, "thinking")
		out["reasoning_effort"] = rule
		if rule == "none" && !protocolModelDefaults(model).mandatory {
			out["thinking"] = protocolObject{"type": "disabled"}
		}
		return
	}
	if level == "" {
		return
	}
	spec := protocolModelDefaults(model)
	for _, published := range strings.Fields(spec.levels) {
		if published == level {
			return
		}
	}
	if alias := strings.TrimSpace(p.EffortAliases[level]); alias != "" && level != spec.pinned {
		out[key] = alias
	}
}
