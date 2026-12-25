package dispatch

import (
	"context"
	"crypto/sha256"
	"testing"
	"time"
)

func acquireSession(t *testing.T, p *Pool, c Config, in Input, wantUID string) *Lease {
	t.Helper()
	l, status, err := p.Acquire(context.Background(), c, in, nil)
	if status != 200 || err != nil || l == nil {
		t.Fatalf("acquire failed: status=%d err=%v", status, err)
	}
	if l.Account.UID != wantUID {
		l.Release(0)
		t.Fatalf("acquire picked %s, want %s", l.Account.UID, wantUID)
	}
	return l
}

func TestSessionFailedRetriesDoNotDisplaceWarmAccount(t *testing.T) {
	c, in := fixture()
	c3 := c.Accounts[1]
	c3.UID = "c"
	c.Accounts = append(c.Accounts, c3)
	p := New()
	now := time.Unix(10000, 0)
	p.now = func() time.Time { return now }
	in.Session = "conversation-1"

	// Turn N-1: account a serves the session successfully -> warm front [a].
	acquireSession(t, p, c, in, "a").Release(200)

	// Turn N: a returns 429, retry 1 picks cold b and fails 503, retry 2 picks cold c and fails 503.
	acquireSession(t, p, c, in, "a").Release(429)
	in.Exclude = []string{"a"}
	acquireSession(t, p, c, in, "b").Release(503)
	in.Exclude = []string{"a", "b"}
	acquireSession(t, p, c, in, "c").Release(503)

	// Client retries 70s later: every cooldown (429=60s, 503=3s) and degradedUntil (30s) has expired.
	now = now.Add(70 * time.Second)
	in.Exclude = nil
	l := acquireSession(t, p, c, in, "a")
	l.Release(200)
}

func TestSessionDemoteKeepsOtherWarmAccounts(t *testing.T) {
	c, in := fixture()
	d := c.Accounts[1]
	d.UID = "d"
	cold := c.Accounts[1]
	cold.UID = "cold"
	cold.Priority = 100
	c.Accounts = append(c.Accounts, d, cold)
	p := New()
	in.Session = "conversation-warm-peers"

	// Warm history [a, d]: d used earlier, a most recently.
	in.Exclude = []string{"a", "b", "cold"}
	acquireSession(t, p, c, in, "d").Release(200)
	in.Exclude = []string{"b", "cold", "d"}
	acquireSession(t, p, c, in, "a").Release(200)
	in.Exclude = nil

	// a fails 503: demote must drop only a and keep warm peer d, not unbind the whole session.
	l := acquireSession(t, p, c, in, "a")
	l.Release(503)

	id := sessionID{key: "k", realm: in.Realm, digest: sha256.Sum256([]byte(in.Session))}
	e := p.sessions[id]
	if e == nil {
		t.Fatal("demote wiped the whole session instead of keeping warm peer d")
	}
	entries := e.Value.(*history).entries
	if len(entries) != 1 || entries[0].uid != "d" {
		t.Fatalf("after a failed, warm entries=%+v, want only d", entries)
	}
	// Next pick with a excluded should choose warm peer d over higher-priority cold account.
	in.Exclude = []string{"a"}
	l2 := acquireSession(t, p, c, in, "d")
	l2.Release(200)
}

func TestSessionNeutralReleaseDoesNotBind(t *testing.T) {
	c, in := fixture()
	p := New()
	in.Session = "neutral-session"

	// First admission released with 0 (request never attempted upstream).
	l, status, err := p.Acquire(context.Background(), c, in, nil)
	if status != 200 || err != nil {
		t.Fatalf("acquire failed: %d %v", status, err)
	}
	first := l.Account.UID
	l.Release(0)

	other := "b"
	if first == "b" {
		other = "a"
	}
	c.Accounts[0].Priority, c.Accounts[1].Priority = 0, 0
	for i := range c.Accounts {
		if c.Accounts[i].UID == other {
			c.Accounts[i].Priority = 100
		}
	}
	// Neutral release must not have bound `first` in session history, so priority 100 peer wins.
	acquireSession(t, p, c, in, other).Release(200)
}

