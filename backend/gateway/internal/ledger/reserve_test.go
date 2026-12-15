package ledger

import (
	"errors"
	"math"
	"testing"
)

func expectError(t *testing.T, got, want error) {
	t.Helper()
	if !errors.Is(got, want) {
		t.Fatalf("got %v, want %v", got, want)
	}
}

func TestLastReservation(t *testing.T) {
	for _, tc := range []struct {
		name   string
		tokens int64
		credit float64
	}{
		{"tokens", 10, 0}, {"credit", 0, .5},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := open(t, setup(t), "first")
			type result struct {
				id  string
				err error
			}
			done := make(chan result, 2)
			start := make(chan struct{})
			for _, id := range []string{"a", "b"} {
				go func(id string) {
					<-start
					done <- result{id, s.BeginReserved(id, "k1", 0, tc.tokens, tc.credit, 6, .3)}
				}(id)
			}
			close(start)
			a, b := <-done, <-done
			if a.err != nil {
				a, b = b, a
			}
			must(t, a.err)
			expectError(t, b.err, ErrQuota)
			counts(t, s, 1, 0)
			expectError(t, s.BeginReserved(a.id, "k1", 0, 1, .1, 6, .3), ErrDuplicate)
			must(t, s.BeginReserved("other", "k2", 0, tc.tokens, tc.credit, 6, .3))
			must(t, s.CompleteRead("other"))
			must(t, s.CompleteRead(a.id))
			must(t, s.BeginReserved(b.id, "k1", 0, tc.tokens, tc.credit, 6, .3))
			used, spent, err := s.Quota("k1", 0)
			must(t, err)
			if used != 0 || spent != 0 {
				t.Fatal(used, spent)
			}
			must(t, s.CompleteRead(b.id))
			counts(t, s, 0, 0)
		})
	}
}

func TestReplaceEstimateWithActual(t *testing.T) {
	s := open(t, setup(t), "one")
	must(t, s.BeginReserved("r", "k1", 0, 10, .3, 10, .3))
	r := row()
	r["key"] = "k2"
	expectError(t, s.Commit("r", r), ErrConflict)
	expectError(t, s.BeginReserved("blocked", "k1", 0, 10, .3, 0, 0), ErrQuota)
	r["key"], r["credit"] = "k1", .1
	must(t, s.Commit("r", r))
	must(t, s.Commit("r", r))
	expectError(t, s.CompleteRead("r"), ErrConflict)
	expectError(t, s.BeginReserved("same-day", "k1", 1700000000, 10, 0, 4, 0), ErrQuota)
	expectError(t, s.BeginReserved("tomorrow", "k1", 1700000001, 10, .3, 10, .21), ErrQuota)
	must(t, s.BeginReserved("tomorrow", "k1", 1700000001, 10, .3, 10, .2))
	expectError(t, s.BeginReserved("next", "k1", 1700000002, 0, .3, 0, 0), ErrQuota)
	must(t, s.CompleteRead("tomorrow"))
	must(t, s.BeginReserved("remaining", "k1", 0, 10, .3, 3, .2))
	must(t, s.CompleteRead("remaining"))
	counts(t, s, 0, 0)
}

func TestInvalidReservationAndOverflow(t *testing.T) {
	s := open(t, setup(t), "one")
	for _, v := range []float64{-1, math.Inf(1), math.NaN()} {
		expectError(t, s.BeginReserved("bad", "k", 0, 0, v, 0, 0), ErrConflict)
		expectError(t, s.BeginReserved("bad", "k", 0, 0, 0, 0, v), ErrConflict)
	}
	expectError(t, s.BeginReserved("bad", " ", 0, 0, 0, 0, 0), ErrConflict)
	expectError(t, s.BeginReserved("bad", "k", 0, 0, 0, -1, 0), ErrConflict)
	counts(t, s, 0, 0)
	expectError(t, s.BeginReserved("over", "k", 0, 0, .1, 0, math.Nextafter(.1, 1)), ErrQuota)
	must(t, s.BeginReserved("max", "k", 0, 0, 0, math.MaxInt64-1, math.MaxFloat64))
	expectError(t, s.BeginReserved("plus", "k", 0, math.MaxInt64, 0, 2, 0), ErrQuota)
	expectError(t, s.BeginReserved("plus", "k", 0, 0, math.MaxFloat64, 0, 1), ErrQuota)
	must(t, s.CompleteRead("max"))
}

func TestReservationTakeover(t *testing.T) {
	path := setup(t)
	old := open(t, path, "same")
	must(t, old.BeginReserved("lost", "k1", 0, 7, 0, 7, 0))
	next := open(t, path, "same")
	counts(t, next, 0, 1)
	expectError(t, old.Commit("lost", row()), ErrReplaced)
	expectError(t, old.CompleteRead("lost"), ErrReplaced)
	expectError(t, next.Commit("lost", row()), ErrConflict)
	expectError(t, next.CompleteRead("lost"), ErrConflict)
	expectError(t, next.BeginReserved("other", "k2", 0, 0, 0, 0, 0), ErrBlocked)
	var tokens int
	must(t, next.db.QueryRow("SELECT json_extract(CAST(data AS TEXT),'$.reservation.tokens') FROM extra WHERE name='hybrid_unresolved'").Scan(&tokens))
	if tokens != 7 {
		t.Fatal(tokens)
	}
}

