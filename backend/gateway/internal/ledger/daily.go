package ledger

import "database/sql"

// DailyAccounts folds the same completed and failed journal rows as the
// management daily guards. The account ID is independent of key or realm.
type DailyUsage struct {
	Tokens, ModelTokens int64
	Credit              float64
}

func (s *Store) DailyAccounts(since int64, model string) (map[string]DailyUsage, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	result := make(map[string]DailyUsage)
	err := s.transaction(readTx, func(tx *sql.Tx) error {
		rows, err := tx.Query(`SELECT account, sum(total_tokens), total(credit),
   sum(CASE WHEN LOWER(model)=LOWER(?) THEN total_tokens ELSE 0 END)
   FROM events WHERE at>=? AND outcome!='client_aborted' AND account!='' GROUP BY account`, model, since)
		if err != nil {
			return err
		}
		defer rows.Close()
		for rows.Next() {
			var id string
			var usage DailyUsage
			if err := rows.Scan(&id, &usage.Tokens, &usage.Credit, &usage.ModelTokens); err != nil {
				return err
			}
			result[id] = usage
		}
		return rows.Err()
	})
	return result, err
}
