package ledger

import (
	"database/sql"
	"encoding/json"
	"errors"
	"math"
)

var ErrQuota = errors.New("ledger: insufficient quota")

// The reservation lives only on the intent (or its quarantined copy).
// A settled marker no longer consumes quota; its event supplies actual usage.
type reservation struct {
	Key    string  `json:"key"`
	Tokens int64   `json:"tokens"`
	Credit float64 `json:"credit"`
}

func validCredit(v float64) bool { return v >= 0 && !math.IsInf(v, 0) }

func (r reservation) valid() bool {
	return validID(r.Key) && r.Tokens >= 0 && validCredit(r.Credit)
}

type budget struct {
	since, tokens int64
	credit        float64
}

// BeginReserved checks daily tokens (inclusive Unix seconds) and lifetime
// credit. Zero limits are unlimited. Estimates are held across midnight
// until the actual event replaces them or CompleteRead clears the intent.
func (s *Store) BeginReserved(id, key string, since, tokenLimit int64, creditLimit float64, tokenEstimate int64, creditEstimate float64) error {
	r := &reservation{key, tokenEstimate, creditEstimate}
	if !r.valid() || tokenLimit < 0 || !validCredit(creditLimit) {
		return ErrConflict
	}
	return s.begin(id, r, budget{since, tokenLimit, creditLimit}, false)
}

// BeginReservedFree reserves a zero-cost free-model request without blocking
// on unresolved paid settlements, while still failing closed on storage faults.
func (s *Store) BeginReservedFree(id, key string, since, tokenLimit int64, creditLimit float64, tokenEstimate int64, creditEstimate float64) error {
	r := &reservation{key, tokenEstimate, creditEstimate}
	if !r.valid() || tokenLimit < 0 || !validCredit(creditLimit) {
		return ErrConflict
	}
	return s.begin(id, r, budget{since, tokenLimit, creditLimit}, true)
}

// check runs inside the same BEGIN IMMEDIATE as the intent insert.
func (b budget) check(tx *sql.Tx, epoch string, want reservation) error {
	if b.tokens == 0 && b.credit == 0 {
		return nil
	}
	var used int64
	var spent float64
	if b.tokens > 0 {
		if err := tx.QueryRow(`SELECT coalesce(sum(total_tokens),0) FROM events
 WHERE key=? AND at>=? AND outcome!='client_aborted'`, want.Key, b.since).Scan(&used); err != nil {
			return err
		}
	}
	if b.credit > 0 {
		if err := tx.QueryRow("SELECT total(credit) FROM events WHERE key=? AND at>=0", want.Key).Scan(&spent); err != nil {
			return err
		}
	}
	if used < 0 || !validCredit(spent) {
		return ErrInvalid
	}
	// Only outstanding intents need decoding. Older, unmetered Begin calls
	// carry no reservation. Never silently ignore a foreign or broken intent.
	rows, err := tx.Query("SELECT id,data,name FROM extra WHERE name IN ('hybrid_intent','go_usage_review')")
	if err != nil {
		return err
	}
	defer rows.Close()
	var compensation float64
	for rows.Next() {
		var id int64
		var raw []byte
		var m marker
		var kind string
		if err := rows.Scan(&id, &raw, &kind); err != nil {
			return err
		}
		if json.Unmarshal(raw, &m) != nil || !validID(m.ID) || !validID(m.Epoch) || m.Digest != "" || (kind == intent && (markerID(m.ID) != id || m.Epoch != epoch)) || (kind != intent && m.Reservation == nil) {
			return ErrInvalid
		}
		r := m.Reservation
		if r == nil {
			continue
		}
		if !r.valid() {
			return ErrInvalid
		}
		if r.Key != want.Key {
			continue
		}
		if b.tokens > 0 && (kind == intent || m.Time/1000 >= b.since) {
			if r.Tokens >= b.tokens-used {
				return ErrQuota
			}
			used += r.Tokens
		}
		if b.credit > 0 {
			// Compensated summation keeps small holds visible beside large totals.
			delta := r.Credit - compensation
			next := spent + delta
			if !validCredit(next) {
				return ErrQuota
			}
			compensation = (next - spent) - delta
			spent = next
		}
	}
	if err := rows.Err(); err != nil {
		return err
	}
	if b.tokens > 0 && (used >= b.tokens || want.Tokens > b.tokens-used) {
		return ErrQuota
	}
	if b.credit > 0 {
		total := spent + (want.Credit - compensation)
		// Allow one rounding step for decimal boundaries such as .1 + .2.
		if spent >= b.credit || want.Credit > b.credit || !validCredit(total) || total > math.Nextafter(b.credit, math.Inf(1)) {
			return ErrQuota
		}
	}
	return nil
}