func TestReservationWriteFault(t *testing.T) {
	path := setup(t)
	s := open(t, path, "a")
	must(t, s.BeginReserved("lost", "k1", 0, 7, 0, 7, 0))
	_, err := s.db.Exec("CREATE TRIGGER skip BEFORE UPDATE ON extra WHEN NEW.name='hybrid_settled' BEGIN SELECT RAISE(IGNORE); END")
	must(t, err)
	if err := s.Commit("lost", row()); err == nil {
		t.Fatal("lost settlement acknowledged")
	}
	counts(t, s, 1, 0)
	used, spent, err := s.Quota("k1", 0)
	must(t, err)
	if used != 0 || spent != 0 {
		t.Fatal(used, spent)
	}
	_, err = s.db.Exec("DROP TRIGGER skip")
	must(t, err)
	expectError(t, s.CompleteRead("lost"), ErrConflict)
	changed := row()
	changed["credit"] = .9
	expectError(t, s.Commit("lost", changed), ErrConflict)
	counts(t, s, 1, 0)
	expectError(t, s.BeginReserved("another", "k1", 0, 10, 0, 1, 0), ErrBlocked)
	must(t, s.Unresolved("lost"))
	must(t, s.Unresolved("lost"))
	must(t, s.Close())
	next := open(t, path, "b")
	counts(t, next, 0, 1)
	expectError(t, next.Begin("new"), ErrBlocked)
}

func TestAmbiguousEpochRefusesTakeover(t *testing.T) {
	path := setup(t)
	s := open(t, path, "one")
	must(t, s.BeginReserved("inflight", "k1", 0, 10, 0, 1, 0))
	_, err := s.db.Exec("INSERT INTO extra(name,data,stamp) SELECT name,data,stamp FROM extra WHERE name='hybrid_epoch'")
	must(t, err)
	expectError(t, s.CompleteRead("inflight"), ErrReplaced)
	if other, err := Open(path, "next"); err == nil {
		other.Close()
		t.Fatal("ambiguous writer accepted")
	} else {
		expectError(t, err, ErrInvalid)
	}
	var pending int
	must(t, s.db.QueryRow("SELECT count(*) FROM extra WHERE name='hybrid_intent'").Scan(&pending))
	if pending != 1 {
		t.Fatal("failed takeover changed prior work")
	}
}

func TestCorruptReservationFailsClosed(t *testing.T) {
	s := open(t, setup(t), "one")
	must(t, s.BeginReserved("bad", "k1", 0, 10, 0, 1, 0))
	_, err := s.db.Exec("UPDATE extra SET data=CAST('{}' AS BLOB) WHERE name='hybrid_intent'")
	must(t, err)
	expectError(t, s.BeginReserved("next", "k1", 0, 10, 0, 1, 0), ErrInvalid)
	expectError(t, s.Begin("later"), ErrBlocked)
	counts(t, s, 1, 0)
}

func TestOverEstimateAndAbortAccounting(t *testing.T) {
	s := open(t, setup(t), "one")
	must(t, s.BeginReserved("r", "k1", 0, 5, .1, 1, .01))
	r := row()
	r["outcome"], r["credit"], r["status"] = "client_aborted", .2, 499
	must(t, s.Commit("r", r))
	expectError(t, s.BeginReserved("a", "k1", 0, 5, .1, 1, .01), ErrQuota)
	must(t, s.BeginReserved("b", "k1", 0, 5, 0, 5, 0))
	must(t, s.CompleteRead("b"))
	used, spent, err := s.Quota("k1", 0)
	must(t, err)
	if used != 0 || spent != .2 {
		t.Fatal(used, spent)
	}
}

func TestReviewHoldsOnlyAffectedQuotaAcrossRestart(t *testing.T) {
	path := setup(t)
	s := open(t, path, "one")
	must(t, s.BeginReserved("interrupt", "k1", 0, 10, .3, 8, .2))
	event := map[string]any{"at": 1700000000.125, "model": "test", "realm": "cn", "account": "mock", "key": "k1", "outcome": "upstream_aborted", "status": 502, "usage_missing": true, "review_required": true}
	must(t, s.Commit("interrupt", event))
	must(t, s.Commit("interrupt", event))
	counts(t, s, 0, 0)
	must(t, s.Close())
	s = open(t, path, "two")
	expectError(t, s.BeginReserved("interrupt", "k1", 0, 10, .3, 1, 0), ErrDuplicate)
	expectError(t, s.BeginReserved("tooMuch", "k1", 0, 10, .3, 3, 0), ErrQuota)
	expectError(t, s.BeginReserved("tooCostly", "k1", 0, 10, .3, 1, .15), ErrQuota)
	must(t, s.BeginReserved("fits", "k1", 0, 10, .3, 2, .1))
	must(t, s.BeginReserved("other", "k2", 0, 10, .3, 10, .3))
}
