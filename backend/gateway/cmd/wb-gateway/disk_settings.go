package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"maps"
	"math"
	"net/netip"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"unicode/utf8"
)

var errDiskAuth = errors.New("invalid gateway authentication policy")

// diskSettings constructs the admission fields off to the side. Never publish a
// half-parsed policy, and never include settings values in a startup error.
func diskSettings(raw []byte, p *deepPolicy) error {
	raw = bytes.TrimPrefix(raw, []byte{0xef, 0xbb, 0xbf})
	var m diskFields
	if p == nil || !utf8.Valid(raw) || !unambiguousJSON(raw) || json.Unmarshal(raw, &m) != nil || m == nil {
		return errors.New("invalid gateway settings")
	}
	var disabled bool
	if !m.read("auth_disabled", &disabled) || disabled {
		return errDiskAuth
	}
	if !diskSupportedGuards(m) {
		return errors.New("unsupported gateway access restriction")
	}
	next := *p
	next.MaxPayloadMB = 0
	if !m.read("max_payload_mb", &next.MaxPayloadMB) || next.MaxPayloadMB < 0 || next.MaxPayloadMB > 256 {
		return errors.New("invalid gateway payload limit")
	}
	var ok bool
	if next.Keys, ok = diskAPIKeys(m); !ok {
		return errDiskAuth
	}
	if next.Deny, ok = diskBlacklist(m); !ok {
		return errors.New("invalid gateway IP policy")
	}
	if !diskConcurrency(m, &next) {
		return errors.New("invalid gateway concurrency policy")
	}
	if next.Default, ok = diskDefaultRealm(m, p); !ok {
		return errors.New("invalid gateway realm")
	}
	if next.Aliases, ok = diskAliases(m); !ok {
		return errors.New("invalid gateway model aliases")
	}
	next.AgentModels = diskAgentModels(m)
	next.ModelsOnlyAvailable = false
	if !m.read("models_only_available", &next.ModelsOnlyAvailable) {
		return errors.New("invalid gateway models_only_available flag")
	}
	filterByKey := true
	if !m.read("filter_models_by_key", &filterByKey) {
		return errors.New("invalid gateway filter_models_by_key flag")
	}
	next.FilterModelsByKey = &filterByKey
	next.ExposedModels = nil
	if rawExposed, exists := m["exposed_models"]; exists && string(rawExposed) != "null" {
		var exposed map[string][]string
		if json.Unmarshal(rawExposed, &exposed) != nil {
			return errors.New("invalid gateway exposed_models policy")
		}
		if len(exposed) > 0 {
			next.ExposedModels = make(map[string][]string, len(exposed))
			for r, items := range exposed {
				rk := strings.ToLower(strings.TrimSpace(r))
				if rk == "" {
					continue
				}
				var cleaned []string
				for _, item := range items {
					if v := strings.ToLower(strings.TrimSpace(item)); v != "" {
						cleaned = append(cleaned, v)
					}
				}
				if len(cleaned) > 0 {
					next.ExposedModels[rk] = cleaned
				}
			}
		}
	}
	if !diskRouting(m, &next) {
		return errors.New("invalid gateway routing policy")
	}
	if next.Prompt, next.ReplacePrompt, ok = diskPrompt(m); !ok || !loadGoOptions(m, &next) {
		return errors.New("invalid gateway prompt")
	}
	if next.Redact, ok = diskPromptRedact(m); !ok {
		return errors.New("invalid gateway prompt_redact policy")
	}
	if !m.read("strict_settlement", &next.StrictSettlement) {
		return errors.New("invalid gateway strict_settlement flag")
	}
	switch strings.ToLower(strings.TrimSpace(os.Getenv("WB_GATEWAY_STRICT_SETTLEMENT"))) {
	case "1", "yes", "true", "on":
		next.StrictSettlement = true
	case "0", "no", "false", "off":
		next.StrictSettlement = false
	}
	if next.Upstream, ok = diskUpstream(m); !ok {
		return errors.New("invalid gateway upstream timeouts")
	}
	var messages bool
	if !m.read("enable_anthropic_messages", &messages) {
		return errors.New("invalid gateway Messages flag")
	}
	switch strings.ToLower(strings.TrimSpace(os.Getenv("WB_ENABLE_ANTHROPIC_MESSAGES"))) {
	case "1", "yes", "true", "on":
		messages = true
	}
	next.Features = maps.Clone(p.Features)
	if next.Features == nil {
		next.Features = make(map[string]bool)
	}
	next.Features["messages"] = messages
	*p = next
	return nil
}

