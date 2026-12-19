package ledger

import (
	"database/sql"
	"encoding/json"
	"errors"
	"math"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// Synthetic wb_usage_sqlite._SCHEMA + wb_ledger._create. No production
// directory, Python interpreter or pre-built database is required.
const schema = `
CREATE TABLE usage_checkpoint (id INTEGER PRIMARY KEY, state TEXT);
CREATE TABLE events (
 id INTEGER PRIMARY KEY, at NUMERIC, realm TEXT, account TEXT, model TEXT,
 key TEXT, outcome TEXT, n INTEGER, prompt_tokens INTEGER, completion_tokens INTEGER,
 reasoning_tokens INTEGER, cached_tokens INTEGER, total_tokens INTEGER,
 credit REAL, raw BLOB);
CREATE INDEX event_time ON events(at);
CREATE INDEX event_credit ON events(at DESC,id ASC) WHERE credit>0 AND id>0;
CREATE TABLE account_totals (
 account TEXT, model TEXT, first_id INTEGER, n INTEGER,
 prompt_tokens INTEGER, completion_tokens INTEGER, reasoning_tokens INTEGER,
 cached_tokens INTEGER, total_tokens INTEGER, PRIMARY KEY(account,model));
CREATE TABLE metadata(id INTEGER PRIMARY KEY,state TEXT NOT NULL);
CREATE TABLE extra(id INTEGER PRIMARY KEY,name TEXT,data BLOB,stamp INTEGER);
CREATE INDEX extra_name ON extra(name,id);
CREATE INDEX event_realm ON events(realm,id);
CREATE INDEX event_account ON events(account,id);
CREATE INDEX event_model ON events(model,id);
CREATE INDEX event_key ON events(key,id);
CREATE INDEX event_outcome ON events(outcome,id);
PRAGMA application_id=0x57424C31;
PRAGMA user_version=1;
INSERT INTO metadata VALUES(1,'{"offset":0,"rows":0,"requests":0,"tokens":0,"credit":0.0,"legacy":false,"skipped":0,"generation":1152921504606846975,"archived":0,"media_imported":true,"conversion":{"phase":"complete"}}');
`

func must(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}
func setup(t *testing.T) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "ledger.sqlite3")
	db, err := sql.Open("sqlite", path)
	must(t, err)
	defer db.Close()
	_, err = db.Exec(schema)
	must(t, err)
	_, err = db.Exec("PRAGMA journal_mode=WAL")
	must(t, err)
	return path
}

func open(t *testing.T, path, epoch string) *Store {
	t.Helper()
	store, err := Open(path, epoch)
	must(t, err)
	t.Cleanup(func() { store.Close() })
	return store
}

func row() map[string]any {
	return map[string]any{"at": 1700000000.125, "realm": "cn", "account": "mock", "key": "k1", "model": "test",
		"outcome": "completed", "status": 200, "credit": 0.0123456789, "prompt_tokens": 5.0, "completion_tokens": 2,
		"reasoning_tokens": 1, "cached_tokens": 3, "total_tokens": int64(7), "note": "上海😀\nsecond line"}
}

func counts(t *testing.T, s *Store, wantPending, wantUnknown int) {
	t.Helper()
	p, u, err := s.Counts()
	must(t, err)
	if p != wantPending || u != wantUnknown {
		t.Fatalf("counts (%d,%d), want (%d,%d)", p, u, wantPending, wantUnknown)
	}
}

