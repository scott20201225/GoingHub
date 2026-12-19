package dispatch

import (
	"slices"
	"strings"
	"time"
)

// CreditGuard is an immutable, already resolved per-account policy. All
// amounts are provider credits. Updated is the balance snapshot in Unix seconds.
type CreditGuard struct {
	Remain     *float64 `json:"remain"`
	Reserve    float64  `json:"reserve"`
	NewSession float64  `json:"new_session"`
	Precheck   bool     `json:"precheck"`
	StaleHours int      `json:"stale_hours"`
	Updated    float64  `json:"updated"`
	FreeModels []string `json:"free_models"`
	Spent      float64  `json:"spent"`
	Cost       float64  `json:"-"`
}

func (g *CreditGuard) clone() *CreditGuard {
	if g == nil {
		return nil
	}
	c := *g
	c.FreeModels = slices.Clone(g.FreeModels)
	if g.Remain != nil {
		v := *g.Remain
		c.Remain = &v
	}
	return &c
}

type creditRequest struct {
	id                         sessionID
	model                      string
	cost                       float64
	session, skipSession, skip bool
}

func creditInput(in Input, id sessionID) creditRequest {
	return creditRequest{id: id, model: in.Model, cost: in.Cost, session: in.Session != "", skipSession: in.SkipSessionGuard, skip: in.SkipCreditGuard}
}

func (g *CreditGuard) Applies(model string, skip bool) bool {
	if g == nil || skip || (g.Reserve == 0 && g.NewSession == 0 && !g.Precheck && g.StaleHours == 0) {
		return false
	}
	for _, m := range g.FreeModels {
		if strings.EqualFold(strings.TrimSpace(m), model) {
			return false
		}
	}
	return true
}

// All balance and hold operations run under Pool.mu. A balance refresh
// replaces settled usage but never cancels outstanding account reservations.
type creditBalance struct {
	videos                map[string]pendingCredit
	updated, remain       float64
	local, recorded, held float64
	active                int
}

func (b *creditBalance) observe(g *CreditGuard) {
	if b.updated != g.Updated || (g.Updated == 0 && b.remain != *g.Remain) {
		b.updated, b.remain = g.Updated, *g.Remain
		b.local, b.recorded = g.Spent, g.Spent
	}
	// Ledger refreshes can include already settled leases, or even arrive
	// between durable commit and SettleCredits. Never add both totals.
	b.recorded = max(b.recorded, g.Spent)
	if b.active == 0 {
		b.local = max(b.local, b.recorded)
	}
}

func (g *CreditGuard) known(now time.Time) bool {
	return g.Remain != nil && finite(g.Updated) && g.Updated <= float64(now.Unix())+float64(now.Nanosecond())/1e9
}

// The second result distinguishes a temporary hold from a hard rejection.
func (p *Pool) creditReady(a *Account, r creditRequest, now time.Time) (bool, bool) {
	g := a.Guard
	if !g.Applies(r.model, r.skip) {
		return true, false
	}
	if !finite(g.Reserve) || !finite(g.NewSession) || !finite(g.Spent) || g.StaleHours < 0 {
		return false, false
	}
	if !g.known(now) {
		return g.StaleHours == 0 && g.Reserve == 0, false
	}
	if g.StaleHours > 0 && (g.Updated == 0 || float64(now.Unix())+float64(now.Nanosecond())/1e9-g.Updated > float64(g.StaleHours)*3600) {
		return false, false
	}
	cost := 0.0
	if g.Precheck {
		if !finite(r.cost) || !finite(g.Cost) {
			return false, false
		}
		cost = max(r.cost, g.Cost)
	}
	if !finite(*g.Remain) {
		return false, false
	}
	spent, held := g.Spent, 0.0
	if b := p.credits[a.UID]; b != nil {
		if g.Updated < b.updated {
			return false, false
		}
		b.observe(g)
		spent, held = max(b.local, b.recorded), b.held+b.videoHeld(now)
	}
	balance := *g.Remain - spent
	floor := g.Reserve
	if a.Schedule.TodayFirst && a.Schedule.TodayUntil > now.Unix() && balance-held > 0 {
		floor = 0
	}
	if !r.skipSession && g.NewSession > floor && balance-held <= g.NewSession {
		bound := false
		if e := p.sessions[r.id]; r.session && e != nil {
			for _, entry := range e.Value.(*history).entries {
				if entry.uid == a.UID && entry.until.After(now) {
					bound = true
					break
				}
			}
		}
		if !bound {
			floor = g.NewSession
		}
	}
	fits := func(v float64) bool {
		checkFloor := floor > 0 || (g.NewSession > 0 && !r.skipSession)
		return (!checkFloor || v > floor) && (cost == 0 || v-g.Reserve+1e-9 >= cost)
	}
	ready := fits(balance - held)
	return ready, !ready && held > 0 && fits(balance)
}

type creditHold struct {
	pool    *Pool
	balance *creditBalance
	cost    float64
	done    bool
}

func (p *Pool) reserveCredit(a Account, in Input, now time.Time) *creditHold {
	g := a.Guard
	if !g.Applies(in.Model, in.SkipCreditGuard) || !g.known(now) {
		return nil
	}
	if p.credits == nil {
		p.credits = make(map[string]*creditBalance)
	}
	b := p.credits[a.UID]
	if b == nil {
		b = &creditBalance{}
		p.credits[a.UID] = b
	}
	b.observe(g)
	h := &creditHold{pool: p, balance: b}
	if g.Precheck {
		h.cost = max(in.Cost, g.Cost)
	}
	b.held += h.cost
	b.active++
	return h
}

func (h *creditHold) finish(actual float64) bool {
	if h == nil || h.done {
		return false
	}
	h.done = true
	b := h.balance
	b.held = max(0, b.held-h.cost)
	b.active--
	b.local += actual
	if b.active == 0 {
		b.held = 0
		b.local = max(b.local, b.recorded)
	}
	return true
}

// SettleCredits replaces this lease's hold with actual provider credits.
// Call before Release. Copies share the same once-only settlement.
func (l *Lease) SettleCredits(actual float64) {
	if l == nil || l.credit == nil || !finite(actual) {
		return
	}
	h := l.credit
	p := h.pool
	p.mu.Lock()
	defer p.mu.Unlock()
	if h.finish(actual) && p.queued > 0 {
		p.notifyLocked()
	}
}
