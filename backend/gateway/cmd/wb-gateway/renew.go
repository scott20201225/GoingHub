package main

// Request renewal from the single account writer, never share refresh tokens
// across the process boundary. Bound retries and prefer the earliest expiry.
func (d *deepEngine) renewDue(p *deepPolicy, now int64) string {
	if !d.resident || len(p.Renew) == 0 {
		return ""
	}
	d.renewMu.Lock()
	defer d.renewMu.Unlock()
	if d.renewAfter == nil {
		d.renewAfter = make(map[string]int64)
	}
	for uid, t := range d.renewAfter {
		if now >= t {
			delete(d.renewAfter, uid)
		}
	}
	var best string
	var until int64
	for uid, expiry := range p.Renew {
		if expiry <= 0 || expiry > now+180 || d.renewAfter[uid] > now {
			continue
		}
		if best == "" || expiry < until || expiry == until && uid < best {
			best, until = uid, expiry
		}
	}
	if best != "" {
		d.renewAfter[best] = now + 90
	}
	return best
}