func TestTransactionsAndReplay(t *testing.T) {
	path := setup(t)
	s := open(t, path, "e1")
	r := row()
	if err := s.Commit("abc", r); !errors.Is(err, ErrConflict) {
		t.Fatal(err)
	}
	must(t, s.Begin("abc"))
	if err := s.Begin("abc"); !errors.Is(err, ErrDuplicate) {
		t.Fatal(err)
	}
	counts(t, s, 1, 0)
	r["request_id"] = "spoof"
	must(t, s.Commit("abc", r))
	if r["request_id"] != "spoof" || r["gateway_event_id"] != nil {
		t.Fatal("mutated caller row")
	}
	must(t, s.Commit("abc", row()))
	if err := s.Unresolved("abc"); !errors.Is(err, ErrConflict) {
		t.Fatal(err)
	}
	r["credit"] = 1.0
	if err := s.Commit("abc", r); !errors.Is(err, ErrConflict) {
		t.Fatal(err)
	}
	must(t, s.Begin("next"))
	must(t, s.Commit("next", row()))
	counts(t, s, 0, 0)
	var first, n, p, c, reason, cached, total int64
	must(t, s.db.QueryRow("SELECT first_id,n,prompt_tokens,completion_tokens,reasoning_tokens,cached_tokens,total_tokens FROM account_totals").Scan(&first, &n, &p, &c, &reason, &cached, &total))
	if n != 2 || p != 10 || c != 4 || reason != 2 || cached != 6 || total != 14 {
		t.Fatal(n, p, c, reason, cached, total)
	}
	rows, err := s.db.Query("SELECT id,raw,typeof(raw) FROM events ORDER BY id")
	must(t, err)
	var offset int64
	for _, id := range []string{"abc", "next"} {
		if !rows.Next() {
			t.Fatal("missing event")
		}
		var idx int64
		var raw []byte
		var typ string
		must(t, rows.Scan(&idx, &raw, &typ))
		offset += int64(len(raw))
		if typ != "blob" || idx != offset || raw[len(raw)-1] != '\n' || (id == "abc" && first != idx) {
			t.Fatal("invalid JSONL offset")
		}
		var event map[string]any
		must(t, json.Unmarshal(raw, &event))
		if event["request_id"] != id || event["gateway_event_id"] != id+":0" || event["note"] != r["note"] {
			t.Fatal(event)
		}
	}
	if rows.Next() {
		t.Fatal("duplicate event")
	}
	must(t, rows.Err())
	must(t, rows.Close())
	var saved string
	must(t, s.db.QueryRow("SELECT state FROM metadata WHERE id=1").Scan(&saved))
	if !strings.Contains(saved, "1152921504606846975") || !strings.Contains(saved, `"media_imported":true`) || !strings.Contains(saved, `"phase":"complete"`) {
		t.Fatal(saved)
	}
	var markerJSON []byte
	var markerKey int64
	must(t, s.db.QueryRow("SELECT id,data FROM extra WHERE name='hybrid_settled' AND id=?", markerID("abc")).Scan(&markerKey, &markerJSON))
	// SHA256("abc") begins ba7816bf8f01cfea.
	if markerKey != -1-int64(0xba7816bf8f01cfea>>1) {
		t.Fatal(markerKey)
	}
	var m marker
	must(t, json.Unmarshal(markerJSON, &m))
	if m.ID != "abc" || m.Epoch != "e1" || m.Time <= 0 || len(m.Digest) != 64 {
		t.Fatal(m)
	}
	must(t, s.Close())
	must(t, s.Close())
	if err := s.Begin("closed"); !errors.Is(err, ErrClosed) {
		t.Fatal(err)
	}
	reopened := open(t, path, "e2")
	must(t, reopened.Commit("abc", row()))
	if err := reopened.Begin("abc"); !errors.Is(err, ErrDuplicate) {
		t.Fatal(err)
	}
	tokens, credit, err := reopened.Quota("k1", 0)
	must(t, err)
	if tokens != 14 || math.Abs(credit-0.0246913578) > 1e-14 {
		t.Fatal(tokens, credit)
	}
}

func TestRecoveryAndEpochFence(t *testing.T) {
	path := setup(t)
	old := open(t, path, "same")
	must(t, old.Begin("lost"))
	next := open(t, path, "same")
	counts(t, next, 0, 1)
	if err := old.Commit("lost", row()); !errors.Is(err, ErrReplaced) {
		t.Fatal(err)
	}
	if err := old.Close(); !errors.Is(err, ErrReplaced) {
		t.Fatal(err)
	}
	if err := next.Begin("new"); !errors.Is(err, ErrBlocked) {
		t.Fatal(err)
	}
	if err := next.Commit("lost", row()); !errors.Is(err, ErrConflict) {
		t.Fatal(err)
	}
	must(t, next.Unresolved("lost"))
	must(t, next.Close())
	restored := open(t, path, "new")
	counts(t, restored, 0, 1)
	if err := restored.Begin("late"); !errors.Is(err, ErrBlocked) {
		t.Fatal(err)
	}
	tok, credit, err := restored.Quota("k1", 0)
	must(t, err)
	if tok != 0 || credit != 0 {
		t.Fatal("fabricated usage")
	}
}

