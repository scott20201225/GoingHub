package main

import (
	"crypto/sha256"
	"encoding/json"
	"math"
	"slices"
	"strings"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

// Scheduling metadata is advisory and never modifies a balance or guard.
func diskSchedule(m diskFields, p *deepPolicy) {
	if p.AccountsDir == "" || len(p.Accounts) == 0 {
		return
	}
	var limits map[string]map[string]*float64
	if !m.read("limits", &limits) {
		return
	}
	value := func(name, realm string, def float64) float64 {
		for _, k := range []string{realm, "global"} {
			if v := limits[name][k]; v != nil {
				return *v
			}
		}
		if n := diskMediaNumber(m[name]); n != nil {
			return *n
		}
		return def
	}
	docs := readCredentials(p.AccountsDir, "")
	now := time.Now()
	p.Accounts = slices.Clone(p.Accounts)
	for i := range p.Accounts {
		a := &p.Accounts[i]
		doc, ok := docs[a.UID]
		if !ok || doc.file.path == "" {
			continue
		}
		raw, ok := localRead(doc.file.path)
		if !ok || sha256.Sum256(raw) != doc.file.sum {
			continue
		}
		var info diskAccountDetails
		if json.Unmarshal(raw, &info) != nil {
			continue
		}
		a.Schedule = creditSchedule(info.Credits, now, value("expiring_window_days", a.Realm, 7), value("expiring_share_cap", a.Realm, 70), p.RemainingPriority)
		if p.ExpiringTodayFirst && a.Schedule.TodayUntil > now.Unix() {
			a.Schedule.TodayFirst = true
		}
	}
}

func isCreditUnit(unit string) bool {
	u := strings.ToLower(strings.TrimSpace(unit))
	return u == "" || u == "credits" || u == "credit"
}

func creditSchedule(raw json.RawMessage, now time.Time, days, cap float64, remaining bool) dispatch.CreditSchedule {
	var c struct {
		Remain, Used, Total float64
		Updated             float64 `json:"updated_at"`
		Packages            []struct {
			Code      string   `json:"package_code"`
			Unit      string   `json:"unit"`
			Expire    string   `json:"expire_time"`
			End       string   `json:"cycle_end_time"`
			Days      *float64 `json:"days_left"`
			Expired   bool     `json:"is_expired"`
			Perpetual bool     `json:"no_expiry"`
			Status    int
			Remain    float64
		}
	}
	var s dispatch.CreditSchedule
	if json.Unmarshal(raw, &c) != nil {
		return s
	}
	if remaining && c.Remain > 0 {
		total := c.Total
		if total <= 0 {
			total = c.Remain + c.Used
		}
		ratio := c.Remain / total
		switch {
		case ratio <= .05:
			s.Weight = 4
		case ratio <= .15:
			s.Weight = 3
		case ratio <= .30:
			s.Weight = 2
		}
	}
	if days <= 0 {
		// Still compute TodayUntil even when expiring_window_days is 0.
		days = 0
	}
	cst := time.FixedZone("CST", 8*3600)
	nowCST := now.In(cst)
	endOfToday := time.Date(nowCST.Year(), nowCST.Month(), nowCST.Day(), 23, 59, 59, 0, cst)
	window := min(max(days, 0), 30) * 86400
	var risk, soonest float64
	for _, pkg := range c.Packages {
		if !isCreditUnit(pkg.Unit) || pkg.Expired || pkg.Perpetual || pkg.Code == "enterprise" || pkg.Status != 0 || pkg.Remain <= 0 {
			continue
		}
		stamp := pkg.Expire
		if stamp == "" {
			stamp = pkg.End
		}
		end, err := time.Parse(time.RFC3339, stamp)
		if err != nil && len(stamp) >= 19 {
			end, err = time.ParseInLocation("2006-01-02 15:04:05", stamp[:10]+" "+stamp[11:19], time.FixedZone("CST", 8*3600))
		}
		if err != nil {
			if pkg.Days == nil || *pkg.Days < 0 {
				continue
			}
			base := c.Updated
			if base > 1e11 {
				base /= 1000
			}
			if base <= 0 {
				base = float64(now.Unix())
			}
			end = time.Unix(int64(base+*pkg.Days*86400), 0)
		}
		left := end.Sub(now).Seconds()
		if left <= 0 {
			continue
		}
		if s.SoonestUntil == 0 || end.Unix() < s.SoonestUntil {
			s.SoonestUntil = end.Unix()
		}
		if !end.After(endOfToday) && (s.TodayUntil == 0 || end.Unix() < s.TodayUntil) {
			s.TodayUntil = end.Unix()
		}
		if window <= 0 || left > window {
			continue
		}
		risk += pkg.Remain * math.Sqrt(window/max(60, left))
		if soonest == 0 || left < soonest {
			soonest = left
			s.Until = end.Unix()
		}
	}
	if soonest > 0 {
		s.ShareCap = int(max(0, min(cap, 100)))
		// Match AccountPool._expiry_weight, scaled to Go's 20-point ceiling.
		// Keep an urgency bonus so log compression doesn't flatten deadlines.
		bonus := 2 * math.Log10(max(1, window/max(60, soonest)))
		s.Urgency = int(math.Round(min(20, 2*(1+math.Log10(1+risk)+bonus))))
	}
	return s
}
