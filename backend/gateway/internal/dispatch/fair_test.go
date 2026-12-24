package dispatch

import (
	"context"
	"errors"
	"testing"
	"time"
)

func TestFairKeyTurns(t *testing.T) {
	cfg, in := fixture()
	cfg.Limit, cfg.WaitMS = 1, 3000
	cfg.Keys = append(cfg.Keys, Key{ID: "second", Secret: "two", Enabled: true}, Key{ID: "third", Secret: "three", Enabled: true})
	p := New()
	held := acquire(t, p, cfg, in, nil, 200)
	defer held.Release(200)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	type grant struct {
		index int
		lease *Lease
	}
	responses := make(chan grant, 5)
	for i, secret := range []string{in.Secret, in.Secret, "two", "two", "three"} {
		next := in
		next.Secret = secret
		go func(index int) {
			l, _, _ := p.Acquire(ctx, cfg, next, nil)
			responses <- grant{index, l}
		}(i)
		waitCounts(t, p, i+1, 1)
	}
	held.Release(200)
	// A new request may not jump the ready queue even if it wins the mutex.
	fast := cfg
	fast.WaitMS = 0
	acquire(t, p, fast, in, nil, 429)
	for _, want := range []int{0, 2, 4, 1, 3} {
		select {
		case got := <-responses:
			if got.lease == nil || got.index != want {
				t.Fatalf("got turn %d, want %d", got.index, want)
			}
			got.lease.Release(200)
		case <-time.After(time.Second):
			t.Fatal("waiting key starved")
		}
	}
	waitCounts(t, p, 0, 0)
}

func TestFairSkipBlockedAndCancelled(t *testing.T) {
	cfg, in := fixture()
	cfg.AccountLimit, cfg.WaitMS = 1, 2000
	cfg.Keys[0].Accounts = []string{"a"}
	p := New()
	held := acquire(t, p, cfg, in, nil, 200)
	defer held.Release(200)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan int, 1)
	go func() {
		l, status, _ := p.Acquire(ctx, cfg, in, nil)
		l.Release(200)
		done <- status
	}()
	waitCounts(t, p, 1, 1)
	other := cfg
	other.Keys = []Key{{ID: "other", Secret: in.Secret, Enabled: true}}
	other.WaitMS = 0
	l := acquire(t, p, other, in, nil, 200)
	if l.Account.UID != "b" {
		t.Fatal("busy account selected")
	}
	l.Release(200)
	cancel()
	if status := <-done; status != 499 {
		t.Fatal(status)
	}
	waitCounts(t, p, 0, 1)
	if p.round.Len() != 0 {
		t.Fatal("stale queue")
	}
}

func TestHealthAffinityAndRecovery(t *testing.T) {
	cfg, in := fixture()
	p := New()
	now := time.Unix(1800000000, 0)
	p.now = func() time.Time { return now }
	pick := func(want string, status int) {
		t.Helper()
		l := acquire(t, p, cfg, in, nil, 200)
		if l.Account.UID != want {
			t.Fatalf("got %s, want %s", l.Account.UID, want)
		}
		l.Release(status)
	}
	in.Session = "sticky"
	pick("a", 200)
	p.ObserveHeaders("a", time.Second)
	p.ObserveHeaders("b", 30*time.Millisecond)
	in.Session = ""
	pick("b", 200)
	pick("b", 200)
	in.Session = "sticky"
	pick("a", 503)
	now = now.Add(4 * time.Second)
	// The hard cooldown has elapsed, but a recent failure still outweighs affinity.
	pick("b", 200)
	in.Session = ""
	cfg.Accounts[0].Priority = 2
	pick("b", 200)
	now = now.Add(31 * time.Second)
	pick("a", 200)
	cfg.Accounts[0].Priority = 0
	now = now.Add(3 * time.Minute)
	pick("b", 200)
	pick("a", 200)
}

func TestThrottleBackoff(t *testing.T) {
	cfg, in := fixture()
	cfg.Accounts = cfg.Accounts[:1]
	p := New()
	now := time.Unix(1800000000, 0)
	p.now = func() time.Time { return now }
	target := scope{"a", "demo/one"}
	for _, minutes := range []int{1, 2, 4, 8, 15, 15} {
		acquire(t, p, cfg, in, nil, 200).Release(429)
		if got := p.cooldown[target].Sub(now); got != time.Duration(minutes)*time.Minute {
			t.Fatal(got)
		}
		other := in
		other.Model = "unrelated"
		acquire(t, p, cfg, other, nil, 200).Release(200)
		now = p.cooldown[target]
	}
	acquire(t, p, cfg, in, nil, 200).Release(200)
	acquire(t, p, cfg, in, nil, 200).Release(429)
	if p.cooldown[target].Sub(now) != time.Minute {
		t.Fatal("success did not reset backoff")
	}
	p.RetryAfter("a", "Demo/One", 5*time.Minute)
	p.RetryAfter("a", "Demo/One", time.Second)
	if p.cooldown[target].Sub(now) != 5*time.Minute {
		t.Fatal("shortened explicit hold")
	}
}