func TestUnresolvedAndClose(t *testing.T) {
	path := setup(t)
	s := open(t, path, "first")
	for _, id := range []string{"unknown", "known", "orphan"} {
		must(t, s.Begin(id))
	}
	must(t, s.Unresolved("unknown"))
	must(t, s.Unresolved("unknown"))
	if err := s.Begin("denied"); !errors.Is(err, ErrBlocked) {
		t.Fatal(err)
	}
	must(t, s.Commit("known", row()))
	counts(t, s, 1, 1)
	must(t, s.Close())
	next := open(t, path, "second")
	counts(t, next, 0, 2)
	tokens, _, err := next.Quota("k1", 0)
	must(t, err)
	if tokens != 7 {
		t.Fatal(tokens)
	}
}

func TestRollbackOnSilentWriteLoss(t *testing.T) {
	for _, target := range []string{"INSERT ON events", "INSERT ON account_totals", "UPDATE ON metadata", "UPDATE ON extra"} {
		t.Run(target, func(t *testing.T) {
			s := open(t, setup(t), "epoch")
			must(t, s.Begin("id"))
			_, err := s.db.Exec("CREATE TRIGGER skip BEFORE " + target + " BEGIN SELECT RAISE(IGNORE); END")
			must(t, err)
			if err := s.Commit("id", row()); err == nil {
				t.Fatal("false success")
			}
			counts(t, s, 1, 0)
			var events, totals int
			must(t, s.db.QueryRow("SELECT (SELECT count(*) FROM events),(SELECT count(*) FROM account_totals)").Scan(&events, &totals))
			if events != 0 || totals != 0 {
				t.Fatal(events, totals)
			}
			if err := s.Begin("other"); !errors.Is(err, ErrBlocked) {
				t.Fatal(err)
			}
			_, err = s.db.Exec("DROP TRIGGER skip")
			must(t, err)
			must(t, s.Commit("id", row()))
			counts(t, s, 0, 0)
		})
	}
}

func TestRefuseForeignAndReplacedFile(t *testing.T) {
	path := filepath.Join(t.TempDir(), "missing.sqlite3")
	if _, err := Open(path, "e"); err == nil {
		t.Fatal("created missing ledger")
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatal(err)
	}
	for _, statement := range []string{"PRAGMA user_version=2", "PRAGMA application_id=0", "DROP TABLE account_totals", "UPDATE metadata SET state='{}'"} {
		path := setup(t)
		db, err := sql.Open("sqlite", path)
		must(t, err)
		_, err = db.Exec(statement)
		must(t, err)
		must(t, db.Close())
		if _, err := Open(path, "e"); err == nil {
			t.Fatal(statement)
		}
	}
	path = setup(t)
	s := open(t, path, "e")
	must(t, s.Begin("lost"))
	// Release the idle handle so Windows permits an actual file replacement.
	s.db.SetMaxIdleConns(0)
	other := setup(t)
	must(t, os.Rename(other, path))
	if err := s.Commit("lost", row()); !errors.Is(err, ErrReplaced) {
		t.Fatal(err)
	}
	if _, _, err := s.Quota("k1", 0); !errors.Is(err, ErrReplaced) {
		t.Fatal(err)
	}
	if err := s.Close(); !errors.Is(err, ErrReplaced) {
		t.Fatal(err)
	}
	counts(t, open(t, path, "replacement"), 0, 0)
}

