package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"net/url"
	"os"
	"strconv"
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

	defaultRevocationWaveMin    = 2
	defaultRevocationWaveWindow = 60 * time.Second
	defaultRevocationHold       = 120 * time.Second
)

func envPositiveInt(name string, fallback int) int {
	raw := strings.TrimSpace(os.Getenv(name))
	if raw == "" {
		return fallback
	}
	v, err := strconv.Atoi(raw)
	if err != nil || v < 1 {
		return fallback
	}
	return v
}

func envNonNegativeSeconds(name string, fallback time.Duration) time.Duration {
	raw := strings.TrimSpace(os.Getenv(name))
	if raw == "" {
		return fallback
	}
	v, err := strconv.ParseFloat(raw, 64)
	if err != nil || v < 0 {
		return fallback
	}
	return time.Duration(v * float64(time.Second))
}

// egressKey normalizes a proxy URL into "direct" or "scheme://host[:port]" without credentials.
func egressKey(rawProxy string) string {
	s := strings.TrimSpace(rawProxy)
	if s == "" {
		return "direct"
	}
	if !strings.Contains(s, "://") {
		s = "http://" + s
	}
	u, err := url.Parse(s)
	if err != nil || u.Hostname() == "" {
		return "direct"
	}
	scheme := strings.ToLower(u.Scheme)
	if scheme == "" {
		scheme = "http"
	}
	host := strings.ToLower(u.Hostname())
	if strings.Contains(host, ":") && !strings.HasPrefix(host, "[") {
		host = "[" + host + "]"
	}
	if port := u.Port(); port != "" {
		return scheme + "://" + host + ":" + port
	}
	return scheme + "://" + host
}

func workBuddyDirectSessionRevoked(realm string, status int, out attemptResult) bool {
	if (realm != "cn" && realm != "intl") || status != 401 {
		return false
	}
	if out.errCode == 12153 {
		return true
	}
	low := strings.ToLower(out.errDetail)
	return strings.Contains(low, "12153") ||
		strings.Contains(low, "session has been revoked") ||
		strings.Contains(low, "session_dead") ||
		strings.Contains(low, "refresh token revoked") ||
		strings.Contains(low, "session is not active")
}

func (d *deepEngine) noteRevocationWave(realm, egress, uid string, now time.Time) bool {
	if d == nil || (realm != "cn" && realm != "intl") {
		return false
	}
	hold := envNonNegativeSeconds("WB_REVOCATION_BREAKER_HOLD", defaultRevocationHold)
	if hold <= 0 {
		return false
	}
	minUIDs := envPositiveInt("WB_REVOCATION_BREAKER_MIN", defaultRevocationWaveMin)
	window := envNonNegativeSeconds("WB_REVOCATION_BREAKER_WINDOW", defaultRevocationWaveWindow)
	if window <= 0 {
		window = defaultRevocationWaveWindow
	}
	if egress == "" {
		egress = "direct"
	}
	if uid == "" {
		uid = "-"
	}
	key := realm + "|" + egress
	d.waveMu.Lock()
	if d.revocationHits == nil {
		d.revocationHits = map[string]map[string]time.Time{}
	}
	if d.revocationHoldUntil == nil {
		d.revocationHoldUntil = map[string]time.Time{}
	}
	hits := d.revocationHits[key]
	if hits == nil {
		hits = map[string]time.Time{}
		d.revocationHits[key] = hits
	}
	cutoff := now.Add(-window)
	for id, ts := range hits {
		if ts.Before(cutoff) {
			delete(hits, id)
		}
	}
	hits[uid] = now
	if len(hits) < minUIDs {
		d.waveMu.Unlock()
		return false
	}
	if existing := d.revocationHoldUntil[key]; existing.After(now) {
		d.waveMu.Unlock()
		return false
	}
	d.revocationHoldUntil[key] = now.Add(hold)
	count := len(hits)
	d.waveMu.Unlock()
	log.Printf("WARN: session_dead_circuit_open on %s (%s): %d distinct account(s) revoked within %v; pausing this egress for %v (last uid %.8s)", realm, egress, count, window, hold, uid)
	return true
}

func (d *deepEngine) revocationHoldRemaining(realm, egress string, now time.Time) time.Duration {
	if d == nil || (realm != "cn" && realm != "intl") {
		return 0
	}
	if envNonNegativeSeconds("WB_REVOCATION_BREAKER_HOLD", defaultRevocationHold) <= 0 {
		return 0
	}
	if egress == "" {
		egress = "direct"
	}
	key := realm + "|" + egress
	d.waveMu.Lock()
	defer d.waveMu.Unlock()
	until := d.revocationHoldUntil[key]
	if !until.After(now) {
		return 0
	}
	return until.Sub(now)
}

func (d *deepEngine) clearRevocationHold(realm, egress string) {
	if d == nil || (realm != "cn" && realm != "intl") {
		return
	}
	if egress == "" {
		egress = "direct"
	}
	key := realm + "|" + egress
	d.waveMu.Lock()
	delete(d.revocationHits, key)
	delete(d.revocationHoldUntil, key)
	d.waveMu.Unlock()
}

type errRevocationBreaker struct {
	realm     string
	remaining time.Duration
}

func (e *errRevocationBreaker) Error() string {
	secs := max(1, int((e.remaining+time.Second-1)/time.Second))
	return "session_dead_circuit_open: realm " + e.realm + " egress paused after consecutive 12153 revocations (" + strconv.Itoa(secs) + "s remaining)"
}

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

type errRestrictionHold struct {
	realm     string
	remaining time.Duration
}

func (e *errRestrictionHold) Error() string {
	wait := int(e.remaining.Seconds() + 0.999)
	if wait < 1 {
		wait = 1
	}
	return fmt.Sprintf("上游已封禁本区域账号（403 / code 11140，账号存在异常行为）。网关已暂停派发 %d 秒，避免继续换号重试导致同设备账号连坐被封。 Upstream banned the account(s); dispatch paused %ds for realm %s.", wait, wait, e.realm)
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
