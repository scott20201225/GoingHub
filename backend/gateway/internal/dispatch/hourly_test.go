package dispatch

import (
	"context"
	"errors"
	"sync/atomic"
	"testing"
	"time"
)

func TestHourlyLimitReturnsDistinctError(t *testing.T) {
	p := New()
	now := time.Now()
	p.now = func() time.Time { return now }
	p.noteHourly("r-1", now.Add(-10*time.Minute))
	cfg := Config{
		Keys:     []Key{{ID: "k", Secret: "s", Enabled: true}},
		Accounts: []Account{{UID: "r-1", Realm: "raccoon", Enabled: true, URL: "http://127.0.0.1:9", HourlyLimit: 1}},
		WaitMS:   200,
	}
	_, code, err := p.Acquire(context.Background(), cfg, Input{Secret: "s", Realm: "raccoon", Model: "sn-m"}, nil)
	var hourlyErr *HourlyLimitError
	if code != 429 || !errors.As(err, &hourlyErr) || hourlyErr.RetryAfter <= 0 {
		t.Fatalf("expected 429 HourlyLimitError, got code=%d err=%v", code, err)
	}
}

func TestAcquireLiveWaitsInitialPolicyUpdating(t *testing.T) {
	p := New()
	cfg := Config{
		Keys:     []Key{{ID: "k", Secret: "s", Enabled: true}},
		Accounts: []Account{{UID: "c-1", Realm: "codearts", Enabled: true, URL: "http://127.0.0.1:9"}},
		WaitMS:   500,
	}
	var ready atomic.Bool
	go func() {
		time.Sleep(40 * time.Millisecond)
		p.Publish(func() { ready.Store(true) })
	}()
	lease, code, err := p.AcquireLive(context.Background(), func() (Config, Input, error) {
		if !ready.Load() {
			return Config{}, Input{}, ErrPolicyUpdating
		}
		return cfg, Input{Secret: "s", Realm: "codearts", Model: "m"}, nil
	}, nil)
	if err != nil || code != 200 || lease == nil {
		t.Fatalf("expected lease after policy publication, got code=%d err=%v", code, err)
	}
	lease.Release(200)
}

func TestHourlyRollingBudgetAndExpiry(t *testing.T) {
	p := New()
	base := time.Now().Add(-90 * time.Minute)
	p.now = func() time.Time { return base }
	p.noteHourly("u", base)
	p.noteHourly("u", base.Add(30*time.Minute))
	if got := p.hourlyCount("u", base.Add(61*time.Minute)); got != 1 {
		t.Fatalf("expired calls must leave the window, got %d", got)
	}
	ok, wake := p.hourlyAvailable("u", 1, base.Add(61*time.Minute))
	if ok || wake <= 0 {
		t.Fatalf("a full account must report a wake time, ok=%v wake=%v", ok, wake)
	}
	ok, _ = p.hourlyAvailable("u", 1, base.Add(61*time.Minute))
	if ok {
		t.Fatal("still inside the window")
	}
	ok, _ = p.hourlyAvailable("u", 1, base.Add(91*time.Minute))
	if !ok {
		t.Fatal("budget must reopen after the window slides past")
	}
	ok, _ = p.hourlyAvailable("u", 0, base.Add(61*time.Minute))
	if !ok {
		t.Fatal("limit 0 disables the budget")
	}
}