func TestQuotaAccountingAndAborts(t *testing.T) {
	path := setup(t)
	s := open(t, path, "now")
	for _, item := range []struct {
		id, key, outcome string
		at               int64
		status           int
	}{
		{"yesterday", "k1", "completed", 99, 200},
		{"boundary", "k1", "completed", 100, 200},
		{"failed", "k1", "failed", 101, 429},
		{"client", "k1", "client_aborted", 102, 499},
		{"upstream", "k1", "upstream_aborted", 103, 502},
		{"other", "k2", "completed", 104, 200},
	} {
		r := row()
		r["key"], r["at"], r["outcome"], r["status"] = item.key, item.at, item.outcome, item.status
		must(t, s.Begin(item.id))
		must(t, s.Commit(item.id, r))
	}
	for _, item := range []struct {
		key              string
		since, tokens, n int64
	}{
		{"k1", 100, 21, 4}, {"k1", 0, 28, 5}, {"k2", 100, 7, 1}, {"k2", 105, 0, 0}, {"absent", 0, 0, 0},
	} {
		tokens, credit, err := s.Quota(item.key, item.since)
		must(t, err)
		if tokens != item.tokens || math.Abs(credit-float64(item.n)*0.0123456789) > 1e-14 {
			t.Fatalf("quota %v: %d %.15f", item, tokens, credit)
		}
	}
	var n, total int
	must(t, s.db.QueryRow("SELECT n,total_tokens FROM account_totals").Scan(&n, &total))
	if n != 3 || total != 21 {
		t.Fatal("aborts in success totals", n, total)
	}
	var invalid int
	must(t, s.db.QueryRow(`SELECT count(*) FROM events WHERE outcome!='completed' AND json_extract(CAST(raw AS TEXT),'$.error') IS NOT 1`).Scan(&invalid))
	if invalid != 0 {
		t.Fatal("missing error flags")
	}
	must(t, s.Close())
	counts(t, open(t, path, "next"), 0, 0)
}

func TestInvalidTerminalDoesNotAcknowledge(t *testing.T) {
	s := open(t, setup(t), "e")
	must(t, s.Begin("r"))
	for key, value := range map[string]any{"outcome": "unresolved", "status": 503, "error": true, "total_tokens": 1.25, "credit": math.NaN(), "_agg_count": 3} {
		r := row()
		r[key] = value
		if err := s.Commit("r", r); !errors.Is(err, ErrConflict) {
			t.Fatal(key, err)
		}
	}
	counts(t, s, 1, 0)
	must(t, s.Unresolved("r"))
	if err := s.Commit("r", row()); !errors.Is(err, ErrConflict) {
		t.Fatal(err)
	}
	counts(t, s, 0, 1)
}

func TestStorageFaultBlocksAdmissionWithoutFalseSuccess(t *testing.T) {
	path := setup(t)
	s := open(t, path, "e")
	must(t, s.Begin("pending"))
	_, err := s.db.Exec("PRAGMA query_only=ON")
	must(t, err)
	if err := s.Commit("pending", row()); err == nil {
		t.Fatal("read-only write acknowledged")
	}
	counts(t, s, 1, 0)
	_, err = s.db.Exec("PRAGMA query_only=OFF")
	must(t, err)
	if err := s.Begin("later"); !errors.Is(err, ErrBlocked) {
		t.Fatal(err)
	}
	must(t, s.Close())
	counts(t, open(t, path, "next"), 0, 1)
}

func TestExistingIntentAndForeignMarker(t *testing.T) {
	path := setup(t)
	db, err := sql.Open("sqlite", path)
	must(t, err)
	_, err = db.Exec("INSERT INTO extra VALUES(?, 'hybrid_intent', ?, 1)", markerID("abc"), []byte(`{"request_id": "abc", "epoch": "python", "ts_ms": 1}`))
	must(t, err)
	_, err = db.Exec("INSERT INTO extra VALUES(7, 'task-progress.json', ?, 2)", []byte("unchanged"))
	must(t, err)
	must(t, db.Close())
	s := open(t, path, "new")
	counts(t, s, 0, 1)
	var data string
	must(t, s.db.QueryRow("SELECT data FROM extra WHERE id=7").Scan(&data))
	if data != "unchanged" {
		t.Fatal("unrelated data changed")
	}
	if err := s.Begin("new"); !errors.Is(err, ErrBlocked) {
		t.Fatal(err)
	}
	if err := s.Commit("abc", row()); !errors.Is(err, ErrConflict) {
		t.Fatal(err)
	}
}

