package main

import (
	"context"
	"errors"
	"sync/atomic"
	"testing"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func TestScheduleRefreshAfter401GuardsAndLifecycle(t *testing.T) {
	orig := diskRefreshForceFor401
	defer func() { diskRefreshForceFor401 = orig }()

	de := &deepEngine{pool: dispatch.New(), resident: true}
	g := &gateway{deep: de, panel: &managedPanel{accounts: t.TempDir()}}

	// Non-target realm and non-resident are ignored.
	if g.scheduleRefreshAfter401("u1", "codearts") {
		t.Fatal("codearts must not use WorkBuddy OAuth diskRefresh")
	}
	de.resident = false
	if g.scheduleRefreshAfter401("u1", "cn") {
		t.Fatal("non-resident engine must not schedule background refresh")
	}
	de.resident = true

	// Concurrent dedup + interval throttle on inflight request.
	started := make(chan struct{}, 8)
	release := make(chan struct{})
	var calls atomic.Int32
	diskRefreshForceFor401 = func(ctx context.Context, dir, uid string, force bool) error {
		calls.Add(1)
		started <- struct{}{}
		<-release
		return nil
	}
	if !g.scheduleRefreshAfter401("u1", "cn") {
		t.Fatal("first 401 refresh not scheduled")
	}
	select {
	case <-started:
	case <-time.After(2 * time.Second):
		t.Fatal("refresh goroutine did not start")
	}
	if g.scheduleRefreshAfter401("u1", "cn") {
		t.Fatal("duplicate refresh scheduled while inflight")
	}
	close(release)
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		tr := de.auth401.Load()
		tr.mu.Lock()
		busy := tr.inflight["u1"]
		tr.mu.Unlock()
		if !busy {
			break
		}
		time.Sleep(5 * time.Millisecond)
	}
	// Within min interval after completion, next call still throttled.
	if g.scheduleRefreshAfter401("u1", "cn") {
		t.Fatal("interval throttle did not hold after completion")
	}
	if calls.Load() != 1 {
		t.Fatalf("expected exactly 1 refresh call, got %d", calls.Load())
	}
}

func TestScheduleRefreshAfter401ThreeStrikesParkAndSuccessReset(t *testing.T) {
	orig := diskRefreshForceFor401
	defer func() { diskRefreshForceFor401 = orig }()

	de := &deepEngine{pool: dispatch.New(), resident: true}
	g := &gateway{deep: de, panel: &managedPanel{accounts: t.TempDir()}}
	diskRefreshForceFor401 = func(ctx context.Context, dir, uid string, force bool) error {
		return errors.New("transient upstream 503")
	}

	// Simulate 3 failed attempts by clearing nextAt between runs (clock acceleration for test).
	for i := 1; i <= 2; i++ {
		if !g.scheduleRefreshAfter401("u-park", "cn") {
			t.Fatalf("strike %d not scheduled", i)
		}
		wait401Idle(t, de, "u-park")
		de.auth401.Load().nextAt["u-park"] = time.Time{}
	}
	// After 2 strikes account not parked yet (still dispatchable via public Acquire).
	if code := poolAdmitStatus(de.pool, "u-park"); code != 200 {
		t.Fatalf("account parked before 3 strikes: status=%d", code)
	}
	// 3rd strike parks for 30m (public Acquire rejects with 429 cooldown).
	if !g.scheduleRefreshAfter401("u-park", "cn") {
		t.Fatal("strike 3 not scheduled")
	}
	wait401Idle(t, de, "u-park")
	if code := poolAdmitStatus(de.pool, "u-park"); code != 429 {
		t.Fatalf("expected 429 cooldown park after 3 failed refresh strikes, got %d", code)
	}
	tr := de.auth401.Load()
	tr.mu.Lock()
	resetFails := tr.fails["u-park"]
	tr.mu.Unlock()
	if resetFails != 0 {
		t.Fatalf("fails counter not reset after parking: %d", resetFails)
	}

	// Successful refresh resets fails streak to 0.
	diskRefreshForceFor401 = func(ctx context.Context, dir, uid string, force bool) error {
		return nil
	}
	tr.nextAt["u-reset"] = time.Time{}
	tr.fails["u-reset"] = 2
	if !g.scheduleRefreshAfter401("u-reset", "intl") {
		t.Fatal("reset account not scheduled")
	}
	wait401Idle(t, de, "u-reset")
	tr.mu.Lock()
	left := tr.fails["u-reset"]
	tr.mu.Unlock()
	if left != 0 {
		t.Fatalf("success did not reset fails streak: %d", left)
	}
}

func poolAdmitStatus(p *dispatch.Pool, uid string) int {
	cfg := dispatch.Config{
		Keys:     []dispatch.Key{{ID: "k", Secret: "s", Enabled: true}},
		Accounts: []dispatch.Account{{UID: uid, Realm: "cn", Enabled: true, URL: "http://127.0.0.1:1/chat"}},
		Limit:    10, AccountLimit: 10, WaitMS: 0,
	}
	l, code, _ := p.Acquire(context.Background(), cfg, dispatch.Input{Secret: "s", Realm: "cn", Model: "m", SkipSessionGuard: true, SkipCreditGuard: true}, nil)
	if l != nil {
		l.Release(0)
	}
	return code
}

func wait401Idle(t *testing.T, de *deepEngine, uid string) {
	t.Helper()
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		tr := de.auth401.Load()
		tr.mu.Lock()
		busy := tr.inflight[uid]
		tr.mu.Unlock()
		if !busy {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for background refresh on %s", uid)
}

func TestScheduleRefreshAfter401ProxyTransportErrorDoesNotPark(t *testing.T) {
	orig := diskRefreshForceFor401
	defer func() { diskRefreshForceFor401 = orig }()

	de := &deepEngine{pool: dispatch.New(), resident: true}
	g := &gateway{deep: de, panel: &managedPanel{accounts: t.TempDir()}}
	diskRefreshForceFor401 = func(ctx context.Context, dir, uid string, force bool) error {
		return errRefreshProxy
	}

	// Even 6 consecutive bridge/proxy failures must never park a healthy-token account.
	for i := 1; i <= 6; i++ {
		if !g.scheduleRefreshAfter401("u-proxy", "cn") {
			t.Fatalf("strike %d not scheduled", i)
		}
		wait401Idle(t, de, "u-proxy")
		de.auth401.Load().nextAt["u-proxy"] = time.Time{}
	}
	if code := poolAdmitStatus(de.pool, "u-proxy"); code != 200 {
		t.Fatalf("errRefreshProxy parked account: status=%d, want 200 (not parked)", code)
	}
	tr := de.auth401.Load()
	tr.mu.Lock()
	fails := tr.fails["u-proxy"]
	tr.mu.Unlock()
	if fails != 0 {
		t.Fatalf("errRefreshProxy incremented token failure counter: fails=%d, want 0", fails)
	}

	// Attempts remain throttled by min interval (no bridge hammering).
	de.auth401.Load().nextAt["u-proxy"] = time.Now().Add(refresh401MinInterval)
	if g.scheduleRefreshAfter401("u-proxy", "cn") {
		t.Fatal("interval throttle must still hold after errRefreshProxy")
	}
}
