package main

import (
	"encoding/json"
	"os"
	"strings"
)

func goOption(name string, enabled bool) bool {
	if v, ok := os.LookupEnv("WB_GO_" + name); ok {
		return v == "1"
	}
	return enabled
}

func loadGoOptions(m diskFields, p *deepPolicy) bool {
	var prompt diskFields
	var mode string
	var aliases, auto bool
	if !m.read("prompt", &prompt) || !prompt.read("mode", &mode) || !m.read("effort_aliases_enabled", &aliases) ||
		!m.read("go_auto_route", &auto) || !m.read("go_auto_trim", &p.AutoTrim) || !m.read("go_context_guard", &p.ContextGuard) || !m.read("go_retry_transient", &p.RetryTransient) {
		return false
	}
	p.AppendPrompt = strings.EqualFold(strings.TrimSpace(mode), "append")
	p.AutoRoute = goOption("AUTO_ROUTE", auto || p.AutoRoute)
	p.RetryTransient = goOption("RETRY_TRANSIENT", p.RetryTransient)
	p.EffortAliases = nil
	var efforts diskFields
	var customAliases map[string]string
	if (aliases && !m.read("effort_aliases", &customAliases)) || !m.read("model_reasoning_efforts", &efforts) {
		return false
	}
	if aliases {
		p.EffortAliases = map[string]string{"xhigh": "max", "ultra": "max"}
		for k, v := range customAliases {
			if lk := strings.ToLower(strings.TrimSpace(k)); lk != "" && strings.TrimSpace(v) != "" {
				p.EffortAliases[lk] = strings.ToLower(strings.TrimSpace(v))
			}
		}
	}
	p.ModelEfforts = make(map[string]string, len(efforts))
	for model, raw := range efforts {
		var rule struct {
			Effort   string
			Override bool
		}
		if json.Unmarshal(raw, &rule.Effort) != nil {
			if json.Unmarshal(raw, &rule) != nil {
				return false
			}
			if rule.Override {
				rule.Effort = "!" + rule.Effort
			}
		}
		p.ModelEfforts[model] = rule.Effort
	}
	return true
}
