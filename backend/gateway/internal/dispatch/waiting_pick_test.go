package dispatch

import (
	"strconv"
	"testing"
	"time"
)

func TestWaitingPick(t *testing.T) {
	p := New()
	now := time.Now()
	accounts := []Account{{UID: "ready", Weight: 3}, {UID: "cooling", Weight: 2}, {UID: "busy"}, {UID: "expired", Expires: now.Unix()}}
	p.accounts["busy"] = 1
	p.cooldown[scope{uid: "cooling"}] = now.Add(time.Second)
	input := Input{Model: "test"}
	a, wake, eligible := p.pick(accounts, input, sessionID{}, 1, now, false)
	if !eligible || a == nil || a.UID != "ready" || wake != time.Second || len(p.scores) != 0 {
		t.Fatalf("ready=%v wake=%v eligible=%v scores=%v", a, wake, eligible, p.scores)
	}
	a, wake, eligible = p.pick(accounts[1:], input, sessionID{}, 1, now, false)
	if !eligible || a != nil || wake != time.Second {
		t.Fatalf("blocked: ready=%v wake=%v eligible=%v", a, wake, eligible)
	}
	_, _, eligible = p.pick(accounts[3:], input, sessionID{}, 1, now, false)
	if eligible {
		t.Fatal("expired account still eligible")
	}
}

func BenchmarkWaitingPick(b *testing.B) {
	p := New()
	now := time.Now()
	accounts := make([]Account, 16)
	for i := range accounts {
		accounts[i] = Account{UID: strconv.Itoa(i), Weight: 2}
	}
	b.ResetTimer()
	for i := 0; i < b.N; i++ {
		p.pick(accounts, Input{Model: "test"}, sessionID{}, 1, now, false)
	}
}
