package ledger

import (
	"database/sql"
	"encoding/json"
	"fmt"
	"math"
)

const applicationID = 0x57424c31

// Do not decode metadata through float64: the generation is a random 60-bit
// integer. Preserve additional conversion, media and future extension fields.
type metadata struct {
	raw                                      map[string]json.RawMessage
	Offset, Rows, Requests, Tokens, Archived int64
	Credit                                   float64
	Legacy                                   bool
}

func loadMeta(tx *sql.Tx) (metadata, error) {
	var m metadata
	var raw string
	if err := tx.QueryRow("SELECT state FROM metadata WHERE id=1").Scan(&raw); err != nil {
		return m, err
	}
	var generation, skipped int64
	if json.Unmarshal([]byte(raw), &m.raw) != nil {
		return m, ErrInvalid
	}
	for name, dst := range map[string]any{
		"generation": &generation, "skipped": &skipped, "offset": &m.Offset, "rows": &m.Rows, "requests": &m.Requests,
		"tokens": &m.Tokens, "archived": &m.Archived, "credit": &m.Credit, "legacy": &m.Legacy,
	} {
		data := m.raw[name]
		if string(data) == "null" || json.Unmarshal(data, dst) != nil {
			return m, fmt.Errorf("%w: metadata %s", ErrInvalid, name)
		}
	}
	return m, nil
}

// Verify the primary, not the similarly shaped optional usage.sqlite3 index.
// Never create tables or indexes: wb_ledger.validate compares sqlite_master.
func verify(tx *sql.Tx) error {
	var app, version int
	if err := tx.QueryRow("PRAGMA application_id").Scan(&app); err != nil {
		return err
	}
	if err := tx.QueryRow("PRAGMA user_version").Scan(&version); err != nil {
		return err
	}
	if app != applicationID || version != 1 {
		return ErrInvalid
	}
	for table, want := range map[string]string{
		"events":           "id:INTEGER:1,at:NUMERIC:0,realm:TEXT:0,account:TEXT:0,model:TEXT:0,key:TEXT:0,outcome:TEXT:0,n:INTEGER:0,prompt_tokens:INTEGER:0,completion_tokens:INTEGER:0,reasoning_tokens:INTEGER:0,cached_tokens:INTEGER:0,total_tokens:INTEGER:0,credit:REAL:0,raw:BLOB:0",
		"metadata":         "id:INTEGER:1,state:TEXT:0",
		"extra":            "id:INTEGER:1,name:TEXT:0,data:BLOB:0,stamp:INTEGER:0",
		"account_totals":   "account:TEXT:1,model:TEXT:2,first_id:INTEGER:0,n:INTEGER:0,prompt_tokens:INTEGER:0,completion_tokens:INTEGER:0,reasoning_tokens:INTEGER:0,cached_tokens:INTEGER:0,total_tokens:INTEGER:0",
		"usage_checkpoint": "id:INTEGER:1,state:TEXT:0",
	} {
		var got string
		if err := tx.QueryRow(`SELECT coalesce(group_concat(name||':'||upper(type)||':'||pk,','),'')
    FROM (SELECT name,type,pk FROM pragma_table_xinfo(?) ORDER BY cid)`, table).Scan(&got); err != nil {
			return err
		}
		if got != want {
			return fmt.Errorf("%w: %s schema", ErrInvalid, table)
		}
	}
	var unexpected, indexes int
	if err := tx.QueryRow(`SELECT count(*) FILTER (WHERE type IN ('trigger','view') OR
     (type='table' AND name NOT IN ('metadata','events','extra','usage_checkpoint','account_totals') AND name NOT LIKE 'sqlite_%')),
  count(*) FILTER (WHERE type='index' AND name IN
    ('event_time','event_credit','event_realm','event_account','event_model','event_key','event_outcome','extra_name'))
  FROM sqlite_master`).Scan(&unexpected, &indexes); err != nil {
		return err
	}
	if unexpected != 0 || indexes != 8 {
		return fmt.Errorf("%w: unexpected schema objects", ErrInvalid)
	}
	var integrity string
	if err := tx.QueryRow("PRAGMA integrity_check").Scan(&integrity); err != nil {
		return err
	}
	if integrity != "ok" {
		return ErrInvalid
	}
	m, err := loadMeta(tx)
	if err != nil {
		return err
	}
	var count, rows, requests, tokens, offset, last, invalid int64
	var credit float64
	err = tx.QueryRow(`SELECT count(*),coalesce(sum(id>0),0),coalesce(sum(n),0),
 coalesce(sum(total_tokens),0),total(credit),coalesce(sum(CASE WHEN id>0 THEN length(raw) END),0),
 coalesce(max(CASE WHEN id>0 THEN id END),0),
 count(*) FILTER (WHERE id=0 OR typeof(raw)!='blob' OR (id>0 AND substr(raw,-1)!=x'0a')) FROM events`).Scan(&count, &rows, &requests, &tokens, &credit, &offset, &last, &invalid)
	if err != nil {
		return err
	}
	if invalid != 0 || rows != m.Rows || count-rows != m.Archived || requests != m.Requests || tokens != m.Tokens || offset != m.Offset || last != offset ||
		math.IsInf(credit, 0) || math.Abs(m.Credit-credit) > math.Max(1e-7, 1e-9*math.Max(math.Abs(m.Credit), math.Abs(credit))) {
		return fmt.Errorf("%w: metadata reconciliation", ErrInvalid)
	}
	return nil
}

