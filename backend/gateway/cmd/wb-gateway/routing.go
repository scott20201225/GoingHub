package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"os"
	"slices"
	"strings"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func routeModel(p *deepPolicy, requested, realm string) string {
	name := strings.TrimSpace(requested)
	if alias := p.Aliases[strings.ToLower(name)]; alias != "" {
		name = alias
	}
	if !p.UnifiedModelsEnabled || realm == "" {
		return name
	}
	realm = routeLower(realm)
	if target := p.UnifiedModels[strings.ToLower(name)][realm]; target != "" {
		return target
	}
	// Reverse a concrete ID only when every matching row agrees.
	found := ""
	for _, row := range p.UnifiedModels {
		target := row[realm]
		if target == name {
			return name
		}
		if target == "" {
			continue
		}
		for other, value := range row {
			if other != realm && strings.EqualFold(value, name) {
				if found != "" && found != target {
					return name
				}
				found = target
			}
		}
	}
	if found != "" {
		return found
	}
	return name
}

// routeUnifiedName returns the client-facing unified name when the unified
// table changed the request's model (forward name or reverse cross-exit id).
// Mirrors Python's handler._wb_unified_name so usage rows carry the marker the
// dashboard renders as「对外名 xxx」. Operator aliases alone are not unified
// hits.
func routeUnifiedName(p *deepPolicy, requested, realm, model string) string {
	if !p.UnifiedModelsEnabled || strings.TrimSpace(realm) == "" || model == "" {
		return ""
	}
	name := strings.TrimSpace(requested)
	if alias := p.Aliases[strings.ToLower(name)]; alias != "" {
		name = alias
	}
	if name == "" || name == model {
		return ""
	}
	return name
}

func routeCandidates(p *deepPolicy, cfg dispatch.Config, secret, requested, explicitRealm string) []string {
	key, valid := dispatch.RouteKey(cfg, secret)
	primary := p.Default
	if valid && key.Realm != "" {
		primary = key.Realm
		if len(cfg.KeyFallback[primary]) == 0 || strings.TrimSpace(explicitRealm) != "" {
			return []string{primary}
		}
	} else if explicit := routeLower(explicitRealm); explicit != "" {
		return []string{explicit}
	}
	auto := goOption("AUTO_ROUTE", p.AutoRoute) && key.Realm == ""
	if !auto && p.RealmFallbackChain == "" && !p.RealmFallbackEnabled {
		return []string{primary}
	}
	supported := map[string]bool{}
	for _, realm := range []string{"cn", "intl", "codearts", "raccoon"} {
		model := routeModel(p, requested, realm)
		for _, a := range cfg.Accounts {
			if a.Realm != realm {
				continue
			}
			if routes, ok := p.RouteModels[a.UID]; ok {
				a.Models = routes["chat"]
			}
			if key.Serves(a, model, requested) {
				supported[realm] = true
				break
			}
		}
	}
	if auto {
		if isCNOnlyModel(routeLower(routeModel(p, requested, ""))) {
			return []string{"cn"}
		}
		order := slices.Clone(p.RealmPriority)
		order = append(order, p.Default, "cn", "intl", "codearts", "raccoon")
		for _, realm := range order {
			if supported[realm] {
				primary = realm
				break
			}
		}
	}
	out := []string{primary}
	for _, r := range p.fallbacks()[primary] {
		if supported[r] {
			out = append(out, r)
		}
	}
	return out
}

func requestSession(r *http.Request, body map[string]any) string {
	for _, h := range []string{"X-Conversation-Id", "Conversation-Id", "X-Session-Id", "Session-Id"} {
		if s := strings.TrimSpace(r.Header.Get(h)); s != "" {
			return s
		}
	}
	meta, _ := body["metadata"].(map[string]any)
	for _, v := range []any{body["conversation_id"], body["session_id"], meta["conversation_id"], meta["session_id"], body["prompt_cache_key"]} {
		if s, ok := v.(string); ok && strings.TrimSpace(s) != "" {
			return strings.TrimSpace(s)
		}
	}
	switch routeLower(os.Getenv("WB_AFFINITY_BY_PREFIX")) {
	case "0", "false", "off", "no":
		return ""
	}
	// Hash through the first user turn so subsequent messages preserve affinity.
	for _, field := range []string{"messages", "input", "contents"} {
		msgs, _ := body[field].([]any)
		for i, msg := range msgs {
			obj, _ := msg.(map[string]any)
			if obj["role"] != "user" {
				continue
			}
			data, err := json.Marshal([]any{body["system"], body["instructions"], msgs[:i+1]})
			if err != nil {
				return ""
			}
			sum := sha256.Sum256(data)
			return "pfx-" + hex.EncodeToString(sum[:])
		}
	}
	return ""
}

func catalogAliases(p *deepPolicy, realm string) map[string]string {
	names := map[string]string{}
	if p.UnifiedModelsEnabled {
		for name, row := range p.UnifiedModels {
			if row[realm] != "" {
				names[name] = routeModel(p, name, realm)
			}
		}
	}
	for name := range p.Aliases {
		names[name] = routeModel(p, name, realm)
	}
	return names
}
