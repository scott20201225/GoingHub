package main

import (
	"encoding/json"
	"time"
	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

type dailyGuard struct {
	tokens, model, credits int64
}

func (p *deepPolicy) localLimits(raw []byte) error {
	var s struct {
		Storage string                                `json:"usage_storage"`
		Beijing bool                                  `json:"stats_tz_beijing"`
		Limits  map[string]map[string]json.RawMessage `json:"limits"`
	}
	// Ignore unrelated settings such as fractional reserve credit values.
	var top map[string]json.RawMessage
	if json.Unmarshal(raw, &top) != nil || json.Unmarshal(raw, &s) != nil {
		return errDiskPolicy
	}
	if s.Storage != "" && s.Storage != "sqlite" {
		return errDiskPolicy
	}
	if s.Beijing {
		p.zone = time.FixedZone("UTC+8", 8*3600)
	}
	for _, realm := range []string{"intl", "cn"} {
		var g dailyGuard
		for name, dest := range map[string]*int64{"daily_token_limit": &g.tokens, "daily_credit_limit": &g.credits, "model_daily_token_limit": &g.model} {
			scopes := s.Limits[name]
			for _, value := range []json.RawMessage{scopes[realm], scopes["global"], top[name]} {
				if len(value) == 0 || string(value) == "null" {
					continue
				}
				if json.Unmarshal(value, dest) != nil || *dest < 0 {
					return errDiskPolicy
				}
				break
			}
		}
		if g != (dailyGuard{}) {
			if p.daily == nil {
				p.daily = map[string]dailyGuard{}
			}
			p.daily[realm] = g
		}
	}
	return nil
}
func (p *deepPolicy) dayStart(now time.Time) int64 {
	if p.Since != 0 {
		return p.Since
	}
	if p.zone != nil {
		now = now.In(p.zone)
	}
	return time.Date(now.Year(), now.Month(), now.Day(), 0, 0, 0, 0, now.Location()).Unix()
}

func (d *deepEngine) dailyAllowed(p *deepPolicy, accounts []dispatch.Account, model string) ([]dispatch.Account, error) {
	if len(p.daily) == 0 {
		return accounts, nil
	}
	usage, err := d.store.DailyAccounts(p.dayStart(time.Now()), model)
	if err != nil {
		return nil, err
	}
	out := make([]dispatch.Account, 0, len(accounts))
	for _, a := range accounts {
		guard := p.daily[a.Realm]
		u := usage[a.UID]
		free := isFreeModelPolicyRealm(p, model, a.Realm)
		if guard.tokens > 0 && u.Tokens >= guard.tokens || !free && guard.credits > 0 && u.Credit >= float64(guard.credits) || guard.model > 0 && u.ModelTokens >= guard.model {
			continue
		}
		out = append(out, a)
	}
	return out, nil
}