// Validate both legacy and scoped limits. The account loader applies reserves
// and the SQLite guard owns daily counters; neither is a per-key quota.
func diskSupportedGuards(m diskFields) bool {
	var limits diskFields
	if !m.read("limits", &limits) {
		return false
	}
	compact := strings.NewReplacer("_", "", "-", "", " ", "")
	for name := range m {
		switch name {
		case "launcher_key", "auth_disabled", "api_keys", "api_key_set", "api_key", "ip_blacklist", "account_max_concurrent", "chat_concurrency", "limits",
			"daily_token_limit", "daily_credit_limit", "model_daily_token_limit", "reserve_credits",
			"enable_anthropic_messages", "model_aliases_enabled", "model_aliases", "default_realm", "prompt", "upstream",
			"expiring_today_first", "prompt_redact", "strict_settlement", "identity_versions",
			"models_only_available", "filter_models_by_key", "exposed_models", "slow_mode",
			"routing", "proxy_health":
			continue
		}
		n := strings.ToLower(strings.TrimSpace(name))
		// Reject alternate spellings before an unrecognized key list or
		// revocation could be mistaken for an environment-only installation.
		switch compact.Replace(n) {
		case "apikey", "apikeys", "apikeyset", "launcherkey", "authdisabled":
			return false
		}
		if n != name {
			switch n {
			case "limits", "enable_anthropic_messages", "model_aliases_enabled", "model_aliases", "default_realm", "prompt", "account_max_concurrent", "chat_concurrency", "reserve_credits":
				return false
			}
		}
		if n == "acl" || n == "auth" || n == "keys" || strings.HasSuffix(n, "_permissions") ||
			strings.HasPrefix(n, "api_key") || strings.HasPrefix(n, "ip_") || strings.HasPrefix(n, "auth_") ||
			strings.HasPrefix(n, "allowed_") || strings.HasPrefix(n, "permissions") || strings.HasSuffix(n, "_limit") ||
			strings.HasSuffix(n, "_whitelist") || strings.HasSuffix(n, "_blacklist") || strings.HasSuffix(n, "_allowlist") ||
			strings.HasSuffix(n, "_denylist") {
			return false
		}
	}
	for name := range limits {
		switch name {
		case "daily_token_limit", "daily_credit_limit", "model_daily_token_limit", "reserve_credits", "expiring_window_days", "expiring_share_cap":
		default:
			return false
		}
	}
	for _, name := range []string{"daily_token_limit", "daily_credit_limit", "model_daily_token_limit", "reserve_credits"} {
		var scopes diskFields
		if raw, exists := m[name]; exists && !diskGuardValue(name, raw) {
			return false
		}
		if !limits.read(name, &scopes) {
			return false
		}
		for scope, raw := range scopes {
			if scope != "global" && scope != "cn" && scope != "intl" {
				return false
			}
			if string(raw) != "null" && !diskGuardValue(name, raw) {
				return false
			}
		}
	}
	return true
}

func diskGuardValue(name string, raw json.RawMessage) bool {
	if string(raw) == "null" {
		return false
	}
	if name == "reserve_credits" {
		var n float64
		return json.Unmarshal(raw, &n) == nil && n >= 0
	}
	var n int64
	return json.Unmarshal(raw, &n) == nil && n >= 0
}

