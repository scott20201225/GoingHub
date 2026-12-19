package dispatch

import (
	"bytes"
	"context"
	"encoding/json"
	"strings"
	"testing"
	"time"
)

func TestCooldownSnapshot(t *testing.T) {
	c, in := fixture()
	now := time.Unix(1920000000, 0)
	p := New()
	p.now = func() time.Time { return now }
	a := acquire(t, p, c, in, nil, 200)
	a.Release(429)
	b := acquire(t, p, c, in, nil, 200)
	b.Release(503)
	raw := p.SnapshotCooldown()
	if !bytes.Equal(raw, p.SnapshotCooldown()) || bytes.Contains(raw, []byte(in.Secret)) || bytes.Contains(raw, []byte("Authorization")) {
		t.Fatal("unstable or sensitive snapshot")
	}
	next := New()
	next.now = p.now
	if err := next.RestoreCooldown(raw); err != nil {
		t.Fatal(err)
	}
	acquire(t, next, c, in, nil, 429)
	now = now.Add(4 * time.Second)
	l := acquire(t, next, c, in, nil, 200)
	if l.Account.UID != b.Account.UID {
		t.Fatal("lost model-specific cooldown")
	}
	l.Release(200)
	now = now.Add(time.Minute)
	if err := next.RestoreCooldown(raw); err != nil || string(next.SnapshotCooldown()) != `{"version":1,"entries":[]}` {
		t.Fatal("resurrected expired holds")
	}
}

func TestHoldUntilPreservesExactUpstreamReset(t *testing.T) {
	now := time.Unix(1920000000, 0)
	p := New()
	p.now = func() time.Time { return now }
	c, in := fixture()
	c.Accounts = c.Accounts[:1]
	in.Model = "DeepSeek/Flash"
	in.Realm = "cn"
	lease := acquire(t, p, c, in, nil, 200)
	reset := now.Add(17*time.Hour + 23*time.Minute)
	p.HoldUntil("a", "DeepSeek/Flash", reset)
	lease.Release(429)
	var snapshot cooldownFile
	if err := json.Unmarshal(p.SnapshotCooldown(), &snapshot); err != nil {
		t.Fatal(err)
	}
	if len(snapshot.Entries) != 1 || snapshot.Entries[0].UID != "a" || snapshot.Entries[0].Model != "deepseek/flash" || snapshot.Entries[0].UntilMS != reset.UnixMilli() {
		t.Fatalf("upstream reset was changed: %+v", snapshot.Entries)
	}
	original := p.SnapshotCooldown()
	lease, status, err := p.Acquire(context.Background(), c, in, nil)
	if lease != nil || status != 429 || err == nil {
		t.Fatalf("held account admitted: %v %d %v", lease, status, err)
	}
	if err := p.RestoreCooldown(original); err != nil || !bytes.Equal(original, p.SnapshotCooldown()) {
		t.Fatal("exact upstream reset did not survive snapshot restore")
	}
}

func TestCooldownRestoreAtomic(t *testing.T) {
	p := New()
	c, in := fixture()
	acquire(t, p, c, in, nil, 200).Release(429)
	original := p.SnapshotCooldown()
	for _, raw := range []string{"", "null", "{}",
		`{"version":2,"entries":[]}`,
		`{"version":1,"entries":null}`,
		`{"version":1,"entries":[{"uid":"b","model":"m","until_ms":2100000000000},{}]}`,
		`{"version":1,"entries":[{"uid":"b","model":"m","until_ms":2100000000000},{"uid":"b","model":"m","until_ms":2100000000000}]}`,
		strings.TrimSuffix(string(original), "}") + `,"extra":1}`,
	} {
		if p.RestoreCooldown([]byte(raw)) == nil || !bytes.Equal(original, p.SnapshotCooldown()) {
			t.Fatal("invalid state accepted or partially restored")
		}
	}
	if err := p.RestoreCooldown([]byte(`{"version":1,"entries":[]}`)); err != nil || !bytes.Equal(original, p.SnapshotCooldown()) {
		t.Fatal("restore cleared live cooldown")
	}
}
