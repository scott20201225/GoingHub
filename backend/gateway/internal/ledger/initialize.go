package ledger

import (
	"crypto/rand"
	"database/sql"
	"encoding/json"
	"fmt"
	"math/big"
	"net/url"
	"os"
	"path/filepath"
	"strings"
)

// Keep the stored DDL (including whitespace) identical to wb_usage_sqlite._SCHEMA
// and wb_ledger._create. Python validates sqlite_master against a fresh database.
const initialSchema = `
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
PRAGMA user_version=1;`

// InitializeEmpty explicitly creates a v1 primary in an existing empty directory.
// It never imports history, takes ownership of a writer epoch or replaces a file.
// The caller must keep other writers out of the directory during initialization.
func InitializeEmpty(dir string) error {
	return initializeEmpty(dir, buildEmpty)
}

func removeInitialFile(path string, created os.FileInfo) {
	if info, err := os.Lstat(path); err == nil && os.SameFile(created, info) {
		os.Remove(path)
	}
}

func initializeEmpty(dir string, build func(string) error) error {
	if !validID(dir) {
		return ErrInvalid
	}
	dir, err := filepath.Abs(dir)
	if err != nil {
		return err
	}
	original, err := os.Lstat(dir)
	if err != nil {
		return err
	}
	if !original.IsDir() {
		return fmt.Errorf("ledger: expected a directory, not a file or link: %w", ErrInvalid)
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		return err
	}
	if len(entries) != 0 {
		return fmt.Errorf("ledger: initialization requires an empty directory: %w", os.ErrExist)
	}

	// An exclusive staging directory also serializes competing initializers.
	const staging = ".ledger-init"
	work := filepath.Join(dir, staging)
	if err := os.Mkdir(work, 0700); err != nil {
		return err
	}
	stageInfo, err := os.Lstat(work)
	if err != nil || !stageInfo.IsDir() {
		return ErrReplaced
	}
	defer removeInitialFile(work, stageInfo)
	f, err := os.CreateTemp(work, "primary-*.sqlite3")
	if err != nil {
		return err
	}
	path := f.Name()
	created, statErr := f.Stat()
	if statErr == nil {
		defer removeInitialFile(path, created)
	}
	if err := f.Close(); err != nil {
		return err
	}
	if statErr != nil {
		return statErr
	}
	if err := build(path); err != nil {
		return fmt.Errorf("initialize ledger: %w", err)
	}

	// Check again after building. Link publishes the closed, verified file in
	// one no-replace operation, even if a target appears after the check.
	entries, err = os.ReadDir(dir)
	if err != nil {
		return err
	}
	if len(entries) != 1 || entries[0].Name() != staging || !entries[0].IsDir() {
		return fmt.Errorf("ledger: directory changed during initialization: %w", os.ErrExist)
	}
	current, err := os.Lstat(dir)
	if err != nil || !os.SameFile(original, current) {
		return ErrReplaced
	}
	info, err := os.Lstat(path)
	if err != nil || !os.SameFile(created, info) {
		return ErrReplaced
	}
	return os.Link(path, filepath.Join(dir, "ledger.sqlite3"))
}

func buildEmpty(path string) (err error) {
	generation, err := rand.Int(rand.Reader, big.NewInt(1<<60))
	if err != nil {
		return err
	}
	state, err := json.Marshal(map[string]any{
		"offset": 0, "rows": 0, "requests": 0, "tokens": 0, "credit": json.Number("0.0"),
		"legacy": false, "skipped": 0, "generation": generation.Int64(), "archived": 0,
	})
	if err != nil {
		return err
	}
	name := filepath.ToSlash(path)
	if !strings.HasPrefix(name, "/") {
		name = "/" + name
	}
	uri := url.URL{Scheme: "file", Path: name, RawQuery: "mode=rw&_pragma=trusted_schema(OFF)&_pragma=synchronous(FULL)"}
	db, err := sql.Open("sqlite", uri.String())
	if err != nil {
		return err
	}
	defer func() {
		if closeErr := db.Close(); err == nil {
			err = closeErr
		}
	}()
	tx, err := db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if _, err = tx.Exec(initialSchema); err != nil {
		return err
	}
	if _, err = tx.Exec(fmt.Sprintf("PRAGMA application_id=%d", applicationID)); err != nil {
		return err
	}
	if err = one(tx, "INSERT INTO metadata VALUES(1,?)", string(state)); err != nil {
		return err
	}
	if err = verify(tx); err != nil {
		return err
	}
	return tx.Commit()
}
