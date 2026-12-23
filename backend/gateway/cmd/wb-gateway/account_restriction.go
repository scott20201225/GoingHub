package main

import (
	"context"
	"errors"
	"log"
	"time"
)

func workBuddyRestriction(realm string, out attemptResult) bool {
	return (realm == "cn" || realm == "intl") && out.kind == "http_error" && out.status == 403 && out.errCode == 11140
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
