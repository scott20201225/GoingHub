// Package ledger writes the existing WorkBuddy v1 SQLite primary ledger.
// Open is a supervisor takeover: start it only after draining the old writer.
package ledger

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	_ "modernc.org/sqlite"
)

var (
	ErrBlocked   = errors.New("ledger: unresolved work or storage fault; admission blocked")
	ErrDuplicate = errors.New("ledger: request already exists")
	ErrConflict  = errors.New("ledger: settlement conflict")
	ErrReplaced  = errors.New("ledger: file replaced or writer superseded")
	ErrInvalid   = errors.New("ledger: invalid WorkBuddy v1 ledger")
	ErrClosed    = errors.New("ledger: store closed")
)

const (
	intent  = "hybrid_intent"
	unknown = "hybrid_unresolved"
	settled = "hybrid_settled"
	review  = "go_usage_review"
)

// Store serializes local transactions; SQLite's immediate transactions also
// serialize against independent writers, including the compatibility service.
type Store struct {
	group   groupQueue
	mu      sync.Mutex
	db      *sql.DB
	path    string
	file    os.FileInfo
	epoch   string
	stamp        int64
	blocked      bool
	storageFault bool
	// A failed event write may only be retried verbatim or quarantined.
	// On restart, takeover quarantines every remaining intent.
	settling map[string]string
	rates    map[rateKey]cachedRate // protected by mu
}

// Open never creates, migrates or repairs a ledger. path may name the database
// itself or its usage directory. Counts remains available when admission is blocked.
func Open(path string, epoch string) (*Store, error) {
	if path == "" || !validID(epoch) {
		return nil, ErrInvalid
	}
	path, err := filepath.Abs(path)
	if err != nil {
		return nil, err
	}
	info, err := os.Stat(path)
	if err != nil {
		return nil, err
	}
	if info.IsDir() {
		path = filepath.Join(path, "ledger.sqlite3")
		info, err = os.Stat(path)
		if err != nil {
			return nil, err
		}
	}
	if !info.Mode().IsRegular() || info.Size() == 0 {
		return nil, ErrInvalid
	}
	name := filepath.ToSlash(path)
	if !strings.HasPrefix(name, "/") {
		name = "/" + name
	}
	uri := url.URL{Scheme: "file", Path: name}
	q := url.Values{"mode": {"rw"}, "_txlock": {"immediate"}, "_pragma": {"busy_timeout(30000)", "trusted_schema(OFF)", "synchronous(FULL)"}}
	uri.RawQuery = q.Encode()
	db, err := sql.Open("sqlite", uri.String())
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(1)
	s := &Store{db: db, path: path, file: info, epoch: epoch, settling: make(map[string]string)}
	err = s.transaction(takeover, func(tx *sql.Tx) error {
		if err := verify(tx); err != nil {
			return err
		}
		// Retire every old intent, even if a launcher reused the same epoch.
		if _, err := s.quarantine(tx); err != nil {
			return err
		}
		var previous, epochs int64
		if err := tx.QueryRow("SELECT count(*), coalesce(max(stamp),0) FROM extra WHERE name='hybrid_epoch'").Scan(&epochs, &previous); err != nil {
			return err
		}
		if epochs > 1 || previous == math.MaxInt64 {
			return ErrInvalid
		}
		s.stamp = time.Now().UnixNano()
		if previous >= s.stamp {
			s.stamp = previous + 1
		}
		if _, err := tx.Exec("DELETE FROM extra WHERE name='hybrid_epoch'"); err != nil {
			return err
		}
		data, _ := json.Marshal(epoch)
		if err := one(tx, "INSERT INTO extra(name,data,stamp) VALUES('hybrid_epoch',?,?)", data, s.stamp); err != nil {
			return err
		}
		return tx.QueryRow("SELECT EXISTS(SELECT 1 FROM extra WHERE name='hybrid_unresolved')").Scan(&s.blocked)
	})
	if err != nil {
		db.Close()
		return nil, fmt.Errorf("open ledger: %w", err)
	}
	return s, nil
}

func validID(id string) bool { return strings.TrimSpace(id) != "" && utf8.ValidString(id) }

func (s *Store) sameFile() error {
	info, err := os.Stat(s.path)
	if err != nil || !os.SameFile(info, s.file) {
		return ErrReplaced
	}
	return nil
}

type txMode uint8

const (
	takeover txMode = iota
	readTx
	writeTx
)

