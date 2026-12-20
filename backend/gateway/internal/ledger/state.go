package ledger

import (
	"database/sql"
	"encoding/base64"
	"strings"
	"time"
)

// extra.name is indexed but not unique. Keep state in its own namespace,
// separate from both compatibility files and negative request marker IDs.
func statePrefix(kind string) (string, error) {
	switch kind {
	case "cooldown", "video", "restriction":
		return "hybrid_state_v1:" + kind + ":", nil
	default:
		return "", ErrConflict
	}
}

func stateName(kind, key string) (string, error) {
	prefix, err := statePrefix(kind)
	if err != nil || !validID(key) {
		return "", ErrConflict
	}
	return prefix + base64.RawURLEncoding.EncodeToString([]byte(key)), nil
}

func putStateTx(tx *sql.Tx, name string, data []byte) error {
	var exists bool
	if err := tx.QueryRow("SELECT EXISTS(SELECT 1 FROM extra WHERE name=?)", name).Scan(&exists); err != nil {
		return err
	}
	stamp := time.Now().UnixNano()
	if exists {
		return one(tx, "UPDATE extra SET data=?,stamp=? WHERE name=?", data, stamp, name)
	}
	return one(tx, "INSERT INTO extra(name,data,stamp) VALUES(?,?,?)", name, data, stamp)
}

// Auxiliary files are compatibility streams stored in the v1 extra table.
// Keep the allowlist narrow: these bytes are consumed by the Python ledger
// adapter as if they were the named JSONL file.
func validAuxiliaryName(name string) bool { return name == "limit-events.jsonl" }

func (s *Store) AppendAuxiliary(name string, data []byte) error {
	if !validAuxiliaryName(name) || len(data) == 0 {
		return ErrConflict
	}
	copyData := append([]byte(nil), data...)
	return s.write(func(tx *sql.Tx) error {
		return one(tx, "INSERT INTO extra(name,data,stamp) VALUES(?,?,?)", name, copyData, time.Now().UnixNano())
	})
}

// AppendAuxiliaryBestEffort appends advisory compatibility records without
// tripping Store.storageFault or Store.blocked on transient write failures
// (used in lightweight settlement mode).
func (s *Store) AppendAuxiliaryBestEffort(name string, data []byte) error {
	if !validAuxiliaryName(name) || len(data) == 0 {
		return ErrConflict
	}
	copyData := append([]byte(nil), data...)
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.transaction(writeTx, func(tx *sql.Tx) error {
		return one(tx, "INSERT INTO extra(name,data,stamp) VALUES(?,?,?)", name, copyData, time.Now().UnixNano())
	})
}

// ImportAuxiliaryOnce atomically imports a legacy sidecar and records a
// durable marker, so a crash between import and sidecar archival is harmless.
func (s *Store) ImportAuxiliaryOnce(name, key string, data []byte) (bool, error) {
	if !validAuxiliaryName(name) || !validID(key) || len(data) == 0 {
		return false, ErrConflict
	}
	marker := "hybrid_import_v1:" + base64.RawURLEncoding.EncodeToString([]byte(name+":"+key))
	imported := false
	err := s.write(func(tx *sql.Tx) error {
		var exists bool
		if err := tx.QueryRow("SELECT EXISTS(SELECT 1 FROM extra WHERE name=?)", marker).Scan(&exists); err != nil {
			return err
		}
		if exists {
			return nil
		}
		if err := one(tx, "INSERT INTO extra(name,data,stamp) VALUES(?,?,?)", name, append([]byte(nil), data...), time.Now().UnixNano()); err != nil {
			return err
		}
		if err := one(tx, "INSERT INTO extra(name,data,stamp) VALUES(?,?,?)", marker, []byte(key), time.Now().UnixNano()); err != nil {
			return err
		}
		imported = true
		return nil
	})
	return imported, err
}

func (s *Store) ReadAuxiliary(name string) ([]byte, error) {
	if !validAuxiliaryName(name) {
		return nil, ErrConflict
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	var out []byte
	err := s.transaction(readTx, func(tx *sql.Tx) error {
		rows, err := tx.Query("SELECT data FROM extra WHERE name=? ORDER BY id", name)
		if err != nil {
			return err
		}
		defer rows.Close()
		for rows.Next() {
			var data []byte
			if err := rows.Scan(&data); err != nil {
				return err
			}
			out = append(out, data...)
		}
		return rows.Err()
	})
	return out, err
}

// PutState stores opaque bytes that survive writer takeover.
func (s *Store) PutState(kind, key string, data []byte) error {
	name, err := stateName(kind, key)
	if err != nil {
		return err
	}
	if data == nil {
		data = []byte{}
	}
	return s.write(func(tx *sql.Tx) error {
		return putStateTx(tx, name, data)
	})
}

// PutStateBestEffort persists advisory state (such as cooldown snapshots in
// lightweight mode) without tripping Store.storageFault or Store.blocked on error.
func (s *Store) PutStateBestEffort(kind, key string, data []byte) error {
	name, err := stateName(kind, key)
	if err != nil {
		return err
	}
	if data == nil {
		data = []byte{}
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.transaction(writeTx, func(tx *sql.Tx) error {
		return putStateTx(tx, name, data)
	})
}

// DeleteState is idempotent. Ambiguous duplicate records are never repaired
// implicitly by a writer.
func (s *Store) DeleteState(kind, key string) error {
	name, err := stateName(kind, key)
	if err != nil {
		return err
	}
	return s.write(func(tx *sql.Tx) error {
		var exists bool
		if err := tx.QueryRow("SELECT EXISTS(SELECT 1 FROM extra WHERE name=?)", name).Scan(&exists); err != nil {
			return err
		}
		if !exists {
			return nil
		}
		return one(tx, "DELETE FROM extra WHERE name=?", name)
	})
}

// States returns a complete snapshot or an error, never partial results.
func (s *Store) States(kind string) (map[string][]byte, error) {
	prefix, err := statePrefix(kind)
	if err != nil {
		return nil, err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	out := make(map[string][]byte)
	err = s.transaction(readTx, func(tx *sql.Tx) error {
		rows, err := tx.Query("SELECT name,data,typeof(data) FROM extra WHERE name GLOB ?", prefix+"*")
		if err != nil {
			return err
		}
		defer rows.Close()
		for rows.Next() {
			var name, typ string
			var data []byte
			if err := rows.Scan(&name, &data, &typ); err != nil {
				return err
			}
			raw, err := base64.RawURLEncoding.Strict().DecodeString(strings.TrimPrefix(name, prefix))
			key := string(raw)
			expected, invalid := stateName(kind, key)
			if err != nil || invalid != nil || name != expected || typ != "blob" {
				return ErrInvalid
			}
			if _, duplicate := out[key]; duplicate {
				return ErrInvalid
			}
			out[key] = data
		}
		return rows.Err()
	})
	if err != nil {
		return nil, err
	}
	return out, nil
}
