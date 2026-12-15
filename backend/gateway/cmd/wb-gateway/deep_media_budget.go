package main

import (
	"math"
	"net/http"
	"strconv"
	"strings"
	"time"
)

// Indexed by model within a single account. Nil available means unknown, zero
// means exhausted. No budget metadata travels in upstream headers.
type deepMediaBudget map[string]mediaPrice

type mediaPrice struct {
	tags                                []string
	imageMeasured                       bool
	Available                           *float64
	Revision                            string
	Daily                               float64
	PerMinute, Concurrency, MaxDuration int
	policy                              *deepPolicy
	Image                               float64
	Rates                               map[string][4]float64
	Generation                          struct {
		DefaultSeconds, MinSeconds, MaxSeconds int
		DefaultResolution, AudioMode           string
		Resolutions                            []string
		DefaultEnableAudio                     *bool
	}
}

func (m mediaCall) price(model string) (*mediaPrice, error) {
	if m.g.deep == nil {
		return nil, nil
	}
	p := m.g.deep.policy.Load()
	// Manually configured legacy policy without projected prices.
	if p == nil || p.MediaBudgets == nil {
		return nil, nil
	}
	price, ok := p.MediaBudgets[m.account.UID][model]
	if !ok {
		return nil, mediaLocalFail(403, "missing media budget for model")
	}
	price.policy = p
	return &price, nil
}

func (p *mediaPrice) videoCost(body map[string]any, seconds int, audio bool, res string) (int, bool, string, float64, error) {
	if p == nil {
		return seconds, audio, res, 0, nil
	}
	gen := p.Generation
	if body["seconds"] == nil && gen.DefaultSeconds > 0 {
		seconds = gen.DefaultSeconds
	}
	if p.MaxDuration > 0 && seconds > p.MaxDuration || seconds < gen.MinSeconds || gen.MaxSeconds > 0 && seconds > gen.MaxSeconds {
		return 0, false, "", 0, mediaLocalFail(400, "unsupported duration")
	}
	if _, ok := body["enable_audio"].(bool); !ok && gen.DefaultEnableAudio != nil {
		audio = *gen.DefaultEnableAudio
	}
	if gen.AudioMode == "always-on" {
		audio = true
	}
	if res == "" {
		res = gen.DefaultResolution
	}
	if len(gen.Resolutions) > 0 && res != "" {
		match := ""
		for _, allowed := range gen.Resolutions {
			if strings.EqualFold(allowed, res) {
				match = allowed
				break
			}
		}
		if match == "" {
			return 0, false, "", 0, mediaLocalFail(400, "unsupported resolution")
		}
		res = match
	}
	rates, ok := p.Rates[res]
	if !ok {
		rates = p.Rates[""]
	}
	tier := 0
	if audio {
		tier++
	}
	for _, key := range []string{"reference_images", "reference_videos", "reference_audios"} {
		refs, err := mediaValues(body[key])
		if err != nil {
			return 0, false, "", 0, err
		}
		if len(refs) > 0 {
			tier += 2
			break
		}
	}
	cost := math.RoundToEven(rates[tier]*float64(seconds)*100) / 100
	return seconds, audio, res, cost, nil
}

