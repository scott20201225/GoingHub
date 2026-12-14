package ledger

import (
	"fmt"
	"testing"
	"time"
)

func TestGroupedDurability(t *testing.T) {
	s := open(t, setup(t), "group")
	// Force 40 pending reservations, including one duplicate, across the batch boundary.
	s.mu.Lock()
	done := make(chan error, 40)
	for i := 0; i < 40; i++ {
		id := fmt.Sprintf("group-%d", i%39)
		go func() { done <- s.Begin(id) }()
	}
	deadline := time.Now().Add(5 * time.Second)
	for {
		s.group.mu.Lock()
		n := len(s.group.pending)
		s.group.mu.Unlock()
		if n == 40 {
			break
		}
		if time.Now().After(deadline) {
			s.mu.Unlock()
			t.Fatal("not queued")
		}
		time.Sleep(time.Millisecond)
	}
	s.mu.Unlock()
	duplicates := 0
	for i := 0; i < 40; i++ {
		err := <-done
		if err == ErrDuplicate {
			duplicates++
		} else {
			must(t, err)
		}
	}
	if duplicates != 1 {
		t.Fatal(duplicates)
	}
	counts(t, s, 39, 0)
	for i := 0; i < 39; i++ {
		id := fmt.Sprintf("group-%d", i)
		go func() { done <- s.Commit(id, row()) }()
	}
	for i := 0; i < 39; i++ {
		must(t, <-done)
	}
	counts(t, s, 0, 0)
	n, _, err := s.Quota("k1", 0)
	must(t, err)
	if n != 39*7 {
		t.Fatal(n)
	}
}
