package ledger

import (
	"database/sql"
	"math"
	"time"
)

const (
	rateSamples = 64
	rateEntries = 128
	rateTTL     = 5 * time.Second
)

type rateKey struct{ realm, model string }
type cachedRate struct {
	rate  float64
	until time.Time
}

// Walk event_model backwards in journal order. Limit after filtering, so
// unrelated or free requests cannot displace paid samples. Old journal rows
// without kind are Chat. Raw is JSON text stored as a BLOB in v1.
const recentRate = `
SELECT coalesce(max(rate),0) FROM (
    SELECT credit / CASE WHEN total_tokens > 0 THEN total_tokens
                         ELSE coalesce(prompt_tokens,0) + coalesce(completion_tokens,0) END AS rate
    FROM events INDEXED BY event_model
    WHERE model=? AND id>0 AND realm=? AND n=1 AND outcome='completed'
      AND credit>0 AND credit<=?
      AND (total_tokens>0 OR (coalesce(total_tokens,0)=0
           AND coalesce(prompt_tokens,0)+coalesce(completion_tokens,0)>0))
      AND CASE WHEN json_valid(CAST(raw AS TEXT)) THEN
        json_type(CAST(raw AS TEXT))='object'
        AND coalesce(json_extract(CAST(raw AS TEXT),'$.kind'),'') IN ('','chat')
        AND NOT coalesce(json_extract(CAST(raw AS TEXT),'$.usage_missing'),0)
        AND NOT coalesce(json_extract(CAST(raw AS TEXT),'$.error'),0)
        AND json_extract(CAST(raw AS TEXT),'$._agg') IS NULL
        AND json_extract(CAST(raw AS TEXT),'$._agg_count') IS NULL
      END
    ORDER BY id DESC LIMIT ?
)`

// Called under mu. Evict rather than publish an uncommitted rate: the
// group may roll back, and only the read query validates the raw Chat row.
func (s *Store) invalidateHigherRate(e event) {
	if len(s.rates) == 0 || e.Credit <= 0 || e.Outcome != "completed" || e.Realm == nil || e.Model == nil {
		return
	}
	key := rateKey{*e.Realm, *e.Model}
	tokens := float64(e.Total)
	if tokens == 0 {
		tokens = float64(e.Prompt) + float64(e.Completion)
	}
	if cached, ok := s.rates[key]; ok && tokens > 0 && e.Credit/tokens > cached.rate {
		delete(s.rates, key)
	}
}

// EstimateCredits scales the highest recent paid Chat rate by tokens.
// Missing evidence and read failures return zero for the caller's fallback.
// Only unit rates (including misses) are cached, never account balances.
func (s *Store) EstimateCredits(realm, model string, tokens int64) float64 {
	if tokens <= 0 || !validID(realm) || !validID(model) {
		return 0
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.db == nil {
		return 0
	}
	key := rateKey{realm, model}
	entry, ok := s.rates[key]
	if !ok || !time.Now().Before(entry.until) {
		err := s.transaction(readTx, func(tx *sql.Tx) error {
			return tx.QueryRow(recentRate, model, realm, math.MaxFloat64, rateSamples).Scan(&entry.rate)
		})
		if err != nil || !validCredit(entry.rate) {
			return 0
		}
		if s.rates == nil {
			s.rates = make(map[rateKey]cachedRate)
		}
		if !ok && len(s.rates) >= rateEntries {
			var oldest rateKey
			for k, v := range s.rates {
				if oldest == (rateKey{}) || v.until.Before(s.rates[oldest].until) {
					oldest = k
				}
			}
			delete(s.rates, oldest)
		}
		entry.until = time.Now().Add(rateTTL)
		s.rates[key] = entry
	}
	return min(math.MaxFloat64, entry.rate*float64(tokens))
}

// AccountSpend sums recorded debits strictly after a fractional Unix-second
// snapshot. A charged abort or media request also reduces available credit.
// Neither outstanding reservations nor archived rollups are actual new debits.
func (s *Store) AccountSpend(uid string, since float64) (float64, error) {
	if !validID(uid) || !validCredit(since) {
		return 0, ErrInvalid
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	var spent float64
	err := s.transaction(readTx, func(tx *sql.Tx) error {
		return tx.QueryRow(`SELECT total(credit) FROM events INDEXED BY event_account
            WHERE account=? AND id>0 AND at>? AND credit>0`, uid, since).Scan(&spent)
	})
	if err != nil {
		return 0, err
	}
	if !validCredit(spent) {
		return 0, ErrInvalid
	}
	return spent, nil
}
