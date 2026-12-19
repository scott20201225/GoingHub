package dispatch

import (
	"testing"
	"time"
)

func TestExpiryScheduleAndBinding(t *testing.T) {
	c, in := fixture()
	p := New()
	in.Session = "sticky"
	l := acquire(t, p, c, in, nil, 200)
	uid := l.Account.UID
	l.Release(200)
	for i := range c.Accounts {
		if c.Accounts[i].UID != uid {
			c.Accounts[i].Schedule = CreditSchedule{Until: time.Now().Unix() + 3600, Urgency: 10}
		}
	}
	l = acquire(t, p, c, in, nil, 200)
	if l.Account.UID != uid {
		t.Fatal("sticky lost")
	}
	l.Release(200)
	in.Session = ""
	l = acquire(t, p, c, in, nil, 200)
	if l.Account.UID == uid {
		t.Fatal("expiry ignored")
	}
	l.Release(200)
	c.Keys[0].Realm = "cn"
	c.Accounts[1].Realm = "intl"
	in.Realm = "intl"
	c.KeyFallback = map[string][]string{"cn": {"intl"}}
	l = acquire(t, p, c, in, nil, 200)
	if l.Account.Realm != "intl" {
		t.Fatal("preference ignored")
	}
	l.Release(200)
}

func TestExpiringTodayFirstHardRouting(t *testing.T) {
	c, in := fixture()
	p := New()
	in.Session = "sticky-today"
	first := acquire(t, p, c, in, nil, 200)
	stickyUID := first.Account.UID
	first.Release(200)

	now := time.Now().Unix()
	otherIdx := -1
	for i := range c.Accounts {
		if c.Accounts[i].UID != stickyUID {
			otherIdx = i
			c.Accounts[i].Schedule = CreditSchedule{TodayUntil: now + 600, TodayFirst: true}
		}
	}
	if otherIdx < 0 {
		t.Fatal("expected at least two accounts")
	}
	// Bypass sticky session when another account has today-expiring credits.
	picked := acquire(t, p, c, in, nil, 200)
	if picked.Account.UID != c.Accounts[otherIdx].UID {
		t.Fatalf("expected today-first account %s, got %s", c.Accounts[otherIdx].UID, picked.Account.UID)
	}
	picked.Release(200)

	// Once drained, sticky session should resume the original account.
	c.Accounts[otherIdx].Schedule = CreditSchedule{}
	resumed := acquire(t, p, c, in, nil, 200)
	if resumed.Account.UID != stickyUID {
		t.Fatalf("expected sticky account %s after drain, got %s", stickyUID, resumed.Account.UID)
	}
	resumed.Release(200)
}