type event struct {
	At         float64 `json:"at"`
	Realm      *string `json:"realm"`
	Account    *string `json:"account"`
	Model      *string `json:"model"`
	Key        *string `json:"key"`
	Outcome    string  `json:"outcome"`
	Status     int     `json:"status"`
	Error      bool    `json:"error"`
	Prompt     int64   `json:"prompt_tokens"`
	Completion int64   `json:"completion_tokens"`
	Reasoning  int64   `json:"reasoning_tokens"`
	Cached     int64   `json:"cached_tokens"`
	Total      int64   `json:"total_tokens"`
	Credit     float64 `json:"credit"`
}

func encodeEvent(id string, row map[string]any) (event, []byte, error) {
	var e event
	data := make(map[string]any, len(row)+2)
	for k, v := range row {
		data[k] = v
	}
	data["request_id"] = id
	data["gateway_event_id"] = id + ":0"
	switch data["outcome"] {
	case "completed":
	case "failed", "client_aborted", "upstream_aborted":
		data["error"] = true
	default:
		return e, nil, ErrConflict
	}
	if data["_agg_count"] != nil || data["_agg"] != nil {
		return e, nil, ErrConflict
	}
	raw, err := json.Marshal(data)
	if err != nil {
		return e, nil, ErrConflict
	}
	if json.Unmarshal(raw, &e) != nil || e.At <= 0 || e.Total < 0 || e.Prompt < 0 || e.Completion < 0 ||
		e.Reasoning < 0 || e.Cached < 0 || e.Credit < 0 {
		return e, nil, ErrConflict
	}
	if e.Outcome == "completed" && (e.Error || (data["status"] != nil && (e.Status < 200 || e.Status >= 300))) {
		return e, nil, ErrConflict
	}
	return e, append(raw, '\n'), nil
}

func fallback(value *string, other string) string {
	if value == nil || *value == "" {
		return other
	}
	return *value
}

const addTotals = `INSERT INTO account_totals(account,model,first_id,n,prompt_tokens,completion_tokens,reasoning_tokens,cached_tokens,total_tokens)
 VALUES(?,?,?,1,?,?,?,?,?) ON CONFLICT(account,model) DO UPDATE SET
 n=n+1,prompt_tokens=prompt_tokens+excluded.prompt_tokens,
 completion_tokens=completion_tokens+excluded.completion_tokens,
 reasoning_tokens=reasoning_tokens+excluded.reasoning_tokens,
 cached_tokens=cached_tokens+excluded.cached_tokens,total_tokens=total_tokens+excluded.total_tokens`

func appendEvent(tx *sql.Tx, e event, raw []byte) error {
	m, err := loadMeta(tx)
	if err != nil {
		return err
	}
	if m.Offset > math.MaxInt64-int64(len(raw)) || m.Tokens > math.MaxInt64-e.Total || m.Requests == math.MaxInt64 || m.Rows == math.MaxInt64 {
		return ErrInvalid
	}
	m.Offset += int64(len(raw))
	m.Rows++
	m.Requests++
	m.Tokens += e.Total
	m.Credit += e.Credit
	m.Legacy = m.Legacy || fallback(e.Realm, "") == ""
	if err := one(tx, `INSERT INTO events(id,at,realm,account,model,key,outcome,n,prompt_tokens,completion_tokens,reasoning_tokens,cached_tokens,total_tokens,credit,raw)
 VALUES(?,?,?,?,?,?,?,1,?,?,?,?,?,?,?)`, m.Offset, e.At, e.Realm, e.Account, e.Model, e.Key, e.Outcome,
		e.Prompt, e.Completion, e.Reasoning, e.Cached, e.Total, e.Credit, raw); err != nil {
		return err
	}
	if !e.Error {
		if err := one(tx, addTotals, fallback(e.Account, "(unattributed)"), fallback(e.Model, "?"), m.Offset,
			e.Prompt, e.Completion, e.Reasoning, e.Cached, e.Total); err != nil {
			return err
		}
	}
	for key, value := range map[string]any{"offset": m.Offset, "rows": m.Rows, "requests": m.Requests, "tokens": m.Tokens, "credit": m.Credit, "legacy": m.Legacy} {
		if m.raw[key], err = json.Marshal(value); err != nil {
			return err
		}
	}
	state, err := json.Marshal(m.raw)
	if err != nil {
		return err
	}
	return one(tx, "UPDATE metadata SET state=? WHERE id=1", string(state))
}