func TestMarkerCollisionDoesNotOverwrite(t *testing.T) {
	s := open(t, setup(t), "e")
	_, err := s.db.Exec("INSERT INTO extra VALUES(?, 'hybrid_settled', ?, 1)", markerID("collision"), []byte(`{"request_id":"different","epoch":"e","digest":"d"}`))
	must(t, err)
	if err := s.Begin("collision"); !errors.Is(err, ErrInvalid) {
		t.Fatal(err)
	}
	var name string
	must(t, s.db.QueryRow("SELECT name FROM extra WHERE id=?", markerID("collision")).Scan(&name))
	if name != "hybrid_settled" {
		t.Fatal(name)
	}
}

func TestLegacyArchiveAndSettledCoexistence(t *testing.T) {
	path := setup(t)
	db, err := sql.Open("sqlite", path)
	must(t, err)
	// Python prune retains negative-ID aggregates outside the byte offsets
	// and keeps the original request marker even after removing the raw event.
	_, err = db.Exec(`INSERT INTO events VALUES(-4611686018427387904,100,'cn','mock','test','k1','completed',2,10,4,2,6,14,0.25,
 CAST('{"at":100,"_agg_count":2,"account":"mock","key":"k1","model":"test","realm":"cn","outcome":"completed","total_tokens":14,"prompt_tokens":10,"completion_tokens":4,"reasoning_tokens":2,"cached_tokens":6,"credit":0.25}' AS BLOB));
 INSERT INTO account_totals VALUES('mock','test',-4611686018427387904,2,10,4,2,6,14);
 UPDATE metadata SET state=json_set(state,'$.requests',2,'$.tokens',14,'$.archived',1,'$.credit',0.25);
 INSERT INTO extra(name,data,stamp) VALUES('hybrid_epoch',CAST('"python"' AS BLOB),1);`)
	must(t, err)
	_, err = db.Exec("INSERT INTO extra VALUES(?,'hybrid_settled',?,2)", markerID("prior"), []byte(`{"request_id":"prior","epoch":"python","ts_ms":1,"digest":"old"}`))
	must(t, err)
	must(t, db.Close())
	s := open(t, path, "go")
	if err := s.Begin("prior"); !errors.Is(err, ErrDuplicate) {
		t.Fatal(err)
	}
	if err := s.Commit("prior", row()); !errors.Is(err, ErrConflict) {
		t.Fatal(err)
	}
	must(t, s.Begin("current"))
	must(t, s.Commit("current", row()))
	var first, n, totals, offset, size int64
	must(t, s.db.QueryRow("SELECT first_id,n,total_tokens FROM account_totals").Scan(&first, &n, &totals))
	must(t, s.db.QueryRow("SELECT id,length(raw) FROM events WHERE id>0").Scan(&offset, &size))
	if first != -4611686018427387904 || n != 3 || totals != 21 || size != offset {
		t.Fatal(first, n, totals, size, offset)
	}
	tokens, credit, err := s.Quota("k1", 0)
	must(t, err)
	if err := s.BeginReserved("over-budget", "k1", 0, 0, 0.26, 1, 0.01); !errors.Is(err, ErrQuota) {
		t.Fatalf("archived spend missing from reservation: %v", err)
	}
	if tokens != 21 || credit != 0.25+0.0123456789 {
		t.Fatal(tokens, credit)
	}
	must(t, s.Close())
	counts(t, open(t, path, "reopen"), 0, 0)
}

func TestFailedRecoveryPreservesIntent(t *testing.T) {
	path := setup(t)
	s := open(t, path, "original")
	must(t, s.Begin("pending"))
	_, err := s.db.Exec(`CREATE TRIGGER missing BEFORE UPDATE ON extra WHEN NEW.name='hybrid_unresolved'
 BEGIN SELECT RAISE(IGNORE); END`)
	must(t, err)
	if err := s.Close(); err == nil {
		t.Fatal("reported successful recovery")
	}
	db, err := sql.Open("sqlite", path)
	must(t, err)
	var kind string
	must(t, db.QueryRow("SELECT name FROM extra WHERE id=?", markerID("pending")).Scan(&kind))
	if kind != intent {
		t.Fatal(kind)
	}
	_, err = db.Exec("DROP TRIGGER missing")
	must(t, err)
	must(t, db.Close())
	next := open(t, path, "retry")
	counts(t, next, 0, 1)
}

