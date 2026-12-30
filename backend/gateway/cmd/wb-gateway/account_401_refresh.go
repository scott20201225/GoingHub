package main

// Background token refresh after an upstream chat HTTP 401 in managed mode.
// Current request retry/rotation is left untouched; the background job owns
// credential rotation via the single authorized disk writer (diskRefreshForce)
// so concurrent 401s never stampede the one-time refresh_token.

import (
	"context"
	"errors"
	"log"
	"sync"
	"time"
)

const (
	refresh401MinInterval = 2 * time.Minute
	refresh401Timeout     = 30 * time.Second
	refresh401ParkAfter   = 3
	refresh401ParkFor     = 30 * time.Minute
)

type refresh401Tracker struct {
	mu       sync.Mutex
	inflight map[string]bool
	nextAt   map[string]time.Time
	fails    map[string]int
}

func newRefresh401Tracker() *refresh401Tracker {
	return &refresh401Tracker{
		inflight: make(map[string]bool),
		nextAt:   make(map[string]time.Time),
		fails:    make(map[string]int),
	}
}

// Seam for unit tests; production uses diskRefreshForce (Go is sole writer).
var diskRefreshForceFor401 = diskRefreshForce

func (g *gateway) scheduleRefreshAfter401(uid, realm string) bool {
	return g.scheduleRefreshAfter401WithProxy(uid, realm, "")
}

func (g *gateway) scheduleRefreshAfter401WithProxy(uid, realm, proxy string) bool {
	if g == nil || g.deep == nil || g.panel == nil || !g.deep.resident || uid == "" {
		return false
	}
	if realm != "cn" && realm != "intl" {
		return false
	}
	dir := g.panel.accounts
	if dir == "" {
		return false
	}
	d := g.deep
	tr := d.auth401.Load()
	if tr == nil {
		candidate := newRefresh401Tracker()
		if d.auth401.CompareAndSwap(nil, candidate) {
			tr = candidate
		} else {
			tr = d.auth401.Load()
		}
	}
	now := time.Now()
	tr.mu.Lock()
	if tr.inflight[uid] || tr.nextAt[uid].After(now) {
		tr.mu.Unlock()
		return false
	}
	tr.inflight[uid] = true
	tr.nextAt[uid] = now.Add(refresh401MinInterval)
	tr.mu.Unlock()

	go func() {
		defer func() {
			tr.mu.Lock()
			delete(tr.inflight, uid)
			tr.mu.Unlock()
		}()
		// Detach from the client request context: once a refresh_token exchange
		// starts, cancelling mid-flight on client disconnect would risk losing
		// the rotated token pair. Bound it by its own timeout instead.
		ctx, cancel := context.WithTimeout(context.Background(), refresh401Timeout)
		defer cancel()
		err := diskRefreshForceFor401(ctx, dir, uid, true)
		if _, revoked := err.(refreshRevocation); (err == nil || revoked) && g.panel.watcher != nil {
			g.panel.watcher.reload(time.Now())
		}
		shortUID := uid
		if len(shortUID) > 8 {
			shortUID = shortUID[:8]
		}
		if err == nil {
			tr.mu.Lock()
			tr.fails[uid] = 0
			tr.mu.Unlock()
			log.Printf("WorkBuddy background token refresh after upstream 401 succeeded (account %.8s)", shortUID)
			return
		}
		if err == errRefreshAccount || errors.Is(err, errRefreshProxy) {
			// Account removed/disabled locally, or local refresh transport/proxy not
			// ready (errRefreshProxy, e.g. bridge not up yet or unsupported proxy
			// scheme): neither is evidence of a bad token. Never count these toward
			// 30m parking; attempts remain rate-limited by nextAt interval above.
			return
		}
		_, revoked := err.(refreshRevocation)
		if revoked {
			// diskRefresh already persisted refreshRevoked/tokenExpired flags.
			d.noteRevocationWave(realm, egressKey(proxy), uid, time.Now())
			log.Printf("WorkBuddy background token refresh after upstream 401 confirmed credential revocation (account %.8s)", shortUID)
			return
		}
		tr.mu.Lock()
		tr.fails[uid]++
		fails := tr.fails[uid]
		if fails >= refresh401ParkAfter {
			tr.fails[uid] = 0
		}
		tr.mu.Unlock()
		log.Printf("WorkBuddy background token refresh after upstream 401 failed (account %.8s, err=%v)", shortUID, err)
		if fails >= refresh401ParkAfter && d.pool != nil {
			d.pool.CooldownAccount(uid, refresh401ParkFor)
			if d.store != nil {
				d.persistCooldown()
			}
			log.Print("WorkBuddy token refresh repeatedly failed after upstream 401; account parked for 30m")
		}
	}()
	return true
}
