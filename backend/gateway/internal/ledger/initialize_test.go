package ledger

import (
	"bytes"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
)

func TestInitializeEmpty(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "usage #1 % 上海")
	must(t, os.Mkdir(dir, 0700))
	if s, err := Open(dir, "before"); err == nil {
		s.Close()
		t.Fatal("Open initialized a missing ledger")
	}
	must(t, InitializeEmpty(dir))
	entries, err := os.ReadDir(dir)
	must(t, err)
	if len(entries) != 1 || entries[0].Name() != "ledger.sqlite3" || !entries[0].Type().IsRegular() {
		t.Fatalf("unexpected entries: %v", entries)
	}
	path := filepath.Join(dir, "ledger.sqlite3")
	s := open(t, dir, "first")
	counts(t, s, 0, 0)
	must(t, s.Begin("request"))
	must(t, s.Commit("request", row()))
	must(t, s.Close())
	before, err := os.ReadFile(path)
	must(t, err)
	if err := InitializeEmpty(dir); !errors.Is(err, os.ErrExist) {
		t.Fatalf("reinitialization: %v", err)
	}
	after, err := os.ReadFile(path)
	must(t, err)
	if !bytes.Equal(before, after) {
		t.Fatal("modified existing ledger")
	}
	s = open(t, path, "second")
	total, _, err := s.Quota("k1", 0)
	must(t, err)
	if total != 7 {
		t.Fatalf("reopen quota: %d", total)
	}
}

func TestInitializeEmptyRefusesExistingData(t *testing.T) {
	if InitializeEmpty("") == nil {
		t.Fatal("empty path")
	}
	missing := filepath.Join(t.TempDir(), "missing")
	if err := InitializeEmpty(missing); !errors.Is(err, os.ErrNotExist) {
		t.Fatal(err)
	}
	if _, err := os.Stat(missing); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("created missing directory")
	}
	for _, name := range []string{"usage.jsonl", "usage.sqlite3", "ledger.sqlite3", "ledger.sqlite3-wal", "ledger.sqlite3-shm", ".hidden", "nested", ".ledger-init"} {
		t.Run(name, func(t *testing.T) {
			dir := t.TempDir()
			path := filepath.Join(dir, name)
			folder := name == "nested" || name == ".ledger-init"
			if folder {
				must(t, os.Mkdir(path, 0700))
			} else {
				must(t, os.WriteFile(path, []byte("opaque"), 0600))
				if InitializeEmpty(path) == nil {
					t.Fatal("accepted a file as directory")
				}
			}
			if err := InitializeEmpty(dir); !errors.Is(err, os.ErrExist) {
				t.Fatalf("nonempty dir: %v", err)
			}
			entries, err := os.ReadDir(dir)
			must(t, err)
			if len(entries) != 1 || entries[0].Name() != name || entries[0].IsDir() != folder {
				t.Fatal("directory changed")
			}
			if !folder {
				content, err := os.ReadFile(path)
				must(t, err)
				if string(content) != "opaque" {
					t.Fatal("overwrote existing data")
				}
			}
		})
	}
}

func TestInitializeEmptyRejectsSymlink(t *testing.T) {
	target := t.TempDir()
	link := filepath.Join(t.TempDir(), "linked")
	if err := os.Symlink(target, link); err != nil {
		t.Skipf("directory symlinks unavailable: %v", err)
	}
	if err := InitializeEmpty(link); err == nil {
		t.Fatal("followed directory symlink")
	}
	entries, err := os.ReadDir(target)
	must(t, err)
	if len(entries) != 0 {
		t.Fatal("modified symlink target")
	}
}

func TestInitializeEmptyCompetingCreators(t *testing.T) {
	dir := t.TempDir()
	ready := make(chan struct{})
	done := make(chan error, 2)
	for i := 0; i < 2; i++ {
		go func() { <-ready; done <- InitializeEmpty(dir) }()
	}
	close(ready)
	first, second := <-done, <-done
	if first == nil {
		first, second = second, first
	}
	if !errors.Is(first, os.ErrExist) || second != nil {
		t.Fatalf("expected exactly one success: %v, %v", first, second)
	}
	counts(t, open(t, dir, "winner"), 0, 0)
}

// Run the actual Python schema comparator, not a copy of its verification SQL.
func TestInitializeEmptyPythonRoundTrip(t *testing.T) {
	python, err := exec.LookPath("python")
	if err != nil {
		python, err = exec.LookPath("python3")
	}
	if err != nil {
		t.Skip("Python unavailable")
	}
	root, err := filepath.Abs("../../../backend")
	must(t, err)
	dir := t.TempDir()
	check := func(code string) {
		t.Helper()
		cmd := exec.Command(python, "-X", "utf8", "-I", "-B", "-c", `
import sys, json, pathlib
sys.path.insert(0,sys.argv[1])
import wb_ledger as ledger
directory = pathlib.Path(sys.argv[2])
state = ledger.validate(directory / ledger.NAME)
db = ledger.Ledger(directory, lambda row: "cn")
`+code, root, dir)
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("%v: %s", err, out)
		}
	}
	must(t, InitializeEmpty(dir))
	check(`
assert state.keys() == ledger._blank().keys()
assert 0 <= state["generation"] < 2**60
assert state == dict(ledger._blank(), generation=state["generation"])
assert db.status()["rows"] == 0
with db.connect() as cx:
    assert cx.execute("SELECT count(*) FROM extra").fetchone() == (0,)
`)
	s := open(t, dir, "go")
	must(t, s.Begin("from-go"))
	must(t, s.Commit("from-go", row()))
	must(t, s.Close())
	check(`
assert state["rows"] == 1 and state["tokens"] == 7
with db.open("rb",None) as src:
    event = json.loads(src.read())
assert event["gateway_event_id"] == "from-go:0"
db.append(json.dumps(dict(at=1700000001, realm="cn", account="mock", key="k1",
                          model="test", total_tokens=3)).encode() + b"\n")
assert ledger.validate(directory / ledger.NAME)["tokens"] == 10
`)
	s = open(t, dir, "go-after-python")
	total, _, err := s.Quota("k1", 0)
	must(t, err)
	if total != 10 {
		t.Fatalf("quota after Python append: %d", total)
	}
}

func TestInitializeEmptyFailureAndLateFiles(t *testing.T) {
	dir := t.TempDir()
	fault := errors.New("simulated initialization failure")
	err := initializeEmpty(dir, func(path string) error {
		must(t, os.WriteFile(path, []byte("partial"), 0600))
		return fault
	})
	if !errors.Is(err, fault) {
		t.Fatal(err)
	}
	entries, err := os.ReadDir(dir)
	must(t, err)
	if len(entries) != 0 {
		t.Fatal("published failed build or left staging files")
	}
	for _, name := range []string{"usage.jsonl", "ledger.sqlite3"} {
		t.Run(name, func(t *testing.T) {
			dir := t.TempDir()
			target := filepath.Join(dir, name)
			err := initializeEmpty(dir, func(path string) error {
				must(t, buildEmpty(path))
				return os.WriteFile(target, []byte("untouched"), 0600)
			})
			if !errors.Is(err, os.ErrExist) {
				t.Fatal(err)
			}
			content, err := os.ReadFile(target)
			must(t, err)
			entries, err := os.ReadDir(dir)
			must(t, err)
			if len(entries) != 1 || string(content) != "untouched" {
				t.Fatal("modified late file or published ledger")
			}
		})
	}
}
