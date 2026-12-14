package dispatch

import (
	"testing"
	"time"
)

func TestPendingVideoReducesChatHeadroom(t *testing.T) {
	p, c, in, g := guarded(150)
	g.Reserve = 100
	in.Cost = 25
	a := c.Accounts[0]
	p.TrackVideo(a.UID, "job", 30, p.now().Add(time.Hour))
	p.TrackVideo(a.UID, "job", 30, p.now().Add(time.Hour))
	if s := p.CreditSnapshot(c.Accounts)[a.UID]; s.Held != 30 {
		t.Fatal(s)
	}
	if ok, _ := p.creditReady(&a, creditInput(in, sessionID{}), p.now()); ok {
		t.Fatal("chat would spend pending video funds")
	}
	p.FinishVideo(a, "job", 20)
	p.FinishVideo(a, "job", 20)
	if s := p.CreditSnapshot(c.Accounts)[a.UID]; s.Held != 0 {
		t.Fatal(s)
	}
	l := acquire(t, p, c, in, nil, 200)
	l.Release(200)
	in.Cost = 31
	acquire(t, p, c, in, nil, 503)
}

func TestCreditSnapshotExhaustedBoundAccount(t *testing.T) {
	p, c, _, g := guarded(0)
	g.NewSession = 10
	if s := p.CreditSnapshot(c.Accounts)[c.Accounts[0].UID]; s.State != "blocked" {
		t.Fatal(s)
	}
}