func TestThrottleSingleWindow(t *testing.T) {
	cfg, in := fixture()
	cfg.Accounts = cfg.Accounts[:1]
	p := New()
	now := time.Unix(1800000000, 0)
	p.now = func() time.Time { return now }
	a := acquire(t, p, cfg, in, nil, 200)
	b := acquire(t, p, cfg, in, nil, 200)
	c := acquire(t, p, cfg, in, nil, 200)
	target := scope{"a", "demo/one"}
	end := now.Add(time.Minute)
	a.Release(429)
	now = now.Add(time.Second)
	b.Release(200)
	c.Release(429)
	if !p.cooldown[target].Equal(end) {
		t.Fatal("burst escalated or extended the cooldown")
	}
	now = end
	acquire(t, p, cfg, in, nil, 200).Release(429)
	if p.cooldown[target].Sub(now) != 2*time.Minute {
		t.Fatal("late success reset a newer throttle")
	}
}

func TestAccountMaxConcurrentCap(t *testing.T) {
	cfg, in := fixture()
	cfg.AccountLimit = 0
	cfg.WaitMS = 50
	cfg.Accounts = cfg.Accounts[:1]
	cfg.Accounts[0].MaxConcurrent = 2
	p := New()
	a := acquire(t, p, cfg, in, nil, 200)
	b := acquire(t, p, cfg, in, nil, 200)
	defer a.Release(200)
	defer b.Release(200)
	_, code, err := p.AcquireLive(context.Background(), func() (Config, Input, error) { return cfg, in, nil }, nil)
	if code != 429 || err == nil {
		t.Fatalf("expected 429 under per-account MaxConcurrent=2, got code=%d err=%v", code, err)
	}
}

func TestAllCoolingFastFail(t *testing.T) {
	cfg, in := fixture()
	cfg.WaitMS = 5000
	p := New()
	now := time.Unix(1800000000, 0)
	p.now = func() time.Time { return now }
	p.CooldownAccount("a", 2*time.Hour)
	p.CooldownAccount("b", 2*time.Hour)
	start := time.Now()
	_, code, err := p.AcquireLive(context.Background(), func() (Config, Input, error) { return cfg, in, nil }, nil)
	elapsed := time.Since(start)
	var coolErr *CooldownError
	if code != 429 || !errors.As(err, &coolErr) || coolErr.RetryAfter < time.Hour || elapsed > time.Second {
		t.Fatalf("expected fast 429 CooldownError, got code=%d err=%v elapsed=%v", code, err, elapsed)
	}
}

func TestFairSkipsHourlyBlockedWaiter(t *testing.T) {
	cfg, in := fixture()
	cfg.Accounts[0].Models = []string{"demo/one"}
	cfg.Accounts[0].HourlyLimit = 1
	cfg.Accounts[1].Models = []string{"demo/two"}
	cfg.Keys = []Key{
		{ID: "k1", Secret: "one", Enabled: true, Accounts: []string{"a"}},
		{ID: "k2", Secret: "two", Enabled: true, Accounts: []string{"b"}},
	}
	cfg.WaitMS = 5000
	cfg.AccountLimit = 0
	p := New()
	now := time.Unix(1800000000, 0)
	p.now = func() time.Time { return now }
	// Account "a" is at its hourly cap with 10ms left, so its waiter stays
	// queued instead of fast-failing with HourlyLimitError.
	p.hourly["a"] = []time.Time{now.Add(-hourlyWindow + 10*time.Millisecond)}

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	first := in
	first.Secret, first.Model = "one", "demo/one"
	done := make(chan struct{})
	go func() {
		defer close(done)
		l, _, _ := p.Acquire(ctx, cfg, first, nil)
		if l != nil {
			l.Release(200)
		}
	}()
	waitCounts(t, p, 1, 0)

	second := in
	second.Secret, second.Model = "two", "demo/two"
	fast := cfg
	fast.WaitMS = 50
	start := time.Now()
	l := acquire(t, p, fast, second, nil, 200)
	if l.Account.UID != "b" {
		t.Fatalf("got account %s, want b", l.Account.UID)
	}
	if elapsed := time.Since(start); elapsed > time.Second {
		t.Fatalf("healthy request was blocked by hourly-capped waiter: %v", elapsed)
	}
	l.Release(200)
	cancel()
	<-done
	waitCounts(t, p, 0, 0)
}

func TestCooldownAccountAppliesAcrossModels(t *testing.T) {
	cfg, in := fixture()
	cfg.WaitMS = 10
	cfg.Accounts = cfg.Accounts[:1]
	cfg.Accounts[0].Models = []string{"demo/one", "demo/two"}
	p := New()
	now := time.Unix(1800000000, 0)
	p.now = func() time.Time { return now }
	p.CooldownAccount("a", 2*time.Hour)
	in.Model = "demo/two"
	_, code, err := p.AcquireLive(context.Background(), func() (Config, Input, error) { return cfg, in, nil }, nil)
	var coolErr *CooldownError
	if code != 429 || !errors.As(err, &coolErr) {
		t.Fatalf("expected CooldownError across models, got code=%d err=%v", code, err)
	}
}
