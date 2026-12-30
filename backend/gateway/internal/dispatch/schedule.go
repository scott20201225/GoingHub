package dispatch

import "time"

type CreditSchedule struct {
	Until                     int64
	TodayUntil                int64
	SoonestUntil              int64
	TodayFirst                bool
	ShareCap, Urgency, Weight int
}
type expiryPick struct {
	at         time.Time
	uid, realm string
}

// Called with Pool.mu held, only for an available grant. A share cap
// must never leave a ready pool idle.
func (p *Pool) expiryCandidates(accounts []*Account, now time.Time) []*Account {
	for len(p.expiry) > 0 && !p.expiry[0].at.After(now.Add(-time.Minute)) {
		p.expiry = p.expiry[1:]
	}
	if len(accounts) < 2 || len(p.expiry) == 0 {
		return accounts
	}
	counts := map[string]int{}
	total := 0
	for _, e := range p.expiry {
		if e.realm == accounts[0].Realm {
			counts[e.uid]++
			total++
		}
	}
	var allowed []*Account
	for _, a := range accounts {
		cap := a.Schedule.ShareCap
		if cap <= 0 || (counts[a.UID]+1)*100 <= cap*(total+1) {
			allowed = append(allowed, a)
		}
	}
	if len(allowed) > 0 {
		return allowed
	}
	return accounts
}