func TestTwoCallersOneIntent(t *testing.T) {
	s := open(t, setup(t), "epoch")
	results := make(chan error, 2)
	start := make(chan struct{})
	for i := 0; i < 2; i++ {
		go func() { <-start; results <- s.Begin("same") }()
	}
	close(start)
	a, b := <-results, <-results
	if !((a == nil && errors.Is(b, ErrDuplicate)) || (b == nil && errors.Is(a, ErrDuplicate))) {
		t.Fatal(a, b)
	}
	counts(t, s, 1, 0)
	for i := 0; i < 2; i++ {
		go func() { results <- s.Commit("same", row()) }()
	}
	a, b = <-results, <-results
	must(t, a)
	must(t, b)
	tokens, credit, err := s.Quota("k1", 0)
	must(t, err)
	if tokens != 7 || credit != 0.0123456789 {
		t.Fatal("duplicate settlement", tokens, credit)
	}
}

func TestSpecialPathAndNoSchemaChanges(t *testing.T) {
	from := setup(t)
	dir := filepath.Join(t.TempDir(), "offline #1 % 上海")
	must(t, os.Mkdir(dir, 0700))
	path := filepath.Join(dir, "ledger.sqlite3")
	must(t, os.Rename(from, path))
	snapshot := func() string {
		db, err := sql.Open("sqlite", path)
		must(t, err)
		defer db.Close()
		var text string
		must(t, db.QueryRow("SELECT group_concat(sql,';') FROM (SELECT sql FROM sqlite_master ORDER BY type,name)").Scan(&text))
		return text
	}
	before := snapshot()
	s := open(t, dir, "epoch")
	must(t, s.Begin("x"))
	must(t, s.Commit("x", row()))
	must(t, s.Close())
	if snapshot() != before {
		t.Fatal("v1 schema changed")
	}
}

func TestClearUnresolvedUnblocksStoreAndPreservesEvents(t *testing.T) {
	path := setup(t)
	s := open(t, path, "epoch")
	must(t, s.Begin("ok"))
	must(t, s.Commit("ok", row()))
	must(t, s.Begin("stuck"))
	must(t, s.Unresolved("stuck"))
	counts(t, s, 0, 1)
	if err := s.Begin("during-block"); !errors.Is(err, ErrBlocked) {
		t.Fatalf("expected ErrBlocked while unresolved exists, got %v", err)
	}
	cleared, err := s.ClearUnresolved()
	must(t, err)
	if cleared != 1 {
		t.Fatalf("expected 1 cleared row, got %d", cleared)
	}
	counts(t, s, 0, 0)
	clearedAgain, err := s.ClearUnresolved()
	must(t, err)
	if clearedAgain != 0 {
		t.Fatalf("expected 0 cleared on second call, got %d", clearedAgain)
	}
	must(t, s.Begin("after-unlock"))
	must(t, s.Commit("after-unlock", row()))
	tokens, _, err := s.Quota("k1", 0)
	must(t, err)
	if tokens != 14 {
		t.Fatalf("expected historical + post-unlock tokens 14, got %d", tokens)
	}
	must(t, s.Close())
}

func TestReviewAndReclassifyUnresolvedDoNotBlock(t *testing.T) {
	path := setup(t)
	s := open(t, path, "epoch")
	must(t, s.BeginReserved("r1", "k1", 0, 100, 10, 10, 1))
	must(t, s.Review("r1"))
	counts(t, s, 0, 0)
	// Review must not block subsequent reservations.
	must(t, s.BeginReserved("r2", "k1", 0, 100, 10, 5, 1))
	must(t, s.Commit("r2", row()))
	// Strict unresolved still blocks, but ReclassifyUnresolved converts it to
	// non-blocking review and clears the block.
	must(t, s.Begin("stuck"))
	must(t, s.Unresolved("stuck"))
	counts(t, s, 0, 1)
	if err := s.Begin("denied"); !errors.Is(err, ErrBlocked) {
		t.Fatalf("expected ErrBlocked before reclassify, got %v", err)
	}
	moved, err := s.ReclassifyUnresolved()
	must(t, err)
	if moved != 1 {
		t.Fatalf("expected 1 reclassified, got %d", moved)
	}
	counts(t, s, 0, 0)
	must(t, s.Begin("after"))
	must(t, s.Commit("after", row()))
	must(t, s.Close())
}

