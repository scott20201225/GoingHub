package ledger

import (
	"database/sql"
	"sync"
)

// Group only Begin and Commit. Each caller still waits for a durable FULL
// commit. There is no timer and no background writer to drain on shutdown.
type groupQueue struct {
	mu      sync.Mutex
	pending []*groupOp
}
type groupOp struct {
	run       func(*sql.Tx) error
	settledID string
	result    error
	turn      chan bool
}

func (s *Store) grouped(id string, run func(*sql.Tx) error) error {
	op := &groupOp{run: run, settledID: id, turn: make(chan bool, 1)}
	q := &s.group
	q.mu.Lock()
	leader := len(q.pending) == 0
	q.pending = append(q.pending, op)
	q.mu.Unlock()
	if !leader && !<-op.turn {
		return op.result
	}

	s.mu.Lock()
	q.mu.Lock()
	n := min(32, len(q.pending))
	batch := q.pending[:n:n]
	q.mu.Unlock()
	err := s.writeLocked(func(tx *sql.Tx) error {
		for _, item := range batch {
			item.result = item.run(tx)
			// Only these pre-write validation errors are local to one item.
			switch item.result {
			case nil, ErrDuplicate, ErrConflict, ErrQuota:
			case ErrBlocked:
				s.blocked = true
			default:
				return item.result
			}
		}
		return nil
	})
	for _, item := range batch {
		if err != nil {
			item.result = err
		}
		if item.result == nil && item.settledID != "" {
			delete(s.settling, item.settledID)
		}
	}
	s.mu.Unlock()
	q.mu.Lock()
	for i, item := range batch {
		if i > 0 {
			item.turn <- false
		}
		batch[i] = nil
	}
	q.pending = q.pending[n:]
	if len(q.pending) > 0 {
		q.pending[0].turn <- true
	} else {
		q.pending = nil
	}
	q.mu.Unlock()
	return op.result
}