func diskConcurrency(m diskFields, p *deepPolicy) bool {
	p.AccountLimit = 0
	if !m.read("account_max_concurrent", &p.AccountLimit) || p.AccountLimit < 0 || p.AccountLimit > 10 {
		return false
	}
	if _, present := m["chat_concurrency"]; !present {
		return diskInheritedConcurrency(p)
	}
	// Match the panel validator, including validation of any saved fields
	// that are inactive in this mode. Never fall back on malformed settings.
	var cfg diskFields
	if !m.read("chat_concurrency", &cfg) {
		return false
	}
	for name := range cfg {
		switch name {
		case "mode", "limit", "wait_seconds":
		default:
			return false
		}
	}
	var mode string
	limit := 32
	var seconds float64
	if !cfg.read("mode", &mode) || !cfg.read("limit", &limit) || limit < 1 || limit > 4096 ||
		!cfg.read("wait_seconds", &seconds) || seconds < 0 || seconds > 3600 {
		return false
	}
	switch mode {
	case "inherit":
		return diskInheritedConcurrency(p)
	case "auto":
		limit = max(32, len(p.Accounts))
	case "fixed":
		if cfg["limit"] == nil {
			return false
		}
	default:
		return false
	}
	if cfg["wait_seconds"] == nil {
		return false
	}
	p.Limit, p.WaitMS = limit, int(seconds*1000)
	return true
}

func diskInheritedConcurrency(p *deepPolicy) bool {
	p.Limit = 32
	switch v := strings.TrimSpace(strings.ToLower(os.Getenv("WB_MAX_CONCURRENT_CHAT"))); v {
	case "":
	case "auto", "pool", "dynamic":
		p.Limit = max(32, len(p.Accounts))
	default:
		n, err := strconv.Atoi(v)
		if err != nil || n <= 0 {
			return false
		}
		p.Limit = n
	}
	p.WaitMS = 30000
	if s := strings.TrimSpace(os.Getenv("WB_CHAT_SLOT_WAIT")); s != "" {
		seconds, err := strconv.ParseFloat(s, 64)
		ms := seconds * 1000
		if err != nil || math.IsNaN(ms) || ms < 0 || ms > float64(min(int64(math.MaxInt), int64(math.MaxInt64/1000000))) {
			return false
		}
		p.WaitMS = int(ms)
	}
	return true
}

func diskDefaultRealm(m diskFields, p *deepPolicy) (string, bool) {
	realm := strings.TrimSpace(os.Getenv("WB_PROXY_DEFAULT_REALM"))
	if realm == "" {
		realm = "intl"
	}
	if !m.read("default_realm", &realm) {
		return "", false
	}
	if p.AccountsDir != "" {
		file := filepath.Join(p.AccountsDir, "active_realm.json")
		if _, err := os.Lstat(file); !os.IsNotExist(err) {
			raw, ok := localRead(file)
			var state diskFields
			if !ok || !utf8.Valid(raw) || !unambiguousJSON(raw) || json.Unmarshal(raw, &state) != nil ||
				state["realm"] == nil || !state.read("realm", &realm) {
				return "", false
			}
		}
	}
	realm = strings.ToLower(strings.TrimSpace(realm))
	return realm, diskRealm(realm)
}

func diskBlacklist(m diskFields) ([]string, bool) {
	var entries, out []string
	if !m.read("ip_blacklist", &entries) || len(entries) > 512 {
		return nil, false
	}
	seen := map[string]bool{}
	for _, entry := range entries {
		s := strings.TrimSpace(entry)
		if prefix, err := netip.ParsePrefix(s); err == nil {
			s = prefix.Masked().String()
		} else {
			addr, err := netip.ParseAddr(s)
			if err != nil || addr.Zone() != "" {
				return nil, false
			}
			s = addr.String()
		}
		if !seen[s] {
			seen[s] = true
			out = append(out, s)
		}
	}
	return out, true
}