func TestReclassifyClearsCorruptAndClearReviewReleasesQuota(t *testing.T) {
	path := setup(t)
	s := open(t, path, "epoch")
	// Corrupt hybrid_unresolved row must be deleted, not skipped, so Begin stays open.
	must(t, s.Begin("corrupt"))
	must(t, s.Unresolved("corrupt"))
	_, err := s.db.Exec("UPDATE extra SET data=CAST('{bad' AS BLOB) WHERE name='hybrid_unresolved'")
	must(t, err)
	moved, err := s.ReclassifyUnresolved()
	must(t, err)
	if moved != 1 {
		t.Fatalf("expected 1 moved/cleaned, got %d", moved)
	}
	counts(t, s, 0, 0)
	must(t, s.Begin("after-corrupt"))
	must(t, s.Commit("after-corrupt", row()))

	// go_usage_review row with reservation holds quota until ClearUnresolved clears both.
	must(t, s.BeginReserved("reviewed", "k1", 0, 100, .3, 4, .2))
	must(t, s.Review("reviewed"))
	expectError(t, s.BeginReserved("blocked-by-hold", "k1", 0, 100, .3, 90, 0), ErrQuota)
	cleared, err := s.ClearUnresolved()
	must(t, err)
	if cleared != 1 {
		t.Fatalf("expected 1 cleared (go_usage_review), got %d", cleared)
	}
	must(t, s.BeginReserved("fits-after-clear", "k1", 0, 100, .3, 90, 0))
	must(t, s.CompleteRead("fits-after-clear"))
	must(t, s.Close())
}

func TestBeginReservedFreeBypassesUnresolvedButNotStorageFault(t *testing.T) {
	s := open(t, setup(t), "epoch")
	must(t, s.Begin("paid-stuck"))
	must(t, s.Unresolved("paid-stuck"))
	// Paid reservations fail closed while unresolved exists.
	expectError(t, s.BeginReserved("paid", "k1", 0, 0, 0, 1, 0), ErrBlocked)
	// Free-model reservations succeed despite unresolved markers.
	must(t, s.BeginReservedFree("free", "k1", 0, 100, 10, 1, 0))
	must(t, s.Commit("free", row()))
	// Storage fault must still fail closed even for free models.
	s.storageFault = true
	expectError(t, s.BeginReservedFree("free2", "k1", 0, 100, 10, 1, 0), ErrBlocked)
	// Clearing unresolved clears storageFault as well.
	_, err := s.ClearUnresolved()
	must(t, err)
	must(t, s.BeginReservedFree("free3", "k1", 0, 100, 10, 1, 0))
	must(t, s.CompleteRead("free3"))
	must(t, s.Close())
}

func TestReviewIdempotentAndLookupAcceptsReview(t *testing.T) {
	s := open(t, setup(t), "epoch")
	must(t, s.BeginReserved("rev-1", "k1", 0, 100, 10, 5, 1))
	must(t, s.Review("rev-1"))
	// Second Review call must be idempotent and never poison storageFault.
	must(t, s.Review("rev-1"))
	if s.StorageFault() {
		t.Fatal("idempotent Review tripped storageFault")
	}
	// Duplicate Begin / late Commit / CompleteRead / Unresolved return normal domain errors, not ErrInvalid/storageFault.
	expectError(t, s.BeginReserved("rev-1", "k1", 0, 100, 10, 5, 1), ErrDuplicate)
	expectError(t, s.Commit("rev-1", row()), ErrConflict)
	expectError(t, s.CompleteRead("rev-1"), ErrConflict)
	expectError(t, s.Unresolved("rev-1"), ErrConflict)
	if s.StorageFault() {
		t.Fatal("lookup on go_usage_review tripped storageFault")
	}
	// Store stays open for subsequent reservations.
	must(t, s.BeginReserved("rev-2", "k1", 0, 100, 10, 5, 1))
	must(t, s.Commit("rev-2", row()))
	must(t, s.Close())
}

