package main

import (
	"encoding/json"
	"math"
	"os"
	"path"
	"strconv"
	"strings"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

// Missing fields take their historical defaults. Explicit nulls and coercions
// must never turn an invalid restriction into an unrestricted zero value.
type diskFields map[string]json.RawMessage

func (m diskFields) read(name string, dest any) bool {
	b, present := m[name]
	return !present || string(b) != "null" && json.Unmarshal(b, dest) == nil
}

func diskRealm(s string) bool {
	switch s {
	case "cn", "intl", "codearts", "raccoon":
		return true
	}
	return false
}

func diskRestrictions(raw json.RawMessage, models bool) ([]string, bool) {
	if len(raw) == 0 {
		return nil, true
	}
	var values []string
	if raw[0] == '"' {
		var s string
		if json.Unmarshal(raw, &s) != nil {
			return nil, false
		}
		values = strings.FieldsFunc(s, func(r rune) bool { return r == ',' || r == ';' || r == '\n' })
		if len(values) == 0 {
			return nil, false
		}
	} else if json.Unmarshal(raw, &values) != nil || values == nil {
		return nil, false
	}
	seen := make(map[string]bool)
	var out []string
	for _, value := range values {
		v := strings.TrimSpace(value)
		if v == "" || strings.ContainsRune(v, 0) {
			return nil, false
		}
		if models {
			v = strings.ToLower(v)
			// Mirror dispatch.allows' conversion of fnmatch classes and escapes.
			pattern := strings.ReplaceAll(v, "\\", "\\\\")
			pattern = strings.ReplaceAll(pattern, "[^", "[\\^")
			pattern = strings.ReplaceAll(pattern, "[!", "[^")
			if _, err := path.Match(pattern, ""); err != nil {
				return nil, false
			}
		} else if len(v) > 128 {
			return nil, false
		}
		if !seen[v] {
			seen[v] = true
			out = append(out, v)
		}
	}
	return out, models || len(out) <= 200
}

func diskKey(row diskFields) (dispatch.Key, bool) {
	k := dispatch.Key{Enabled: true}
	// Allow metadata written by wb_settings, but no unimplemented permissions.
	for name := range row {
		switch name {
		case "id", "name", "key", "realm", "pool_scope", "models", "accounts", "concurrency_limit", "max_concurrency",
			"daily_token_limit", "credit_limit", "enabled", "created_at", "deleted_at":
		default:
			return k, false
		}
	}
	var deleted string
	var legacy int
	var tokens int64
	var credit float64
	if !row.read("id", &k.ID) || !row.read("key", &k.Secret) || !row.read("realm", &k.Realm) ||
		!row.read("pool_scope", &k.PoolScope) ||
		!row.read("enabled", &k.Enabled) || !row.read("deleted_at", &deleted) ||
		!row.read("concurrency_limit", &k.Limit) || !row.read("max_concurrency", &legacy) ||
		!row.read("daily_token_limit", &tokens) || !row.read("credit_limit", &credit) {
		return k, false
	}
	k.Secret = strings.TrimSpace(k.Secret)
	k.Realm = strings.ToLower(strings.TrimSpace(k.Realm))
	k.PoolScope = strings.ToLower(strings.TrimSpace(k.PoolScope))
	if k.PoolScope != "" && k.PoolScope != "media" && k.PoolScope != "all" {
		return k, false
	}
	if k.PoolScope == "media" && k.Realm != "" && k.Realm != "cn" && k.Realm != "intl" {
		return k, false
	}
	if k.ID == "" || strings.TrimSpace(k.ID) != k.ID || strings.ContainsAny(k.ID+k.Secret, "\x00\r\n") ||
		(k.Realm != "" && !diskRealm(k.Realm)) || k.Limit < 0 || legacy < 0 ||
		(k.Limit > 0 && legacy > 0 && legacy != k.Limit) || tokens < 0 || tokens > math.MaxInt64/1000000 || credit < 0 {
		return k, false
	}
	if deleted != "" {
		k.Enabled = false
	} else if k.Secret == "" {
		return k, false
	}
	if k.Limit == 0 {
		k.Limit = legacy
	}
	k.DailyTokens = tokens * 1000000
	k.DailyCredit, _ = strconv.ParseFloat(strconv.FormatFloat(credit, 'f', 2, 64), 64)
	if credit > 0 && k.DailyCredit == 0 {
		return k, false
	}
	var ok bool
	if k.Models, ok = diskRestrictions(row["models"], true); !ok {
		return k, false
	}
	k.Accounts, ok = diskRestrictions(row["accounts"], false)
	return k, ok
}

func diskAPIKeys(m diskFields) ([]dispatch.Key, bool) {
	var rows []diskFields
	if _, present := m["api_keys"]; !present {
		// A managed legacy key has the same precedence as a configured
		// list. A malformed or incomplete legacy record is never permission
		// to fall back to a launcher key.
		id, secret := "launcher", ""
		if m["api_key_set"] != nil || m["api_key"] != nil {
			var set bool
			if !m.read("api_key_set", &set) || !set || !m.read("api_key", &secret) {
				return nil, false
			}
			id = "legacy"
		} else {
			if !m.read("launcher_key", &secret) {
				return nil, false
			}
			if override := os.Getenv("API_KEY"); override != "" {
				secret = override
			}
		}
		if strings.ContainsAny(secret, "\x00\r\n") {
			return nil, false
		}
		secret = strings.TrimSpace(secret)
		if secret == "" {
			return nil, false
		}
		return []dispatch.Key{{ID: id, Secret: secret, Enabled: true}}, true
	}
	if !m.read("api_keys", &rows) {
		return nil, false
	}
	ids, secrets := map[string]bool{}, map[string]bool{}
	var keys []dispatch.Key
	for _, r := range rows {
		k, ok := diskKey(r)
		if !ok || ids[k.ID] || k.Secret != "" && secrets[k.Secret] {
			return nil, false
		}
		ids[k.ID] = true
		secrets[k.Secret] = true
		if k.Enabled {
			keys = append(keys, k)
		}
	}
	// An empty list explicitly revokes every key. Never fall back to API_KEY.
	return keys, true
}
