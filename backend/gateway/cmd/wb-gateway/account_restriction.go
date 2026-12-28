package main

import (
	"context"
	"errors"
	"log"
	"strings"
	"time"
)

func workBuddyRestriction(realm string, out attemptResult) bool {
	if (realm != "cn" && realm != "intl") || out.kind != "http_error" || out.status != 403 {
		return false
	}
	if out.errCode == 11140 {
		return true
	}
	low := strings.ToLower(out.errDetail)
	return strings.Contains(low, "unusual activity") ||
		strings.Contains(low, "账号存在异常行为") ||
		strings.Contains(low, "已被限制")
}

const (
	restrictionWaveMin     = 2
	restrictionWaveWindow  = 15 * time.Minute
	defaultRestrictionHold = 30 * time.Minute
)

func (d *deepEngine) noteRestrictionWave(realm, uid string, hold time.Duration, now time.Time) bool {
	if d == nil || (realm != "cn" && realm != "intl") || hold <= 0 {
		return false
	}
	d.waveMu.Lock()
	defer d.waveMu.Unlock()
	if d.waveHits == nil {
		d.waveHits = map[string]map[string]time.Time{}
	}
	if d.realmHoldUntil == nil {
		d.realmHoldUntil = map[string]time.Time{}
	}
	hits := d.waveHits[realm]
	if hits == nil {
		hits = map[string]time.Time{}
		d.waveHits[realm] = hits
	}
	cutoff := now.Add(-restrictionWaveWindow)
	for id, ts := range hits {
		if ts.Before(cutoff) {
			delete(hits, id)
		}
	}
	hits[uid] = now
	if len(hits) >= restrictionWaveMin {
		until := now.Add(hold)
		if until.After(d.realmHoldUntil[realm]) {
			d.realmHoldUntil[realm] = until
		}
		return true
	}
	return false
}

func (d *deepEngine) restrictionHoldRemaining(realm string, now time.Time) time.Duration {
	if d == nil || (realm != "cn" && realm != "intl") {
		return 0
	}
	d.waveMu.Lock()
	defer d.waveMu.Unlock()
	until := d.realmHoldUntil[realm]
	if !until.After(now) {
		return 0
	}
	return until.Sub(now)
}

func nextCSTReset(now time.Time) time.Time {
	cst := time.FixedZone("CST", 8*3600)
	local := now.In(cst)
	reset := time.Date(local.Year(), local.Month(), local.Day(), 4, 0, 0, 0, cst)
	if !reset.After(local) {
		reset = reset.Add(24 * time.Hour)
	}
	return reset
}

func workBuddyTrialNotActivated(realm string, out attemptResult) bool {
	return realm == "intl" && out.kind == "http_error" && out.status == 429 && out.errCode == 14017
}

func (g *gateway) activateIntlTrial(ctx context.Context, uid, realm string) bool {
	if g.panel == nil || realm != "intl" || uid == "" {
		return false
	}
	peer := g.panel.peer.Load()
	if peer == nil {
		return false
	}
	actCtx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	var ack struct {
		OK        bool `json:"ok"`
		Activated bool `json:"activated"`
	}
	err := peer.post(actCtx, "activate-trial", map[string]any{
		"epoch": peer.cfg.Epoch, "uid": uid, "realm": realm, "status": 429, "code": 14017,
	}, &ack)
	if err != nil {
		if ctx.Err() == nil {
			log.Printf("WorkBuddy 429/14017 trial activation RPC failed: %v", err)
		}
		return false
	}
	return ack.OK && ack.Activated
}

// The account file is authoritative once the panel has saved the ban.
// Until then the ledger holds a durable, non-expiring dispatch barrier.
func (d *deepEngine) restoreRestrictions() error {
	d.restrictionWake = make(chan struct{}, 1)
	pending, err := d.store.States("restriction")
	if err != nil {
		return err
	}
	for uid, realm := range pending {
		if string(realm) != "cn" && string(realm) != "intl" {
			return errors.New("invalid restriction realm")
		}
		d.restricted.Store(uid, string(realm))
	}
	return nil
}

func (d *deepEngine) restrictAccount(uid, realm string) {
	if _, loaded := d.restricted.LoadOrStore(uid, ""); loaded {
		return
	}
	if err := d.store.PutState("restriction", uid, []byte(realm)); err != nil {
		log.Print("cannot persist account restriction in ledger; blocking locally and notifying panel")
	}
	d.restricted.Store(uid, realm)
	select {
	case d.restrictionWake <- struct{}{}:
	default:
	}
}

// Only management notifications are retried. Never replay the model request.
func (g *gateway) syncRestrictions(ctx context.Context) {
	tick := time.NewTicker(15 * time.Second)
	defer tick.Stop()
	for ctx.Err() == nil {
		g.flushRestrictions(ctx)
		select {
		case <-ctx.Done():
			return
		case <-g.deep.restrictionWake:
		case <-tick.C:
		}
	}
}

func (g *gateway) flushRestrictions(ctx context.Context) {
	peer := g.panel.peer.Load()
	if peer == nil {
		return
	}
	g.deep.restricted.Range(func(k, v any) bool {
		if ctx.Err() != nil {
			return false
		}
		uid, realm := k.(string), v.(string)
		if realm == "" {
			return true
		}
		var ack struct{ OK bool }
		err := peer.post(ctx, "restrict-account", map[string]any{
			"epoch": peer.cfg.Epoch, "uid": uid, "realm": realm, "status": 403, "code": 11140,
		}, &ack)
		if err != nil || !ack.OK {
			if ctx.Err() == nil {
				log.Print("account restriction pending panel acknowledgement")
			}
			return true
		}
		// Do not lift the local barrier while an enabled route is still published.
		if !g.panel.watcher.reload(time.Now()) {
			return true
		}
		policy := g.deep.policy.Load()
		if policy == nil {
			return true
		}
		for _, a := range policy.Accounts {
			if a.Enabled && (a.UID == uid || a.UID == "embeddings:"+uid) {
				return true
			}
		}
		if g.deep.store.DeleteState("restriction", uid) == nil {
			g.deep.restricted.Delete(uid)
			log.Print("WorkBuddy 403/11140: account and tasks disabled by panel")
		}
		return true
	})
}
