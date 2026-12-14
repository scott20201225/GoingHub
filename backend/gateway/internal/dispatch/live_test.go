package dispatch

import (
	"context"
	"sync/atomic"
	"testing"
	"time"
)

func waitCounts(t *testing.T, p *Pool, queued, active int) {
	t.Helper()
	deadline := time.Now().Add(time.Second)
	for {
		q, a := p.Counts()
		if q == queued && a == active {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("queued=%d active=%d; want %d %d", q, a, queued, active)
		}
		time.Sleep(time.Millisecond)
	}
}

func TestLiveDispatchLimits(t *testing.T) {
	for _, kind := range []string{"global", "account", "key"} {
		t.Run(kind, func(t *testing.T) {
			cfg, in := fixture()
			cfg.Accounts = cfg.Accounts[:1]
			cfg.WaitMS = 3000
			p := New()
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			// Even requests admitted without a limit must count after a reduction.
			first := acquire(t, p, cfg, in, nil, 200)
			second := acquire(t, p, cfg, in, nil, 200)
			defer first.Release(200)
			defer second.Release(200)
			var policy atomic.Pointer[Config]
			set := func(n int) {
				c := cfg
				c.Keys = []Key{cfg.Keys[0]}
				c.Keys[0].DailyTokens = 100
				switch kind {
				case "global":
					c.Limit = n
				case "account":
					c.AccountLimit = n
				case "key":
					c.Keys[0].Limit = n
				}
				p.Publish(func() { policy.Store(&c) })
			}
			set(2)
			checked := make(chan struct{}, 4)
			result := make(chan *Lease, 1)
			go func() {
				l, _, _ := p.AcquireLive(ctx, func() (Config, Input, error) { return *policy.Load(), in, nil }, func(string) (int64, float64, error) {
					checked <- struct{}{}
					return 0, 0, nil
				})
				result <- l
			}()
			waitCounts(t, p, 1, 2)
			<-checked
			set(1)
			first.Release(200)
			// Synchronize on the new snapshot's quota check. If it had granted on
			// the old policy, the waiter would already be holding a second slot.
			select {
			case <-checked:
			case <-time.After(time.Second):
				t.Fatal("no reload")
			}
			waitCounts(t, p, 1, 1)
			set(2)
			select {
			case l := <-result:
				if l == nil {
					t.Fatal("denied on raise")
				}
				waitCounts(t, p, 0, 2)
				l.Release(200)
			case <-time.After(time.Second):
				t.Fatal("limit increase did not wake waiter")
			}
			second.Release(200)
			waitCounts(t, p, 0, 0)
		})
	}
}

func TestLiveDispatchSnapshotRace(t *testing.T) {
	c, in := fixture()
	c.WaitMS = 2000
	p := New()
	held := acquire(t, p, c, in, nil, 200)
	defer held.Release(200)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	reading, proceed := make(chan struct{}), make(chan struct{})
	result := make(chan int, 1)
	var loads int
	go func() {
		l, status, _ := p.AcquireLive(ctx, func() (Config, Input, error) {
			loads++
			fresh := c
			if loads == 1 {
				close(reading)
				<-proceed
			} else {
				fresh.Limit = 1
			}
			return fresh, in, nil
		}, nil)
		l.Release(200)
		result <- status
	}()
	<-reading
	p.Publish(func() {})
	close(proceed)
	waitCounts(t, p, 1, 1)
	cancel()
	select {
	case status := <-result:
		if status != 499 {
			t.Fatal(status)
		}
	case <-time.After(time.Second):
		t.Fatal("cancellation stuck")
	}
	waitCounts(t, p, 0, 1)
}

func TestLiveDispatchRevocation(t *testing.T) {
	cfg, in := fixture()
	cfg.Limit = 1
	cfg.WaitMS = 2000
	p := New()
	held := acquire(t, p, cfg, in, nil, 200)
	defer held.Release(200)
	result := make(chan int, 1)
	var revoked atomic.Bool
	go func() {
		l, status, _ := p.AcquireLive(context.Background(), func() (Config, Input, error) {
			c := cfg
			if revoked.Load() {
				c.Keys = nil
			}
			return c, in, nil
		}, nil)
		l.Release(200)
		result <- status
	}()
	waitCounts(t, p, 1, 1)
	p.Publish(func() { revoked.Store(true) })
	select {
	case status := <-result:
		if status != 401 {
			t.Fatal(status)
		}
	case <-time.After(time.Second):
		t.Fatal("revocation did not wake")
	}
	waitCounts(t, p, 0, 1)
}

func TestLiveDispatchTimeoutAndUnlimited(t *testing.T) {
	for _, unlimited := range []bool{false, true} {
		c, in := fixture()
		c.Limit = 1
		c.WaitMS = 150
		p := New()
		held := acquire(t, p, c, in, nil, 200)
		var updated atomic.Bool
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		done := make(chan int, 1)
		go func() {
			l, status, _ := p.AcquireLive(ctx, func() (Config, Input, error) {
				next := c
				if updated.Load() {
					next.WaitMS = 5000
					if unlimited {
						next.Limit = 0
					}
				}
				return next, in, nil
			}, nil)
			l.Release(200)
			done <- status
		}()
		waitCounts(t, p, 1, 1)
		p.Publish(func() { updated.Store(true) })
		select {
		case status := <-done:
			if unlimited && status != 200 || !unlimited && status != 429 {
				t.Fatalf("unlimited=%v status=%d", unlimited, status)
			}
		case <-time.After(time.Second):
			t.Fatal("reload extended wait deadline")
		}
		waitCounts(t, p, 0, 1)
		held.Release(200)
	}
}

func TestLiveWaitThroughIntermediateRevision(t *testing.T) {
	cfg, in := fixture()
	cfg.Limit, cfg.WaitMS = 1, 2500
	p := New()
	held := acquire(t, p, cfg, in, nil, 200)
	defer held.Release(200)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var state atomic.Int32
	seen := make(chan struct{}, 1)
	result := make(chan int, 1)
	go func() {
		lease, status, _ := p.AcquireLive(ctx, func() (Config, Input, error) {
			c := cfg
			switch state.Load() {
			case 1:
				seen <- struct{}{}
				return Config{}, Input{}, ErrPolicyUpdating
			case 2:
				c.Limit = 2
				c.Keys = nil
			}
			return c, in, nil
		}, nil)
		if lease != nil {
			lease.Release(200)
		}
		result <- status
	}()
	waitCounts(t, p, 1, 1)
	p.Publish(func() { state.Store(1) })
	select {
	case <-seen:
	case <-time.After(time.Second):
		t.Fatal("no intermediate reload")
	}
	p.Publish(func() { state.Store(2) })
	select {
	case status := <-result:
		if status != 401 {
			t.Fatalf("did not honor final revocation: %d", status)
		}
	case <-time.After(time.Second):
		t.Fatal("waiter did not wake")
	}
	waitCounts(t, p, 0, 1)
}
