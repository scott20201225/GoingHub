package dispatch

import (
	"container/list"
	"time"
)

// Each nonempty key gets one turn per round. Within a key, preserve arrival
// order among runnable requests. A throttled model or an unavailable account
// must not block an unrelated request that could use a different slot.
type keyQueue struct {
	id       string
	requests list.List
}

type waiter struct {
	credit              creditRequest
	input               Input
	session             sessionID
	group, node         *list.Element
	revision            uint64
	model               string
	realm               string
	slowMode            SlowModeConfig
	limit, accountLimit int
	candidates          []Account
}

func (p *Pool) enqueue(w *waiter, key string) {
	for e := p.round.Front(); e != nil; e = e.Next() {
		if e.Value.(*keyQueue).id == key {
			w.group = e
			break
		}
	}
	if w.group == nil {
		w.group = p.round.PushBack(&keyQueue{id: key})
	}
	w.node = w.group.Value.(*keyQueue).requests.PushBack(w)
	p.queued++
}

// Called with mu held. Only a successful reservation spends the key's turn.
func (p *Pool) dequeue(w *waiter, granted bool) {
	group := w.group.Value.(*keyQueue)
	group.requests.Remove(w.node)
	p.queued--
	if group.requests.Len() == 0 {
		p.round.Remove(w.group)
	} else if granted {
		p.round.MoveToBack(w.group)
	}
	w.group, w.node = nil, nil
	if p.queued != 0 {
		p.notifyLocked()
	}
}

func (p *Pool) turn(self *waiter, now time.Time) bool {
	for g := p.round.Front(); g != nil; g = g.Next() {
		group := g.Value.(*keyQueue)
		for e := group.requests.Front(); e != nil; e = e.Next() {
			w := e.Value.(*waiter)
			if w == self {
				return true
			}
			if w.revision != p.revision || w.limit > 0 && p.keys[group.id] >= w.limit {
				continue
			}
			if w.slowMode.Active(w.realm) {
				rkey := w.realm
				if rkey != "" {
					pinned := p.slowActive[rkey]
					pinnedUsable := false
					for i := range w.candidates {
						a := &w.candidates[i]
						if a.UID != pinned {
							continue
						}
						limited, _, _ := p.slowAccountLimited(a, w.input, w.session, now)
						if !limited {
							pinnedUsable = true
							accLimit := w.slowMode.EffectiveLimit(w.accountLimit, a.MaxConcurrent)
							if p.accounts[a.UID] < accLimit {
								return false
							}
						}
						break
					}
					if pinnedUsable {
						// Waiter is locked to the busy pinned account: do not block other realms.
						continue
					}
				}
			}
			for i := range w.candidates {
				a := &w.candidates[i]
				accLimit := effectiveAccountLimit(w.accountLimit, a.MaxConcurrent)
				if w.slowMode.Active(w.realm) {
					accLimit = w.slowMode.EffectiveLimit(w.accountLimit, a.MaxConcurrent)
				}
				if a.Expires != 0 && a.Expires <= now.Unix() || accLimit > 0 && p.accounts[a.UID] >= accLimit {
					continue
				}
				if a.Guard != nil {
					if ready, _ := p.creditReady(a, w.credit, now); !ready {
						continue
					}
				}
				if ok, _ := p.hourlyAvailable(a.UID, a.HourlyLimit, now); !ok {
					continue
				}
				if !p.holdUntil(a.UID, w.model).After(now) {
					return false
				}
			}
		}
	}
	return true
}

func (p *Pool) holdUntil(uid, model string) time.Time {
	until := p.cooldown[scope{uid: uid}]
	if m := p.cooldown[scope{uid, model}]; m.After(until) {
		return m
	}
	return until
}
