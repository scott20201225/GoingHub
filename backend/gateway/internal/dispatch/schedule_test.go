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
