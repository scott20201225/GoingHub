package main

import (
	"encoding/json"
	"slices"
	"strings"
	"unicode/utf8"
)

type routingPolicy struct {
	UnifiedModelsEnabled  bool                         `json:"unified_models_enabled"`
	UnifiedModels         map[string]map[string]string `json:"unified_models"`
	AutoRoute             bool                         `json:"auto_route_enabled"`
	RealmPriority         []string                     `json:"realm_priority"`
	RealmFallbackChain    string                       `json:"realm_fallback_chain"`
	RealmFallbackEnabled  bool                         `json:"realm_fallback_enabled"`
	RealmFallbackKeyRealm string                       `json:"realm_fallback_key_realm"`
	RemainingPriority     bool                         `json:"remaining_priority_enabled"`
	ExpiringTodayFirst    bool                         `json:"expiring_today_first"`
}

func diskRouting(m diskFields, p *deepPolicy) bool {
	var q routingPolicy
	if !m.read("unified_models_enabled", &q.UnifiedModelsEnabled) ||
		!m.read("auto_route_enabled", &q.AutoRoute) ||
		!m.read("realm_fallback_enabled", &q.RealmFallbackEnabled) ||
		!m.read("realm_fallback_chain", &q.RealmFallbackChain) ||
		!m.read("realm_fallback_key_realm", &q.RealmFallbackKeyRealm) ||
		!m.read("remaining_priority_enabled", &q.RemainingPriority) ||
		!m.read("expiring_today_first", &q.ExpiringTodayFirst) {
		return false
	}
	if !m.read("realm_priority", &q.RealmPriority) {
		var order string
		if !m.read("realm_priority", &order) {
			return false
		}
		q.RealmPriority = strings.FieldsFunc(order, func(r rune) bool { return strings.ContainsRune(",>， ", r) })
	}
	for i, r := range q.RealmPriority {
		q.RealmPriority[i] = routeLower(r)
		if !diskRealm(q.RealmPriority[i]) {
			return false
		}
	}
	if q.UnifiedModelsEnabled {
		var raw map[string]json.RawMessage
		if !m.read("unified_models", &raw) || len(raw) > 200 {
			return false
		}
		q.UnifiedModels = make(map[string]map[string]string)
		for name, data := range raw {
			name = strings.ToLower(strings.TrimSpace(name))
			var row map[string]json.RawMessage
			if name == "" || utf8.RuneCountInString(name) > 200 || json.Unmarshal(data, &row) != nil {
				continue
			}
			clean := map[string]string{}
			for r, b := range row {
				var target string
				r = routeLower(r)
				if !diskRealm(r) || json.Unmarshal(b, &target) != nil {
					continue
				}
				target = strings.TrimSpace(target)
				if target != "" && utf8.RuneCountInString(target) <= 200 {
					clean[r] = target
				}
			}
			if len(clean) > 0 {
				q.UnifiedModels[name] = clean
			}
		}
	}
	p.routingPolicy = q
	diskSchedule(m, p)
	p.KeyFallback = nil
	if slices.Contains([]string{"preference", "prefer", "1", "true"}, routeLower(q.RealmFallbackKeyRealm)) {
		p.KeyFallback = q.fallbacks()
	}
	return true
}

func (q routingPolicy) fallbacks() map[string][]string {
	result := map[string][]string{}
	if utf8.RuneCountInString(q.RealmFallbackChain) <= 200 {
		for _, edge := range strings.Split(strings.ReplaceAll(q.RealmFallbackChain, "，", ","), ",") {
			a, b, _ := strings.Cut(edge, ">")
			a, b = routeLower(a), routeLower(b)
			if a != b && diskRealm(a) && diskRealm(b) && !slices.Contains(result[a], b) {
				result[a] = append(result[a], b)
			}
		}
	}
	if q.RealmFallbackEnabled && !slices.Contains(result["intl"], "cn") {
		result["intl"] = append(result["intl"], "cn")
	}
	return result
}