func TestReclassifyValidatesReservationAndPreservesStorageFault(t *testing.T) {
	s := open(t, setup(t), "epoch")
	// Malformed JSON marker with a non-null invalid reservation must be deleted, not promoted to go_usage_review.
	must(t, s.Begin("bad-res"))
	must(t, s.Unresolved("bad-res"))
	_, err := s.db.Exec("UPDATE extra SET data=CAST(? AS BLOB) WHERE name='hybrid_unresolved'",
		`{"request_id":"bad-res","epoch":"epoch","reservation":{"key":"","tokens":-1,"credit":0}}`)
	must(t, err)
	moved, err := s.ReclassifyUnresolved()
	must(t, err)
	if moved != 1 {
		t.Fatalf("expected 1 cleaned row, got %d", moved)
	}
	must(t, s.BeginReserved("metered-ok", "k1", 0, 100, 10, 5, 1))
	must(t, s.Commit("metered-ok", row()))

	// Real storage fault must NOT be silently cleared by ReclassifyUnresolved().
	must(t, s.Begin("fault-req"))
	_, err = s.db.Exec("PRAGMA query_only=ON")
	must(t, err)
	if err := s.Commit("fault-req", row()); err == nil {
		t.Fatal("expected Commit failure under query_only=ON")
	}
	_, err = s.db.Exec("PRAGMA query_only=OFF")
	must(t, err)
	if !s.StorageFault() {
		t.Fatal("expected StorageFault() == true after write error")
	}
	_, err = s.ReclassifyUnresolved()
	must(t, err)
	if !s.StorageFault() {
		t.Fatal("ReclassifyUnresolved must not clear storageFault")
	}
	expectError(t, s.BeginReservedFree("free-blocked", "k1", 0, 100, 10, 1, 0), ErrBlocked)

	// Explicit ClearUnresolved clears storageFault.
	_, err = s.ClearUnresolved()
	must(t, err)
	if s.StorageFault() {
		t.Fatal("ClearUnresolved did not clear storageFault")
	}
	must(t, s.BeginReservedFree("free-ok", "k1", 0, 100, 10, 1, 0))
	must(t, s.CompleteRead("free-ok"))
	must(t, s.Close())
}

func TestPutStateBestEffortDoesNotTripStorageFault(t *testing.T) {
	s := open(t, setup(t), "epoch")
	_, err := s.db.Exec("PRAGMA query_only=ON")
	must(t, err)
	if err := s.PutStateBestEffort("cooldown", "pool", []byte(`{"v":1}`)); err == nil {
		t.Fatal("expected PutStateBestEffort error under query_only=ON")
	}
	_, err = s.db.Exec("PRAGMA query_only=OFF")
	must(t, err)
	if s.StorageFault() {
		t.Fatal("PutStateBestEffort must not trip storageFault")
	}
	must(t, s.Begin("still-open"))
	must(t, s.Commit("still-open", row()))
	must(t, s.Close())
}

func TestWriteLockedRetriesTransientBusyWithoutPoisoningStorageFault(t *testing.T) {
	s := open(t, setup(t), "epoch")
	attempts := 0
	err := s.write(func(tx *sql.Tx) error {
		attempts++
		if attempts == 1 {
			return errors.New("SQLITE_BUSY: database is locked")
		}
		return nil
	})
	must(t, err)
	if attempts != 2 {
		t.Fatalf("expected 2 attempts, got %d", attempts)
	}
	if s.StorageFault() {
		t.Fatal("transient SQLITE_BUSY recovery must not trip storageFault")
	}
	must(t, s.Begin("after-busy"))
	must(t, s.Commit("after-busy", row()))
	must(t, s.Close())
}