func TestSessionClientAbortAnd400KeepWarmAffinity(t *testing.T) {
	for _, st := range []int{499, 400} {
		c, in := fixture()
		p := New()
		in.Session = "abort-vs-fault"
		// Establish warm history [a].
		acquireSession(t, p, c, in, "a").Release(200)
		// Make cold b much higher priority: only warm affinity can keep a chosen.
		for i := range c.Accounts {
			if c.Accounts[i].UID == "b" {
				c.Accounts[i].Priority = 100
			}
		}
		// Also verify binding via first-frame BindSession then 499/400 (client stops mid-stream).
		l := acquireSession(t, p, c, in, "a")
		l.BindSession()
		l.Release(st)
		acquireSession(t, p, c, in, "a").Release(200)
		// And without BindSession (pre-header 400 / 499): must not bind b or evict a.
		l2 := acquireSession(t, p, c, in, "a")
		l2.Release(st)
		acquireSession(t, p, c, in, "a").Release(200)
	}
}

func TestSessionAbortAnd400KeepNewSessionCreditExemption(t *testing.T) {
	for _, st := range []int{499, 400, 200} {
		c, in := fixture()
		remain := 20.0
		g := &CreditGuard{Remain: &remain, Reserve: 2, NewSession: 10, Precheck: true, Cost: 5}
		c.Accounts[0].Guard = g // account a
		c.Accounts = c.Accounts[:1]
		p := New()
		in.Session = "low-balance-bound"
		in.Cost = 5
		acquireSession(t, p, c, in, "a").Release(200)

		// Balance drops to 10: an unbound session would now fail NewSession floor (10 > 10 false).
		*g.Remain = 10
		l := acquireSession(t, p, c, in, "a")
		l.Release(st)
		l2, status, err := p.Acquire(context.Background(), c, in, nil)
		if status != 200 || err != nil || l2 == nil {
			t.Fatalf("Release(%d) lost bound NewSession exemption: status=%d err=%v", st, status, err)
		}
		l2.Release(200)
	}
}

func TestSessionBindSessionDuringInFlightStream(t *testing.T) {
	// 1) Concurrent same-session request while first stream still in flight after first frame.
	c, in := fixture()
	c.Accounts[0].MaxConcurrent, c.Accounts[1].MaxConcurrent = 4, 4
	c.Accounts[1].Priority = 100
	c.AccountLimit, c.WaitMS = 4, 20
	p := New()
	in.Session = "live-stream"
	inOnlyA := in
	inOnlyA.Exclude = []string{"b"}
	l1 := acquireSession(t, p, c, inOnlyA, "a")
	defer l1.Release(200)
	l1.BindSession() // first upstream frame emitted, lease not yet released
	l2 := acquireSession(t, p, c, in, "a")
	l2.Release(0)

	// 2) CarryFrom inherits warm account while source stream still in flight.
	inOld := in
	inOld.Session = "live-carry-src"
	inOld.Exclude = []string{"b"}
	lc := acquireSession(t, p, c, inOld, "a")
	lc.BindSession()
	inNext := in
	inNext.Session = "live-stream-extended"
	inNext.CarryFrom = "live-carry-src"
	lcOut := acquireSession(t, p, c, inNext, "a")
	lcOut.Release(0)
	lc.Release(200)

	// 3) NewSession credit guard sees bound session during in-flight hold.
	singleC, singleIn := fixture()
	singleC.Accounts[0].MaxConcurrent = 4
	singleC.Accounts = singleC.Accounts[:1]
	singleC.AccountLimit, singleC.WaitMS = 4, 20
	remain := 20.0
	g := &CreditGuard{Remain: &remain, Reserve: 2, NewSession: 10, Precheck: true, Cost: 5}
	singleC.Accounts[0].Guard = g
	sp := New()
	singleIn.Session = "live-credit-hold"
	singleIn.Cost = 5
	holdLease := acquireSession(t, sp, singleC, singleIn, "a")
	defer holdLease.Release(200)
	*g.Remain = 14 // balance-held = 14-5 = 9 <= NewSession=10
	holdLease.BindSession()
	concurrent := acquireSession(t, sp, singleC, singleIn, "a")
	concurrent.Release(0)
}