// transaction runs under mu (or before publishing the Store). Guard both
// sides of the operation, since the path can change while waiting on SQLite.
func (s *Store) transaction(mode txMode, fn func(*sql.Tx) error) error {
	if s.db == nil {
		return ErrClosed
	}
	if err := s.sameFile(); err != nil {
		return err
	}
	tx, err := s.db.BeginTx(context.Background(), &sql.TxOptions{ReadOnly: mode == readTx})
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if mode != takeover {
		var epoch string
		var stamp int64
		var raw []byte
		if err := tx.QueryRow("SELECT data,stamp FROM extra WHERE name='hybrid_epoch' AND (SELECT count(*) FROM extra WHERE name='hybrid_epoch')=1").Scan(&raw, &stamp); errors.Is(err, sql.ErrNoRows) {
			return ErrReplaced
		} else if err != nil {
			return err
		}
		if stamp != s.stamp || json.Unmarshal(raw, &epoch) != nil || epoch != s.epoch {
			return ErrReplaced
		}
	}
	if err := fn(tx); err != nil {
		return err
	}
	if err := s.sameFile(); err != nil {
		return err
	}
	if err := tx.Commit(); err != nil {
		// A failed COMMIT can leave a SQLite handle inside its transaction.
		s.db.SetMaxIdleConns(0)
		s.db.SetMaxIdleConns(1)
		return err
	}
	return s.sameFile()
}

func (s *Store) write(fn func(*sql.Tx) error) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.writeLocked(fn)
}

func isTransientBusy(err error) bool {
	if err == nil {
		return false
	}
	msg := strings.ToLower(err.Error())
	return strings.Contains(msg, "sqlite_busy") || strings.Contains(msg, "database is locked")
}

func (s *Store) writeLocked(fn func(*sql.Tx) error) error {
	var err error
	for attempt := 0; attempt < 3; attempt++ {
		err = s.transaction(writeTx, fn)
		if err == nil || !isTransientBusy(err) || attempt == 2 {
			break
		}
		time.Sleep(time.Duration(25*(attempt+1)) * time.Millisecond)
	}
	if err != nil && !errors.Is(err, ErrDuplicate) && !errors.Is(err, ErrConflict) && !errors.Is(err, ErrQuota) && !errors.Is(err, ErrBlocked) {
		s.storageFault = true
		s.blocked = true
	}
	return err
}

func one(tx *sql.Tx, query string, args ...any) error {
	result, err := tx.Exec(query, args...)
	if err != nil {
		return err
	}
	n, err := result.RowsAffected()
	if err != nil {
		return err
	}
	if n != 1 {
		return errors.New("ledger: missing required write")
	}
	return nil
}

// Marker IDs and JSON fields match wb_ledger._hybrid_entry; keys survive
// event pruning and remain disjoint from ordinary positive extra IDs.
func markerID(id string) int64 {
	sum := sha256.Sum256([]byte(id))
	return -1 - int64(binary.BigEndian.Uint64(sum[:8])>>1)
}

type marker struct {
	ID          string       `json:"request_id"`
	Epoch       string       `json:"epoch"`
	Time        int64        `json:"ts_ms"`
	Digest      string       `json:"digest,omitempty"`
	Reservation *reservation `json:"reservation,omitempty"`
}

func lookup(tx *sql.Tx, id string) (string, marker, error) {
	var name string
	var raw []byte
	var m marker
	err := tx.QueryRow("SELECT name,data FROM extra WHERE id=?", markerID(id)).Scan(&name, &raw)
	if errors.Is(err, sql.ErrNoRows) {
		return "", m, nil
	}
	if err != nil {
		return "", m, err
	}
	if (name != intent && name != unknown && name != settled && name != review) || json.Unmarshal(raw, &m) != nil || m.ID != id || !validID(m.Epoch) {
		return "", m, fmt.Errorf("%w: marker collision or corruption", ErrInvalid)
	}
	if name == intent && (m.Digest != "" || (m.Reservation != nil && !m.Reservation.valid())) {
		return "", m, ErrInvalid
	}
	if name == review && (m.Digest != "" || m.Reservation == nil || !m.Reservation.valid()) {
		return "", m, ErrInvalid
	}
	return name, m, nil
}

func (s *Store) quarantine(tx *sql.Tx) (int64, error) {
	var n int64
	if err := tx.QueryRow("SELECT count(*) FROM extra WHERE name='hybrid_intent'").Scan(&n); err != nil {
		return 0, err
	}
	if n == 0 {
		return 0, nil
	}
	res, err := tx.Exec("UPDATE extra SET name='hybrid_unresolved',stamp=? WHERE name='hybrid_intent'", time.Now().UnixNano())
	if err != nil {
		return 0, err
	}
	changed, err := res.RowsAffected()
	if err != nil {
		return 0, err
	}
	if changed != n {
		return 0, errors.New("ledger: incomplete recovery")
	}
	return n, nil
}

// Begin reserves a single upstream attempt group. Even a pending duplicate
// must not authorize another upstream call.
func (s *Store) Begin(id string) error {
	return s.begin(id, nil, budget{}, false)
}

