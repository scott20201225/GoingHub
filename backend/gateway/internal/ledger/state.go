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
	case "cooldown", "video":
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
		var exists bool
		if err := tx.QueryRow("SELECT EXISTS(SELECT 1 FROM extra WHERE name=?)", name).Scan(&exists); err != nil {
			return err
		}
		stamp := time.Now().UnixNano()
		if exists {
			return one(tx, "UPDATE extra SET data=?,stamp=? WHERE name=?", data, stamp, name)
		}
		return one(tx, "INSERT INTO extra(name,data,stamp) VALUES(?,?,?)", name, data, stamp)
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
