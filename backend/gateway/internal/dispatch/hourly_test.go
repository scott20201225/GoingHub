package dispatch

import (
	"testing"
	"time"
)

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