func (s *Store) begin(id string, r *reservation, b budget, allowUnresolved bool) error {
	if !validID(id) {
		return ErrConflict
	}
	return s.grouped("", func(tx *sql.Tx) error {
		if s.storageFault {
			return ErrBlocked
		}
		if !allowUnresolved {
			if s.blocked {
				return ErrBlocked
			}
			var blocked bool
			if err := tx.QueryRow("SELECT EXISTS(SELECT 1 FROM extra WHERE name='hybrid_unresolved')").Scan(&blocked); err != nil {
				return err
			}
			if blocked {
				return ErrBlocked
			}
		}
		name, _, err := lookup(tx, id)
		if err != nil {
			return err
		}
		if name != "" {
			return ErrDuplicate
		}
		if r != nil {
			if err := b.check(tx, s.epoch, *r); err != nil {
				return err
			}
		}
		now := time.Now()
		data, _ := json.Marshal(marker{ID: id, Epoch: s.epoch, Time: now.UnixMilli(), Reservation: r})
		return one(tx, "INSERT INTO extra(id,name,data,stamp) VALUES(?,'hybrid_intent',?,?)", markerID(id), data, now.UnixNano())
	})
}

// Commit is idempotent for the identical normalized event. Never infer
// success for a missing, conflicting or quarantined intent.
func (s *Store) Commit(id string, row map[string]any) error {
	if !validID(id) {
		return ErrConflict
	}
	e, raw, err := encodeEvent(id, row)
	if err != nil {
		return err
	}
	sum := sha256.Sum256(raw)
	digest := hex.EncodeToString(sum[:])
	return s.grouped(id, func(tx *sql.Tx) error {
		name, m, err := lookup(tx, id)
		if err != nil {
			return err
		}
		if name == settled && m.Digest == digest {
			return nil
		}
		if name != intent || m.Epoch != s.epoch {
			return ErrConflict
		}
		if m.Reservation != nil {
			if e.Key == nil || *e.Key != m.Reservation.Key {
				return ErrConflict
			}
			// A live request with a known terminal failure is never replayed.
			// Keep its quota hold separate from usage (which remains unknown).
			if e.Outcome == "upstream_aborted" && row["usage_missing"] == true && row["review_required"] == true {
				data, err := json.Marshal(m)
				if err != nil {
					return err
				}
				if err = one(tx, "INSERT INTO extra(name,data,stamp) VALUES('go_usage_review',?,?)", data, time.Now().UnixNano()); err != nil {
					return err
				}
			}
			m.Reservation = nil
		}
		if previous, ok := s.settling[id]; ok && previous != digest {
			return ErrConflict
		}
		s.settling[id] = digest
		if err := appendEvent(tx, e, raw); err != nil {
			return err
		}
		s.invalidateHigherRate(e)
		m.Digest = digest
		data, _ := json.Marshal(m)
		return one(tx, "UPDATE extra SET name='hybrid_settled',data=?,stamp=? WHERE id=? AND name='hybrid_intent'", data, time.Now().UnixNano(), markerID(id))
	})
}

// CompleteRead clears this epoch's reservation after a non-billable video
// status read. No debit or synthetic event is added for repeated polls.
func (s *Store) CompleteRead(id string) error {
	if !validID(id) {
		return ErrConflict
	}
	return s.write(func(tx *sql.Tx) error {
		name, m, err := lookup(tx, id)
		if err != nil {
			return err
		}
		if name != intent || m.Epoch != s.epoch {
			return ErrConflict
		}
		if _, ok := s.settling[id]; ok {
			return ErrConflict
		}
		return one(tx, "DELETE FROM extra WHERE id=? AND name='hybrid_intent'", markerID(id))
	})
}

// Review converts an outstanding intent into a non-blocking review record.
// It never sets Store.blocked: unknown usage stays visible in go_usage_review
// (for quota accounting and operator inspection) without pausing new traffic.
func (s *Store) Review(id string) error {
	if !validID(id) {
		return ErrConflict
	}
	return s.write(func(tx *sql.Tx) error {
		name, m, err := lookup(tx, id)
		if err != nil {
			return err
		}
		if name == "" || name == unknown || name == review || name == settled {
			return nil
		}
		if name != intent {
			return ErrConflict
		}
		if m.Reservation == nil {
			return one(tx, "DELETE FROM extra WHERE id=? AND name='hybrid_intent'", markerID(id))
		}
		return one(tx, "UPDATE extra SET name='go_usage_review',stamp=? WHERE id=? AND name='hybrid_intent'", time.Now().UnixNano(), markerID(id))
	})
}