// Charge against both the account snapshot and the key's ledger credit cap.
// Pending videos retain their holds across requests, snapshots and restarts.
func (m mediaCall) reserveBudget(r *http.Request, price *mediaPrice, cost float64, video bool) (string, error) {
	if price == nil {
		return "", nil
	}
	if cost <= 0 || math.IsNaN(cost) || math.IsInf(cost, 0) {
		return "", mediaLocalFail(403, "invalid media estimate")
	}
	d := m.g.deep
	v := &d.videos
	v.Lock()
	defer v.Unlock()
	policy := d.policy.Load()
	if policy == nil || policy != price.policy {
		return "", mediaLocalFail(503, "media policy changed")
	}
	if err := d.expireVideos(); err != nil {
		return "", err
	}
	uid := m.account.UID
	v.rollDay(policy)
	if v.revision[uid] != price.Revision {
		v.revision[uid] = price.Revision
		v.spent[uid] = 0
	}
	if v.holds == nil {
		v.holds = make(map[string]float64)
	}
	if d.standalone {
		if err := m.diskMediaDaily(policy, v.holds[uid]+cost); err != nil {
			return "", err
		}
	}
	if price.Available != nil && v.spent[uid]+v.holds[uid]+cost > *price.Available+1e-9 {
		return "", mediaLocalFail(402, "account media budget exceeded")
	}
	secret := deepSecret(r)
	key := ""
	for _, k := range policy.Keys {
		if !k.Enabled || k.Secret != secret {
			continue
		}
		key = k.ID
		if k.DailyCredit > 0 {
			if d.store == nil {
				return "", mediaLocalFail(503, "media quota unavailable")
			}
			_, used, err := d.store.Quota(key, 0)
			if err != nil {
				return "", mediaLocalFail(503, "media quota unavailable")
			}
			if used+v.keyHolds[key]+cost > k.DailyCredit+1e-9 {
				return "", mediaLocalFail(402, "key media budget exceeded")
			}
		}
		break
	}
	if key == "" && len(policy.Keys) > 0 {
		return "", mediaLocalFail(403, "unrecognized media key")
	}
	if price.Daily > 0 && v.daily[key]+v.keyHolds[key]+cost > price.Daily+1e-9 {
		return "", mediaLocalFail(402, "daily media budget exceeded")
	}
	if video {
		if price.Concurrency > 0 && v.activeVideos >= price.Concurrency {
			return "", mediaLocalFail(429, "video concurrency exceeded")
		}
		v.activeVideos++
	} else if price.PerMinute > 0 {
		if v.images == nil {
			v.images = make(map[string][]time.Time)
		}
		now := time.Now()
		recent := v.images[key]
		for len(recent) > 0 && now.Sub(recent[0]) >= time.Minute {
			recent = recent[1:]
		}
		if len(recent) >= price.PerMinute {
			return "", mediaLocalFail(429, "image rate exceeded")
		}
		v.images[key] = append(recent, now)
	}
	if v.keyHolds == nil {
		v.keyHolds = make(map[string]float64)
	}
	v.holds[uid] += cost
	v.keyHolds[key] += cost
	return key, nil
}

func (v *deepVideoStore) release(uid, key string, cost float64, video bool) {
	if video && v.activeVideos > 0 {
		v.activeVideos--
	}
	if cost <= 0 {
		return
	}
	v.holds[uid] = math.Max(0, v.holds[uid]-cost)
	v.keyHolds[key] = math.Max(0, v.keyHolds[key]-cost)
}

func (m mediaCall) finishBudget(key string, cost float64, usage map[string]any, video bool) {
	if cost <= 0 {
		return
	}
	v := &m.g.deep.videos
	v.Lock()
	defer v.Unlock()
	v.release(m.account.UID, key, cost, video)
	credit := mediaCredit(usage["credit"])
	if credit > 0 {
		v.rollDay(m.g.deep.policy.Load())
		v.daily[key] += credit
		v.spent[m.account.UID] += credit
	}
}

func (v *deepVideoStore) rollDay(policy *deepPolicy) {
	var day int64
	if policy != nil {
		day = policy.Since
	}
	if day == 0 {
		now := time.Now()
		day = time.Date(now.Year(), now.Month(), now.Day(), 0, 0, 0, 0, now.Location()).Unix()
	}
	if v.daily == nil || v.day != day {
		v.daily = make(map[string]float64)
		v.day = day
	}

	if v.revision == nil {
		v.revision = make(map[string]string)
		v.spent = make(map[string]float64)
	}
	// Startup precedes policy installation. Apply day and balance boundaries
	// only once the first managed request supplies its policy.
	for _, job := range v.restored {
		credit := mediaCredit(job.Public["credit"])
		if mediaCredit(job.Public["completed_at"]) >= float64(day) {
			v.daily[job.KeyID] += credit
		}
		if policy != nil {
			if price, ok := policy.MediaBudgets[job.UID][job.Model]; ok && job.Revision == price.Revision {
				v.revision[job.UID] = job.Revision
				v.spent[job.UID] += credit
			}
		}
	}
	v.restored = nil
}

func mediaCredit(value any) float64 {
	var credit float64
	switch c := value.(type) {
	case float64:
		credit = c
	case string:
		credit, _ = strconv.ParseFloat(c, 64)
	}
	if credit > 0 && !math.IsInf(credit, 0) {
		return credit
	}
	return 0
}
