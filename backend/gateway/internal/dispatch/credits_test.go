package dispatch

import (
	"context"
	"encoding/json"
	"math"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func guarded(remain float64) (*Pool, Config, Input, *CreditGuard) {
	cfg, in := fixture()
	cfg.Accounts = cfg.Accounts[:1]
	g := &CreditGuard{Remain: &remain, Updated: 1000, Precheck: true}
	cfg.Accounts[0].Guard = g
	p := New()
	p.now = func() time.Time { return time.Unix(2000, 0) }
	return p, cfg, in, g
}

func TestCreditSessionAndFallback(t *testing.T) {
	p, c, in, g := guarded(12)
	g.Reserve, g.NewSession = 2, 10
	in.Session = "old"
	l := acquire(t, p, c, in, nil, 200)
	l.SettleCredits(2)
	l.Release(200)
	in.Session = "new"
	acquire(t, p, c, in, nil, 503)
	pair, both := fixture()
	pair.Accounts[0] = c.Accounts[0]
	pair.Accounts[0].Priority = 100
	both.Session = "new"
	l = acquire(t, p, pair, both, nil, 200)
	if l.Account.UID != "b" {
		t.Fatal("did not skip low account")
	}
	l.Release(200)
	acquire(t, p, c, both, nil, 503)
	in.SkipSessionGuard = true
	in.Cost = 9
	acquire(t, p, c, in, nil, 503)
	in.Cost = 8
	acquire(t, p, c, in, nil, 200).Release(200)
	in.SkipSessionGuard = false
	acquire(t, p, c, in, nil, 503)
	in.Session = "old"
	l = acquire(t, p, c, in, nil, 200)
	l.SettleCredits(8)
	l.Release(200)
	in.Cost = 0
	acquire(t, p, c, in, nil, 503)
	if len(p.cooldown) != 0 || len(p.health) != 0 {
		t.Fatal("credit refusal affected health")
	}
}

func TestCreditUnknownStaleAndBypass(t *testing.T) {
	for _, kind := range []string{"unknown", "future"} {
		t.Run(kind, func(t *testing.T) {
			p, c, in, g := guarded(1)
			if kind == "unknown" {
				g.Remain = nil
			} else {
				g.Updated = 2000.01
			}
			in.Cost = 50
			g.NewSession = 10
			acquire(t, p, c, in, nil, 200).Release(200)
			g.Reserve = 1
			acquire(t, p, c, in, nil, 503)
			g.Reserve, g.StaleHours = 0, 1
			acquire(t, p, c, in, nil, 503)
		})
	}
	p, c, in, g := guarded(10)
	g.StaleHours = 1
	p.now = func() time.Time { return time.Unix(4601, 0) }
	acquire(t, p, c, in, nil, 503)
	g.FreeModels = []string{"DEMO/one"}
	l := acquire(t, p, c, in, nil, 200)
	l.SettleCredits(100)
	l.Release(200)
	g.FreeModels = nil
	in.SkipCreditGuard = true
	l = acquire(t, p, c, in, nil, 200)
	l.SettleCredits(100)
	l.Release(200)
	in.SkipCreditGuard = false
	g.StaleHours = 0
	in.Cost = 10
	acquire(t, p, c, in, nil, 200).Release(200)
	g.Precheck = false
	in.Cost = 100
	acquire(t, p, c, in, nil, 200).Release(200)
}

func TestCreditInitialSpentAndConcurrentSettlement(t *testing.T) {
	p, c, in, g := guarded(25)
	g.Spent, g.Reserve, g.Cost = 7, 2, 8
	in.Cost = 5
	a := acquire(t, p, c, in, nil, 200)
	b := acquire(t, p, c, in, nil, 200)
	acquire(t, p, c, in, nil, 429)
	// The ledger already includes a, while both holds are still outstanding.
	g.Spent = 10
	acquire(t, p, c, in, nil, 429)
	var wg sync.WaitGroup
	for _, x := range []struct {
		l      *Lease
		actual float64
	}{{a, 3}, {b, 4}} {
		wg.Add(1)
		go func(l Lease, v float64) {
			defer wg.Done()
			l.SettleCredits(v)
			l.SettleCredits(100)
			l.Release(200)
		}(*x.l, x.actual)
	}
	wg.Wait()
	a.Release(200)
	b.Release(200)
	for _, spent := range []float64{10, 14, 7} {
		g.Spent = spent
		in.Cost = 9.1
		acquire(t, p, c, in, nil, 503)
		in.Cost = 9
		l := acquire(t, p, c, in, nil, 200)
		l.Release(200)
		l.SettleCredits(50)
	}
	waitCounts(t, p, 0, 0)
}

func TestCreditSnapshotAndRollback(t *testing.T) {
	p, c, in, g := guarded(20)
	in.Cost = 10
	l := acquire(t, p, c, in, nil, 200)
	l.SettleCredits(9)
	l.Release(200)
	pending := acquire(t, p, c, in, nil, 200)
	g.Updated, g.Spent = 1500, 2
	acquire(t, p, c, in, nil, 429)
	pending.SettleCredits(4)
	pending.Release(200)
	in.Cost = 15
	acquire(t, p, c, in, nil, 503)
	in.Cost = 14
	c.Revalidate = func(Account) bool { return false }
	acquire(t, p, c, in, nil, 503)
	c.Revalidate = nil
	l = acquire(t, p, c, in, nil, 200)
	*l.Account.Guard.Remain = 0
	l.SettleCredits(math.NaN())
	l.Release(200)
	acquire(t, p, c, in, nil, 200).Release(200)
}

func TestCreditLiveQueue(t *testing.T) {
	p, c, in, g := guarded(10)
	c.WaitMS = 2000
	in.Cost = 7
	held := acquire(t, p, c, in, nil, 200)
	defer held.Release(200)
	var policy atomic.Pointer[Config]
	policy.Store(&c)
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	done := make(chan int, 1)
	go func() {
		l, status, _ := p.AcquireLive(ctx, func() (Config, Input, error) { return *policy.Load(), in, nil }, nil)
		l.Release(200)
		done <- status
	}()
	waitCounts(t, p, 1, 1)
	// A smaller request must pass the credit-blocked head of the queue.
	small := in
	small.Cost = 3
	acquire(t, p, c, small, nil, 200).Release(200)
	next := c
	next.Accounts = []Account{c.Accounts[0]}
	next.Accounts[0].Guard = g.clone()
	next.Accounts[0].Guard.Cost = 9
	p.Publish(func() { policy.Store(&next) })
	held.SettleCredits(2)
	if code := <-done; code != 503 {
		t.Fatalf("stale cost admitted or waiter stranded: %d", code)
	}
	waitCounts(t, p, 0, 1)
}

func TestCreditCompetingLeases(t *testing.T) {
	p, c, in, g := guarded(15)
	g.Spent, g.Reserve = 3, 2
	in.Cost = 5
	start := make(chan struct{})
	type result struct {
		l      *Lease
		status int
	}
	results := make(chan result, 8)
	for i := 0; i < cap(results); i++ {
		go func() {
			<-start
			l, status, _ := p.Acquire(context.Background(), c, in, nil)
			results <- result{l, status}
		}()
	}
	close(start)
	granted := 0
	for i := 0; i < cap(results); i++ {
		got := <-results
		if got.l != nil {
			granted++
			defer got.l.Release(200)
		} else if got.status != 429 {
			t.Fatal(got.status)
		}
	}
	if granted != 2 {
		t.Fatalf("granted %d, want 2", granted)
	}
}

func TestCreditWaitRelease(t *testing.T) {
	p, c, in, _ := guarded(10)
	c.WaitMS = 2000
	in.Cost = 10
	held := acquire(t, p, c, in, nil, 200)
	defer held.Release(0)
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	done := make(chan int, 1)
	go func() {
		l, status, _ := p.Acquire(ctx, c, in, nil)
		l.Release(200)
		done <- status
	}()
	waitCounts(t, p, 1, 1)
	held.Release(0)
	if status := <-done; status != 200 {
		t.Fatal(status)
	}
	waitCounts(t, p, 0, 0)
}

func TestCreditBindingExpires(t *testing.T) {
	p, c, in, g := guarded(11)
	g.NewSession = 10
	in.Session = "existing"
	l := acquire(t, p, c, in, nil, 200)
	l.SettleCredits(1)
	l.Release(200)
	acquire(t, p, c, in, nil, 200).Release(200)
	c.Keys[0].ID = "other"
	acquire(t, p, c, in, nil, 503)
	c.Keys[0].ID = "k"
	p.now = func() time.Time { return time.Unix(2000, 0).Add(2 * time.Hour) }
	acquire(t, p, c, in, nil, 503)
}

func TestCreditPolicyJSON(t *testing.T) {
	var a Account
	if err := json.Unmarshal([]byte(`{"guard":{"remain":3,"reserve":1,"spent":2,"new_session":4,"stale_hours":5,"precheck":true,"updated":6,"free_models":["x"],"cost":20}}`), &a); err != nil {
		t.Fatal(err)
	}
	g := a.Guard
	if g == nil || *g.Remain != 3 || g.Reserve != 1 || g.Spent != 2 || g.NewSession != 4 || g.StaleHours != 5 || !g.Precheck || g.Updated != 6 || g.FreeModels[0] != "x" || g.Cost != 0 {
		t.Fatal(g)
	}
	var in Input
	if err := json.Unmarshal([]byte(`{"cost":3,"SkipSessionGuard":true,"SkipCreditGuard":true}`), &in); err != nil || in.Cost != 3 || in.SkipCreditGuard || in.SkipSessionGuard {
		t.Fatal(in, err)
	}
}