// ReclassifyUnresolved converts previously quarantined hybrid_unresolved rows
// into non-blocking go_usage_review entries and clears the sticky block flag.
// Used when lightweight settlement mode is active (strict_settlement=false).
func (s *Store) ReclassifyUnresolved() (int64, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var moved int64
	err := s.writeLocked(func(tx *sql.Tx) error {
		rows, err := tx.Query("SELECT id,data FROM extra WHERE name='hybrid_unresolved'")
		if err != nil {
			return err
		}
		type item struct {
			id  int64
			raw []byte
		}
		var items []item
		for rows.Next() {
			var it item
			if err := rows.Scan(&it.id, &it.raw); err != nil {
				rows.Close()
				return err
			}
			items = append(items, it)
		}
		if err := rows.Close(); err != nil {
			return err
		}
		if err := rows.Err(); err != nil {
			return err
		}
		now := time.Now().UnixNano()
		for _, it := range items {
			var m marker
			validReview := json.Unmarshal(it.raw, &m) == nil &&
				validID(m.ID) &&
				validID(m.Epoch) &&
				m.Digest == "" &&
				m.Reservation != nil &&
				m.Reservation.valid()
			if !validReview {
				if _, err := tx.Exec("DELETE FROM extra WHERE id=? AND name='hybrid_unresolved'", it.id); err != nil {
					return err
				}
			} else {
				if _, err := tx.Exec("UPDATE extra SET name='go_usage_review',stamp=? WHERE id=? AND name='hybrid_unresolved'", now, it.id); err != nil {
					return err
				}
			}
			moved++
		}
		return nil
	})
	if err == nil {
		s.blocked = s.storageFault
	}
	return moved, err
}

// StorageFault reports whether a prior durable ledger write failed with a
// storage/integrity error requiring explicit operator ClearUnresolved().
func (s *Store) StorageFault() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.storageFault
}

// Unresolved preserves the intent without inventing usage or debiting credit.
func (s *Store) Unresolved(id string) error {
	if !validID(id) {
		return ErrConflict
	}
	return s.write(func(tx *sql.Tx) error {
		name, m, err := lookup(tx, id)
		if err != nil {
			return err
		}
		if name == unknown {
			return nil
		}
		if name != intent || m.Epoch != s.epoch {
			return ErrConflict
		}
		s.blocked = true
		return one(tx, "UPDATE extra SET name='hybrid_unresolved',stamp=? WHERE id=? AND name='hybrid_intent'", time.Now().UnixNano(), markerID(id))
	})
}

// ClearUnresolved removes quarantined unresolved markers after operator review
// and clears the sticky blocked flag when SQLite succeeds.
func (s *Store) ClearUnresolved() (int64, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var cleared int64
	err := s.writeLocked(func(tx *sql.Tx) error {
		res, err := tx.Exec("DELETE FROM extra WHERE name IN ('hybrid_unresolved','go_usage_review')")
		if err != nil {
			return err
		}
		n, err := res.RowsAffected()
		if err != nil {
			return err
		}
		cleared = n
		return nil
	})
	if err == nil {
		s.blocked = false
		s.storageFault = false
	}
	return cleared, err
}

// Quota returns token and credit totals since an inclusive Unix second.
// Daily tokens exclude client aborts. For the cumulative key credit limit,
// pass since=0 and include compacted history as well as live events.
func (s *Store) Quota(keyID string, since int64) (tokens int64, credit float64, err error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	err = s.transaction(readTx, func(tx *sql.Tx) error {
		return tx.QueryRow(`SELECT coalesce(sum(CASE WHEN outcome!='client_aborted' THEN total_tokens ELSE 0 END),0),
    total(credit) FROM events WHERE key=? AND at>=?`, keyID, since).Scan(&tokens, &credit)
	})
	if err != nil {
		return 0, 0, err
	}
	return tokens, credit, nil
}

// Counts returns pending and quarantined intents in one SQLite snapshot.
func (s *Store) Counts() (pending int, unresolved int, err error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	err = s.transaction(readTx, func(tx *sql.Tx) error {
		return tx.QueryRow(`SELECT (SELECT count(*) FROM extra WHERE name='hybrid_intent'),
    (SELECT count(*) FROM extra WHERE name='hybrid_unresolved')`).Scan(&pending, &unresolved)
	})
	if err != nil {
		return 0, 0, err
	}
	return pending, unresolved, nil
}

// Close quarantines outstanding work and always releases the SQLite handle.
// A superseded writer cannot touch the successor's intents.
func (s *Store) Close() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.db == nil {
		return nil
	}
	err := s.transaction(writeTx, func(tx *sql.Tx) error { _, err := s.quarantine(tx); return err })
	closeErr := s.db.Close()
	s.db = nil
	return errors.Join(err, closeErr)
}
