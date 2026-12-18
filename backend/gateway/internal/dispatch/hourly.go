package dispatch

import (
	"sort"
	"time"
)

const hourlyWindow = time.Hour

// hourlyCount reports how many successful upstream calls the account has
// already served inside the rolling window. Caller holds mu.
func (p *Pool) hourlyCount(uid string, now time.Time) int {
	cut := now.Add(-hourlyWindow)
	times := p.hourly[uid]
	keep := 0
	for keep < len(times) && !times[keep].After(cut) {
		keep++
	}
	if keep > 0 {
		copy(times, times[keep:])
		times = times[:len(times)-keep]
	}
	p.hourly[uid] = times
	return len(times)
}

// hourlyAvailable reports whether picking this account keeps the rolling
// budget. When the account is full, wake is the time its oldest call expires.
func (p *Pool) hourlyAvailable(uid string, limit int, now time.Time) (bool, time.Duration) {
	if limit <= 0 {
		return true, 0
	}
	n := p.hourlyCount(uid, now)
	if n < limit {
		return true, 0
	}
	times := p.hourly[uid]
	if len(times) == 0 {
		return true, 0
	}
	return false, times[0].Add(hourlyWindow).Sub(now)
}

// noteHourly records one successful upstream call. Caller holds mu.
func (p *Pool) noteHourly(uid string, now time.Time) {
	times := append(p.hourly[uid], now)
	if len(times) > 4096 {
		times = append([]time.Time(nil), times[len(times)-4096:]...)
	}
	sort.SliceStable(times, func(i, j int) bool { return times[i].Before(times[j]) })
	p.hourly[uid] = times
}
