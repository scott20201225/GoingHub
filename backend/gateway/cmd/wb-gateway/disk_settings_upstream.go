package main

import (
	"encoding/json"
	"math"
	"strings"
)

const (
	defaultHeaderTimeoutSeconds = 120
	defaultIdleTimeoutSeconds   = 300
	defaultBodyTimeoutSeconds   = 300
	maxUpstreamTimeoutSeconds   = 86400
)

// deepUpstreamTimeouts mirrors backend/wb_settings.py's UPSTREAM_DEFAULTS,
// body_timeout_seconds(), and stream_idle_timeout() so Go autonomous and
// managed-deep paths enforce the same upstream budgets as Python.
type deepUpstreamTimeouts struct {
	HeaderSeconds     float64        `json:"header_timeout_seconds,omitempty"`
	IdleSeconds       float64        `json:"idle_timeout_seconds,omitempty"`
	BodySeconds       float64        `json:"body_timeout_seconds,omitempty"`
	BodyExplicit      bool           `json:"body_timeout_explicit,omitempty"`
	BodyByEffort      map[string]int `json:"body_timeout_by_effort,omitempty"`
	BodyByModel       map[string]int `json:"body_timeout_by_model,omitempty"`
	BodyByModelEffort map[string]int `json:"body_timeout_by_model_effort,omitempty"`
	InferenceDirect   bool           `json:"inference_direct,omitempty"`
}

func defaultUpstreamTimeouts() deepUpstreamTimeouts {
	return deepUpstreamTimeouts{
		HeaderSeconds: defaultHeaderTimeoutSeconds,
		IdleSeconds:   defaultIdleTimeoutSeconds,
		BodySeconds:   defaultBodyTimeoutSeconds,
	}
}

func diskUpstream(m diskFields) (deepUpstreamTimeouts, bool) {
	out := defaultUpstreamTimeouts()
	raw, present := m["upstream"]
	if !present || string(raw) == "null" {
		return out, true
	}
	var cfg diskFields
	if json.Unmarshal(raw, &cfg) != nil || cfg == nil {
		return deepUpstreamTimeouts{}, false
	}
	if sec, ok := parseTimeoutSeconds(cfg["header_timeout_seconds"]); ok {
		out.HeaderSeconds = sec
	}
	if sec, ok := parseTimeoutSeconds(cfg["idle_timeout_seconds"]); ok {
		out.IdleSeconds = sec
	}
	if sec, ok := parseTimeoutSeconds(cfg["body_timeout_seconds"]); ok {
		out.BodySeconds = sec
		out.BodyExplicit = true
	}
	out.BodyByEffort = cleanTimeoutMap(cfg["body_timeout_by_effort"])
	out.BodyByModel = cleanTimeoutMap(cfg["body_timeout_by_model"])
	out.BodyByModelEffort = cleanTimeoutMap(cfg["body_timeout_by_model_effort"])
	if rawDirect, hasDirect := cfg["inference_direct"]; hasDirect && string(rawDirect) != "null" {
		if json.Unmarshal(rawDirect, &out.InferenceDirect) != nil {
			return deepUpstreamTimeouts{}, false
		}
	}
	return out, true
}

func parseTimeoutSeconds(raw json.RawMessage) (float64, bool) {
	if len(raw) == 0 || string(raw) == "null" {
		return 0, false
	}
	var sec float64
	if json.Unmarshal(raw, &sec) != nil || math.IsNaN(sec) || math.IsInf(sec, 0) || sec <= 0 || sec > maxUpstreamTimeoutSeconds {
		return 0, false
	}
	return sec, true
}

func cleanTimeoutMap(raw json.RawMessage) map[string]int {
	if len(raw) == 0 || string(raw) == "null" {
		return nil
	}
	var src map[string]json.RawMessage
	if json.Unmarshal(raw, &src) != nil || len(src) == 0 {
		return nil
	}
	out := make(map[string]int, len(src))
	for k, v := range src {
		name := strings.TrimSpace(k)
		if name == "" {
			continue
		}
		var n int
		if json.Unmarshal(v, &n) != nil || n < 1 || n > maxUpstreamTimeoutSeconds {
			continue
		}
		out[name] = n
	}
	if len(out) == 0 {
		return nil
	}
	return out
}

func secondsToMS(sec, fallback float64) int {
	if math.IsNaN(sec) || math.IsInf(sec, 0) || sec <= 0 || sec > maxUpstreamTimeoutSeconds {
		sec = fallback
	}
	ms := int(math.Round(sec * 1000))
	if ms < 1 {
		return 1
	}
	if ms > maxUpstreamTimeoutSeconds*1000 {
		return maxUpstreamTimeoutSeconds * 1000
	}
	return ms
}

func (u deepUpstreamTimeouts) headerMS() int {
	return secondsToMS(u.HeaderSeconds, defaultHeaderTimeoutSeconds)
}

func (u deepUpstreamTimeouts) bodyMS(model, effort string) int {
	m := strings.TrimSpace(model)
	e := strings.ToLower(strings.TrimSpace(effort))
	variants := []string{m}
	low := strings.ToLower(m)
	for _, suffix := range []string{"-sg", "-cn"} {
		if strings.HasSuffix(low, suffix) {
			variants = append(variants, m[:len(m)-len(suffix)])
		}
	}
	if e != "" && len(u.BodyByModelEffort) > 0 {
		for _, name := range variants {
			target := strings.ToLower(name)
			for key, value := range u.BodyByModelEffort {
				km, ke, ok := strings.Cut(key, "|")
				if !ok || value < 1 || value > maxUpstreamTimeoutSeconds {
					continue
				}
				if strings.ToLower(strings.TrimSpace(km)) == target && strings.ToLower(strings.TrimSpace(ke)) == e {
					return value * 1000
				}
			}
		}
	}
	if len(u.BodyByModel) > 0 {
		for _, name := range variants {
			target := strings.ToLower(name)
			for key, value := range u.BodyByModel {
				if value < 1 || value > maxUpstreamTimeoutSeconds {
					continue
				}
				if strings.ToLower(strings.TrimSpace(key)) == target {
					return value * 1000
				}
			}
		}
	}
	if e != "" && len(u.BodyByEffort) > 0 {
		for key, value := range u.BodyByEffort {
			if value < 1 || value > maxUpstreamTimeoutSeconds {
				continue
			}
			if strings.ToLower(strings.TrimSpace(key)) == e {
				return value * 1000
			}
		}
	}
	return secondsToMS(u.BodySeconds, defaultBodyTimeoutSeconds)
}

func (u deepUpstreamTimeouts) idleMS(model, effort string) int {
	hasOverrides := len(u.BodyByEffort) > 0 || len(u.BodyByModel) > 0 || len(u.BodyByModelEffort) > 0
	if hasOverrides || (u.BodyExplicit && u.BodySeconds > 0 && u.BodySeconds != defaultBodyTimeoutSeconds) {
		return u.bodyMS(model, effort)
	}
	return secondsToMS(u.IdleSeconds, defaultIdleTimeoutSeconds)
}
