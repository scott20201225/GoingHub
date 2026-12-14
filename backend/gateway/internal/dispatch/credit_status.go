package dispatch

import "time"

// CreditStatus is only exposed to the authenticated management worker.
// It carries no keys, headers, model history or conversation identifiers.
type CreditStatus struct {
	State string  `json:"state"`
	Held  float64 `json:"held"`
}

// CreditSnapshot reports paid-model eligibility before any specific prompt.
// Precheck uses the configured minimum, not a guess at the next model.
func (p *Pool) CreditSnapshot(accounts []Account) map[string]CreditStatus {
	result := make(map[string]CreditStatus)
	p.mu.Lock()
	defer p.mu.Unlock()
	now := p.now()
	for _, a := range accounts {
		g := a.Guard
		if g == nil {
			continue
		}
		row := CreditStatus{State: "normal"}
		if b := p.credits[a.UID]; b != nil {
			row.Held = b.held + b.videoHeld(now)
		}
		if g.StaleHours > 0 && (!g.known(now) || g.Updated == 0 || float64(now.UnixNano())/1e9-g.Updated > float64(g.StaleHours)*3600) {
			row.State = "stale"
		} else if ready, _ := p.creditReady(&a, creditRequest{skipSession: true}, now); !ready {
			row.State = "blocked"
		} else if ready, _ := p.creditReady(&a, creditRequest{}, now); !ready {
			row.State = "existing_only"
			if g.Reserve == 0 && g.NewSession > 0 && g.known(now) {
				b := p.credits[a.UID]
				spent := g.Spent
				if b != nil {
					spent = max(spent, b.local, b.recorded)
				}
				if *g.Remain-spent <= row.Held {
					row.State = "blocked"
				}
			}
		}
		result[a.UID] = row
	}
	return result
}

// An asynchronous video outlives its HTTP submission lease. Its durable
// reservation also reduces the headroom visible to Chat on the same account.
type pendingCredit struct {
	amount float64
	until  time.Time
}

func (b *creditBalance) videoHeld(now time.Time) float64 {
	var total float64
	for id, v := range b.videos {
		if now.Before(v.until) {
			total += v.amount
		} else {
			delete(b.videos, id)
		}
	}
	return total
}

func (p *Pool) TrackVideo(uid, id string, cost float64, until time.Time) {
	if p == nil || cost <= 0 || !finite(cost) {
		return
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.credits == nil {
		p.credits = make(map[string]*creditBalance)
	}
	b := p.credits[uid]
	if b == nil {
		b = &creditBalance{}
		p.credits[uid] = b
	}
	if b.videos == nil {
		b.videos = make(map[string]pendingCredit)
	}
	b.videos[id] = pendingCredit{cost, until}
}

func (p *Pool) FinishVideo(a Account, id string, actual float64) {
	if p == nil {
		return
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	b := p.credits[a.UID]
	if b == nil {
		return
	}
	if _, ok := b.videos[id]; !ok {
		return
	}
	delete(b.videos, id)
	if g := a.Guard; g != nil && g.known(p.now()) && finite(actual) && actual > 0 {
		if g.Updated >= b.updated {
			b.observe(g)
		}
		b.local += actual
	}
	if p.queued > 0 {
		p.notifyLocked()
	}
}
