package ledger

import (
	"bytes"
	"testing"
)

func TestStatePersistenceAndFencing(t *testing.T) {
	path := setup(t)
	s := open(t, path, "same")
	const key = "a/*:上海?\x00"
	must(t, s.PutState("video", key, []byte("old")))
	data := []byte{0, 1, 255}
	must(t, s.PutState("video", key, data))
	must(t, s.PutState("cooldown", key, []byte("until")))
	must(t, s.PutState("video", "empty", nil))
	next := open(t, path, "same")
	expectError(t, s.PutState("video", key, nil), ErrReplaced)
	expectError(t, s.DeleteState("video", key), ErrReplaced)
	_, err := s.States("video")
	expectError(t, err, ErrReplaced)
	videos, err := next.States("video")
	must(t, err)
	if len(videos) != 2 || !bytes.Equal(videos[key], data) || len(videos["empty"]) != 0 {
		t.Fatal(videos)
	}
	must(t, next.DeleteState("video", key))
	must(t, next.DeleteState("video", key))
	must(t, next.Close())
	last := open(t, path, "third")
	videos, err = last.States("video")
	must(t, err)
	if _, exists := videos[key]; exists || len(videos) != 1 {
		t.Fatal(videos)
	}
	cooldowns, err := last.States("cooldown")
	must(t, err)
	if len(cooldowns) != 1 || string(cooldowns[key]) != "until" {
		t.Fatal(cooldowns)
	}
}

func TestStateNamespace(t *testing.T) {
	s := open(t, setup(t), "one")
	for _, kind := range []string{"", "hybrid_epoch", "hybrid_intent", "hybrid_settled", "video:*", "VIDEO", "../video"} {
		expectError(t, s.PutState(kind, "a", nil), ErrConflict)
		expectError(t, s.DeleteState(kind, "a"), ErrConflict)
		_, err := s.States(kind)
		expectError(t, err, ErrConflict)
	}
	for _, key := range []string{"", " ", "\xff"} {
		expectError(t, s.PutState("video", key, nil), ErrConflict)
	}
	must(t, s.Begin("a"))
	must(t, s.PutState("video", "a", []byte("x")))
	must(t, s.DeleteState("video", "a"))
	counts(t, s, 1, 0)
	must(t, s.Commit("a", row()))
}

func TestStateCorruptionAndWriteFault(t *testing.T) {
	s := open(t, setup(t), "one")
	must(t, s.PutState("video", "job", []byte("old")))
	_, err := s.db.Exec("CREATE TRIGGER skip BEFORE UPDATE ON extra BEGIN SELECT RAISE(IGNORE); END")
	must(t, err)
	if s.PutState("video", "job", []byte("new")) == nil {
		t.Fatal("lost write acknowledged")
	}
	videos, err := s.States("video")
	must(t, err)
	if string(videos["job"]) != "old" {
		t.Fatal(videos)
	}
	expectError(t, s.Begin("new"), ErrBlocked)
	_, err = s.db.Exec("DROP TRIGGER skip; INSERT INTO extra(name,data,stamp) SELECT name,data,stamp FROM extra WHERE name GLOB 'hybrid_state_v1:*'")
	must(t, err)
	videos, err = s.States("video")
	expectError(t, err, ErrInvalid)
	if videos != nil || s.DeleteState("video", "job") == nil {
		t.Fatal("ambiguous state accepted")
	}
	var n int
	must(t, s.db.QueryRow("SELECT count(*) FROM extra WHERE name GLOB 'hybrid_state_v1:*'").Scan(&n))
	if n != 2 {
		t.Fatal(n)
	}
}
