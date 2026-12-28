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
	unlisted := false
	if len(supported) == 0 {
		unlisted = true
		for _, realm := range []string{"cn", "intl"} {
			model := routeModel(p, requested, realm)
			for _, a := range cfg.Accounts {
				if a.Realm != realm {
					continue
				}
				if routes, ok := p.RouteModels[a.UID]; ok {
					a.Models = routes["chat"]
				}
				if key.ServesUnlisted(a, model, requested) {
					supported[realm] = true
					break
				}
			}
		}
	}
	if auto {
		hasCN := false
		for _, a := range cfg.Accounts {
			if a.Enabled && a.Realm == "cn" {
				hasCN = true
				break
			}
		}
		if hasCN && isCNOnlyModel(routeLower(routeModel(p, requested, ""))) {
			return []string{"cn"}
		}
		if unlisted && supported[p.Default] {
			primary = p.Default
		} else {
			order := slices.Clone(p.RealmPriority)
			order = append(order, p.Default, "cn", "intl", "codearts", "raccoon")
			for _, realm := range order {
				if supported[realm] {
					primary = realm
					break
				}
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
	session, _ := requestSessionWithCarry(r, body)
	return session
}

// requestSessionWithCarry derives the affinity key. With the stable key on
// (the default, matching the Python gateway), the hash covers the first
// assistant reply as well as system + first user, so two conversations with
// the same opening diverge from turn two. carry is the old prefix-only key:
// the dispatcher uses it once to hand the turn-one binding to the new key.
func requestSessionWithCarry(r *http.Request, body map[string]any) (string, string) {
	for _, h := range []string{"X-Conversation-Id", "Conversation-Id", "X-Session-Id", "Session-Id"} {
		if s := strings.TrimSpace(r.Header.Get(h)); s != "" {
			return s, s
		}
	}
	meta, _ := body["metadata"].(map[string]any)
	for _, v := range []any{body["conversation_id"], body["session_id"], meta["conversation_id"], meta["session_id"], body["prompt_cache_key"]} {
		if s, ok := v.(string); ok && strings.TrimSpace(s) != "" {
			return strings.TrimSpace(s), strings.TrimSpace(s)
		}
	}
	switch routeLower(os.Getenv("WB_AFFINITY_BY_PREFIX")) {
	case "0", "false", "off", "no":
		return "", ""
	}
	stable := true
	switch routeLower(os.Getenv("WB_AFFINITY_STABLE_KEY")) {
	case "0", "false", "off", "no":
		stable = false
	}
	hashHead := func(head []any) string {
		data, err := json.Marshal([]any{body["system"], body["instructions"], head})
		if err != nil {
			return ""
		}
		sum := sha256.Sum256(data)
		return "pfx-" + hex.EncodeToString(sum[:])
	}
	// Hash through the first user turn; optionally also the first assistant
	// reply that follows it (and only that one, so later turns keep the key).
	for _, field := range []string{"messages", "input", "contents"} {
		if field == "input" {
			if rawText, ok := body[field].(string); ok && strings.TrimSpace(rawText) != "" {
				key := hashHead([]any{map[string]any{"role": "user", "content": rawText}})
				return key, key
			}
		}
		msgs, _ := body[field].([]any)
		for i, msg := range msgs {
			obj, _ := msg.(map[string]any)
			role := chatString(obj["role"])
			if role == "" && field == "input" && obj != nil && (obj["type"] == "message" || obj["content"] != nil) {
				role = "user"
			}
			if role != "user" {
				continue
			}
			baseEnd := i + 1
			end := baseEnd
			if stable && end < len(msgs) && chatString(chatMap(msgs[end])["role"]) == "assistant" {
				end++
			}
			key := hashHead(msgs[:end])
			if key == "" {
				return "", ""
			}
			baseKey := hashHead(msgs[:baseEnd])
			if baseKey == "" {
				return "", ""
			}
			return key, baseKey
		}
	}
	return "", ""
}

// conversationIDFor mirrors Python's conversation_id_for: a UUID-shaped id
// stable for (account, session) instead of one constant for the whole account.
func conversationIDFor(uid, session string) string {
	if session == "" {
		return ""
	}
	sum := sha256.Sum256([]byte(uid + "|" + session))
	h := []byte(hex.EncodeToString(sum[:])[:32])
	h[12] = '4'
	h[16] = 'a'
	s := string(h)
	return s[0:8] + "-" + s[8:12] + "-" + s[12:16] + "-" + s[16:20] + "-" + s[20:32]
}

// accountConversationID is the fallback id for requests without a session
// key. It is derived from the account uid, not drawn randomly per policy
// rebuild, so the upstream prompt cache does not drop every ~30 seconds.
func accountConversationID(uid string, hyphen bool) string {
	sum := sha256.Sum256([]byte("account|" + uid))
	h := []byte(hex.EncodeToString(sum[:])[:32])
	h[12] = '4'
	h[16] = 'a'
	s := string(h)
	if !hyphen {
		return s
	}
	return s[0:8] + "-" + s[8:12] + "-" + s[12:16] + "-" + s[16:20] + "-" + s[20:32]
}

func catalogAliases(p *deepPolicy, realm string) map[string]string {
	names := map[string]string{}
	if p.UnifiedModelsEnabled {
		for name, row := range p.UnifiedModels {
			if realm != "" {
				if row[realm] == "" {
					continue
				}
				target := routeModel(p, name, realm)
				if target == "" || strings.EqualFold(target, name) {
					continue
				}
				names[name] = target
			} else {
				for _, r := range []string{"cn", "intl", "codearts", "raccoon"} {
					if target := strings.TrimSpace(row[r]); target != "" && !strings.EqualFold(target, name) {
						names[name] = target
						break
					}
				}
			}
		}
	}
	for name := range p.Aliases {
		target := routeModel(p, name, realm)
		if target == "" || strings.EqualFold(target, name) {
			continue
		}
		names[name] = target
	}
	return names
}
