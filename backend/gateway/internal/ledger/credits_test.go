package ledger

import (
	"errors"
	"fmt"
	"math"
	"sync"
	"testing"
	"time"
)

func recordCharge(t *testing.T, s *Store, id string, at, credit float64, fields map[string]any) {
	t.Helper()
	r := row()
	r["kind"], r["at"], r["credit"], r["total_tokens"] = "chat", at, credit, 10
	for k, v := range fields {
		r[k] = v
	}
	must(t, s.Begin(id))
	must(t, s.Commit(id, r))
}

func TestEstimateCreditsSamples(t *testing.T) {
	s := open(t, setup(t), "estimate")
	for i, fields := range []map[string]any{
		{"realm": "intl"}, {"model": "other"}, {"kind": "image"}, {"kind": "embedding"},
		{"outcome": "failed"}, {"outcome": "client_aborted"}, {"usage_missing": true},
		{"total_tokens": 0, "prompt_tokens": 0, "completion_tokens": 0},
	} {
		recordCharge(t, s, fmt.Sprint(i), 10, 100, fields)
	}
	recordCharge(t, s, "dollar", 11, 0, map[string]any{"cost_usd": 200, "credit_estimate": 90})
	if got := s.EstimateCredits("cn", "test", 20); got != 0 {
		t.Fatal(got)
	}
	recordCharge(t, s, "legacy", 12, 3.5, map[string]any{"kind": nil, "total_tokens": 0})
	recordCharge(t, s, "lower", 13, 4, nil)
	for _, c := range []struct {
		realm, model string
		tokens       int64
		want         float64
	}{
		{"cn", "test", 20, 10}, {"cn", "test", 3, 1.5}, {"intl", "test", 3, 30}, {"cn", "other", 3, 30},
		{"cn", "unknown", 3, 0}, {"", "test", 1, 0}, {"cn", "", 1, 0}, {"cn", "test", -1, 0}, {"cn", "test", 0, 0},
	} {
		if got := s.EstimateCredits(c.realm, c.model, c.tokens); got != c.want {
			t.Errorf("%+v got %g", c, got)
		}
	}
	recordCharge(t, s, "higher", 14, 8, nil)
	if got := s.EstimateCredits("cn", "test", 10); got != 8 {
		t.Fatal(got)
	}
	must(t, s.Close())
	if got := s.EstimateCredits("cn", "test", 10); got != 0 {
		t.Fatal(got)
	}
}

func TestEstimateCreditsJournalRows(t *testing.T) {
	s := open(t, setup(t), "journal")
	// Model a legacy prompt-only request and rows that cannot be samples.
	_, err := s.db.Exec(`INSERT INTO events
		(id,at,realm,account,model,outcome,n,prompt_tokens,total_tokens,credit,raw)
		VALUES
		(1,10,'cn','mock','test','completed',1,8,NULL,2,CAST('{}' AS BLOB)),
		(-1,11,'cn','mock','test','completed',1,1,1,100,CAST('{}' AS BLOB)),
		(2,12,'cn','other','test','completed',2,1,1,100,CAST('{}' AS BLOB)),
		(3,13,'cn','other','test','completed',1,1,1,100,CAST('{"_agg_count":1}' AS BLOB)),
		(4,14,'cn','other','test','completed',1,1,1,100,CAST('{"error":true}' AS BLOB)),
		(5,15,'cn','other','test','completed',1,1,1,100,CAST('bad' AS BLOB)),
		(6,16,'cn','other','test','completed',1,1,1,100,CAST('null' AS BLOB))`)
	must(t, err)
	if got := s.EstimateCredits("cn", "test", 16); got != 4 {
		t.Fatal(got)
	}
	got, err := s.AccountSpend("mock", 0)
	must(t, err)
	if got != 2 {
		t.Fatal(got)
	}
}

