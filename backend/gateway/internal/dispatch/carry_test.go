package dispatch

import (
	"crypto/sha256"
	"testing"
	"time"
)

func TestCarryCopiesWarmRanking(t *testing.T) {
	p := New()
	now := time.Unix(1000, 0)
	from := sessionID{key: "k", realm: "cn", digest: sha256.Sum256([]byte("pfx-old"))}
	to := sessionID{key: "k", realm: "cn", digest: sha256.Sum256([]byte("pfx-new"))}

	p.bind(from, "acct-1", now)
	p.carry(from, to, now)
	e := p.sessions[to]
	if e == nil {
		t.Fatal("carry did not create the extended session")
	}
	got := e.Value.(*history)
	if len(got.entries) != 1 || got.entries[0].uid != "acct-1" {
		t.Fatalf("unexpected carried entries: %+v", got.entries)
	}

	// An existing binding for the extended key must win over the carried one.
	p.bind(to, "acct-2", now)
	p.carry(from, to, now)
	got = p.sessions[to].Value.(*history)
	if got.entries[0].uid != "acct-2" {
		t.Fatalf("carry overwrote an existing binding: %+v", got.entries)
	}

	// Expired history is never carried.
	from2 := sessionID{key: "k", realm: "cn", digest: sha256.Sum256([]byte("pfx-expired"))}
	to2 := sessionID{key: "k", realm: "cn", digest: sha256.Sum256([]byte("pfx-target"))}
	p.bind(from2, "acct-1", now)
	p.carry(from2, to2, now.Add(3*time.Hour))
	if p.sessions[to2] != nil {
		t.Fatal("expired binding was carried")
	}
}
