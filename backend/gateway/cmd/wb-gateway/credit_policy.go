package main

import (
	"encoding/json"
	"fmt"
	"log"
	"strconv"
	"strings"
	"sync/atomic"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

// Keep the original reserve checks for installations that haven't opted in.
type creditRules struct {
	NewSession float64 `json:"new_session"`
	Precheck   bool    `json:"precheck"`
	Fallback   float64 `json:"fallback"`
	StaleHours int     `json:"stale_hours"`
}
type creditScopes map[string]*creditRules

func (s creditScopes) valid() bool {
	for name, r := range s {
		if name != "cn" && name != "intl" && name != "global" {
			return false
		}
		if r == nil {
			if name == "global" {
				return false
			}
			continue
		}
		if r.NewSession < 0 || r.NewSession > 1e8 || r.Fallback < 0 || r.Fallback > 1e8 || r.StaleHours < 0 || r.StaleHours > 8760 {
			return false
		}
	}
	return true
}
func (s creditScopes) resolve(realm string) *creditRules {
	r := s[realm]
	if r == nil {
		r = s["global"]
	}
	if r == nil || (!r.Precheck && r.NewSession == 0 && r.StaleHours == 0) {
		return nil
	}
	return r
}

func (o *diskAccountOptions) reserve(info diskAccountDetails, realm string) float64 {
	if info.ReserveCreditsOverride != nil {
		return *info.ReserveCreditsOverride
	}
	scopes := o.Limits["reserve_credits"]
	if n := scopes[realm]; n != nil {
		return *n
	}
	if n := scopes["global"]; n != nil {
		return *n
	}
	return o.Reserve
}

// Match the bundled catalogue and let an explicit local price supersede it.
// Never infer a free model from a user-controlled name or suffix.
func creditFreeModels(dir, realm string) []string {
	free := map[string]bool{"hy4-preview-f": realm == "cn", "hy4flash-free": true, "hy4free": true}
	raw, err := diskMediaFile(diskMediaDir(dir, "WB_PROXY_CATALOG_DIR", "catalog"), "product-config-"+realm+".json")
	if err != nil {
		return nil
	}
	if len(raw) > 0 {
		type item struct {
			ID      string
			Credits any
		}
		var doc struct {
			Data   struct{ Models []item }
			Models []item
		}
		if json.Unmarshal(raw, &doc) != nil {
			return nil
		}
		models := doc.Data.Models
		if models == nil {
			models = doc.Models
		}
		for _, m := range models {
			if m.ID == "" || m.Credits == nil {
				continue
			}
			v, _ := m.Credits.(string)
			if m.Credits == "" {
				continue
			}
			switch strings.ToLower(strings.TrimSpace(v)) {
			case "x0.00", "x0", "0", "0.00":
				free[m.ID] = true
			default:
				free[m.ID] = false
			}
		}
	}
	var ids []string
	for id, ok := range free {
		if ok {
			ids = append(ids, id)
		}
	}
	return ids
}

func (o *diskAccountOptions) accountGuard(info diskAccountDetails, realm string, free []string) *dispatch.CreditGuard {
	r := o.Guards.resolve(realm)
	if r == nil {
		return nil
	}
	g := &dispatch.CreditGuard{NewSession: r.NewSession, Precheck: r.Precheck, StaleHours: r.StaleHours, Reserve: o.reserve(info, realm), FreeModels: free}
	g.Remain = diskMediaNumber(info.Credits)
	var snapshot struct {
		Remain, Updated json.RawMessage
		At              json.RawMessage `json:"updated_at"`
	}
	if json.Unmarshal(info.Credits, &snapshot) == nil {
		g.Remain = diskMediaNumber(snapshot.Remain)
		stamp := snapshot.At
		if len(stamp) == 0 {
			stamp = snapshot.Updated
		}
		if at := diskMediaNumber(stamp); at != nil && *at > 0 {
			g.Updated = *at
			if g.Updated > 1e11 {
				g.Updated /= 1000
			}
		}
	}
	return g
}

// A settings reload must not restore funds already charged since a persisted
// balance snapshot. Managed snapshots already reflect the Python observer.
func (d *deepEngine) loadCreditSpend(p *deepPolicy) error {
	if d.store == nil || (!d.standalone && !d.resident) {
		return nil
	}
	for _, a := range p.Accounts {
		g := a.Guard
		if g == nil || g.Updated <= 0 || g.Remain == nil {
			continue
		}
		spent, err := d.store.AccountSpend(a.UID, g.Updated)
		if err != nil {
			return err
		}
		g.Spent = spent
	}
	return nil
}

var missingRateNotice atomic.Int64

func notifyMissingRate() {
	now := time.Now().Unix()
	prev := missingRateNotice.Load()
	if now-prev >= 300 && missingRateNotice.CompareAndSwap(prev, now) {
		log.Print("Credit guard: no paid model sample or configured estimate; using balance thresholds only")
	}
}

// Count UTF-8 bytes conservatively and include a requested output budget.
// The price is an estimate in provider credits, never an OpenRouter USD rate.
func creditTokens(body map[string]any, prompt string) int64 {
	raw, _ := json.Marshal(body)
	var output int64
	for _, key := range []string{"max_tokens", "max_output_tokens", "max_completion_tokens"} {
		if v, ok := body[key].(float64); ok && v > 0 && v <= 1e9 {
			output = max(output, int64(v))
		}
	}
	if output == 0 {
		output = 4096
	}
	return int64(len(raw)+len(prompt)) + output
}

func (d *deepEngine) projectCreditCosts(p *deepPolicy, cfg *dispatch.Config, in *dispatch.Input, route string, chat, videoRead bool, body map[string]any) {
	in.SkipCreditGuard = videoRead
	in.SkipSessionGuard = !chat
	if videoRead {
		return
	}
	var tokens int64
	var rates [2]float64
	var seen [2]bool
	for i := range cfg.Accounts {
		a := &cfg.Accounts[i]
		if a.Guard == nil || !a.Guard.Precheck || !a.Guard.Applies(in.Model, false) {
			continue
		}
		guard := *a.Guard
		a.Guard = &guard
		if chat {
			region := 0
			if a.Realm == "intl" {
				region = 1
			}
			if !seen[region] {
				if tokens == 0 {
					tokens = creditTokens(body, p.Prompt)
				}
				if d.store != nil {
					rates[region] = d.store.EstimateCredits(a.Realm, in.Model, tokens)
				}
				seen[region] = true
			}
			guard.Cost = rates[region]
		} else if price, ok := p.MediaBudgets[a.UID][in.Model]; ok {
			switch route {
			case "image":
				guard.Cost = price.Image
			case "video":
				seconds := 5
				if n, e := strconv.Atoi(fmt.Sprint(body["seconds"])); e == nil {
					seconds = n
				}
				audio, explicit := body["enable_audio"].(bool)
				_, _, _, cost, err := price.videoCost(body, seconds, !explicit || audio, mediaText(body["resolution"]))
				if err == nil {
					guard.Cost = cost
				}
			}
		}
		if rule := p.Guards.resolve(a.Realm); rule != nil {
			guard.Cost = max(guard.Cost, rule.Fallback)
		}
	}
}