func TestEstimateCreditsWindowAndCache(t *testing.T) {
	s := open(t, setup(t), "window")
	recordCharge(t, s, "old", 1, 90, nil)
	recordCharge(t, s, "edge", 2, 5, nil)
	for i := 1; i < rateSamples; i++ {
		recordCharge(t, s, fmt.Sprintf("recent-%d", i), float64(i+2), 1, nil)
	}
	recordCharge(t, s, "unrelated", 100, 60, map[string]any{"kind": "video"})
	if got := s.EstimateCredits("cn", "test", 10); got != 5 {
		t.Fatal(got)
	}
	recordCharge(t, s, "new", 101, 1, nil)
	if got := s.EstimateCredits("cn", "test", 10); got != 5 {
		t.Fatal("expected conservative cached rate", got)
	}
	k := rateKey{"cn", "test"}
	e := s.rates[k]
	e.until = time.Now().Add(-time.Second)
	s.rates[k] = e
	if got := s.EstimateCredits("cn", "test", 10); got != 1 {
		t.Fatal("expired", got)
	}
	for i := 0; i < rateEntries+2; i++ {
		s.EstimateCredits("cn", fmt.Sprint(i), 1)
	}
	if len(s.rates) != rateEntries {
		t.Fatal(len(s.rates))
	}
}

func TestAccountSpendSnapshot(t *testing.T) {
	path := setup(t)
	s := open(t, path, "before")
	const snapshot = 1700000000.125
	recordCharge(t, s, "before", snapshot-.001, 50, nil)
	recordCharge(t, s, "equal", snapshot, 50, nil)
	recordCharge(t, s, "after", snapshot+.001, .25, nil)
	recordCharge(t, s, "abort", snapshot+.002, .5, map[string]any{"outcome": "client_aborted"})
	recordCharge(t, s, "failed", snapshot+.003, 1, map[string]any{"outcome": "failed"})
	recordCharge(t, s, "media", snapshot+.004, 2, map[string]any{"kind": "image", "model": "other"})
	recordCharge(t, s, "other", snapshot+.005, 20, map[string]any{"account": "someone"})
	recordCharge(t, s, "usd", snapshot+.006, 0, map[string]any{"cost_usd": 500})
	must(t, s.Close())
	s = open(t, path, "restart")
	must(t, s.BeginReserved("pending", "k1", 0, 0, 0, 100, 90))
	for _, c := range []struct {
		uid         string
		since, want float64
	}{
		{"mock", snapshot, 3.75}, {"mock", 0, 103.75}, {"someone", snapshot, 20}, {"absent", snapshot, 0},
	} {
		got, err := s.AccountSpend(c.uid, c.since)
		if err != nil || got != c.want {
			t.Errorf("%+v got %g %v", c, got, err)
		}
	}
	for _, v := range []float64{-1, math.NaN(), math.Inf(1)} {
		if _, err := s.AccountSpend("mock", v); !errors.Is(err, ErrInvalid) {
			t.Fatal(err)
		}
	}
	must(t, s.CompleteRead("pending"))
	open(t, path, "replacement")
	if _, err := s.AccountSpend("mock", 0); !errors.Is(err, ErrReplaced) {
		t.Fatal(err)
	}
	if err := s.Close(); !errors.Is(err, ErrReplaced) {
		t.Fatal(err)
	}
	if _, err := s.AccountSpend("mock", 0); !errors.Is(err, ErrClosed) {
		t.Fatal(err)
	}
}

func TestConcurrentCreditReads(t *testing.T) {
	s := open(t, setup(t), "parallel")
	recordCharge(t, s, "initial", 1, 1, nil)
	var wg sync.WaitGroup
	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for j := 0; j < 20; j++ {
				rate := s.EstimateCredits("cn", "test", 10)
				total, err := s.AccountSpend("mock", 0)
				if rate < 1 || rate > 9 || total < rate || err != nil {
					t.Errorf("%g %g %v", rate, total, err)
					return
				}
			}
		}()
	}
	for i := 2; i <= 9; i++ {
		recordCharge(t, s, fmt.Sprint(i), float64(i), float64(i), nil)
	}
	wg.Wait()
	if got := s.EstimateCredits("cn", "test", 10); got != 9 {
		t.Fatal(got)
	}
}
