package main

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"testing"
	"time"
	"workbuddy2api-hub/wb-gateway/internal/ledger"
)

func autoFiles(t *testing.T) (string, string) {
	t.Helper()
	dir, usage := t.TempDir(), t.TempDir()
	raw := fmt.Sprintf(`{"uid":"mock-cn-acct-1","realm":"cn","domain":"copilot.tencent.com","product":"workbuddy","accessToken":"mock-at-1","enabled":true,"expiresAt":%d,"credits":500}`, time.Now().Add(time.Hour).Unix())
	if err := os.WriteFile(filepath.Join(dir, "mock-cn-acct-1.json"), []byte(raw), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "settings.json"), []byte(`{"usage_storage":"sqlite","api_keys":[{"id":"k_test_1","key":"wb-test-key-01","realm":"cn","enabled":true}]}`), 0600); err != nil {
		t.Fatal(err)
	}
	return dir, usage
}

func TestAutonomousPolicyRecovery(t *testing.T) {
	dir, _ := autoFiles(t)
	w := diskWatcher{dir: dir, engine: &deepEngine{resident: true, standalone: true}}
	now := time.Now()
	if !w.reload(now) {
		t.Fatal("initial local policy")
	}
	old := w.engine.policy.Load()
	if old.ValidUntil != 0 || len(old.Accounts) != 1 || !old.current() {
		t.Fatal("missing local authority")
	}
	if !w.reload(now.Add(24*time.Hour)) || old == w.engine.policy.Load() {
		t.Fatal("scheduled re-read")
	}
	file := filepath.Join(dir, "settings.json")
	original, _ := os.ReadFile(file)
	if err := os.WriteFile(file, []byte("{"), 0600); err != nil {
		t.Fatal(err)
	}
	if w.reload(now) || w.engine.policy.Load() != nil || old.current() {
		t.Fatal("malformed revision retained")
	}
	if err := os.WriteFile(file, original, 0600); err != nil {
		t.Fatal(err)
	}
	if !w.reload(now) {
		t.Fatal("valid revision not recovered")
	}
	sub := filepath.Join(dir, ".wb-data-backup")
	if err := os.Mkdir(sub, 0700); err != nil {
		t.Fatal(err)
	}
	for _, phase := range []string{"pending", "applying", "unknown"} {
		if err := os.WriteFile(filepath.Join(sub, "state.json"), []byte(fmt.Sprintf(`{"phase":%q}`, phase)), 0600); err != nil {
			t.Fatal(err)
		}
		if w.reload(now) {
			t.Fatal("accepted restore state", phase)
		}
	}
}

func TestAutonomousColdBootAndLock(t *testing.T) {
	dir, usage := autoFiles(t)
	args := []string{"--accounts-dir", dir, "--usage-dir", usage, "--listen", "127.0.0.1:0"}
	for i := 0; i < 2; i++ {
		ctx, cancel := context.WithTimeout(context.Background(), 12*time.Second)
		r, w := io.Pipe()
		result := make(chan error, 1)
		start := args
		if i == 0 {
			start = append(start, "--init-ledger")
		}
		go func() { err := runDisk(ctx, start, w); w.CloseWithError(err); result <- err }()
		var ready struct {
			Addr string `json:"listen_addr"`
		}
		if err := json.NewDecoder(bufio.NewReader(r)).Decode(&ready); err != nil {
			cancel()
			t.Fatal(err)
		}
		r.Close()
		other, stop := context.WithTimeout(ctx, 2*time.Second)
		err := runDisk(other, args, io.Discard)
		stop()
		if err == nil || err.Error() != "usage directory locked or inaccessible" {
			cancel()
			t.Fatal("competing listener", err)
		}
		client := http.Client{Timeout: 3 * time.Second, Transport: &http.Transport{DisableKeepAlives: true}}
		for path, status := range map[string]int{"/health": 200, "/v1/models": 401, "/settings": 404} {
			resp, e := client.Get("http://" + ready.Addr + path)
			if e != nil {
				cancel()
				t.Fatal(e)
			}
			resp.Body.Close()
			if resp.StatusCode != status {
				cancel()
				t.Fatalf("%s got %d", path, resp.StatusCode)
			}
		}
		cancel()
		if err := <-result; err != nil {
			t.Fatal(err)
		}
	}
}

func TestAutonomousAccountLimits(t *testing.T) {
	dir, usage := autoFiles(t)
	if err := ledger.InitializeEmpty(usage); err != nil {
		t.Fatal(err)
	}
	d, err := openDeep(filepath.Join(usage, "ledger.sqlite3"), "test-day")
	if err != nil {
		t.Fatal(err)
	}
	defer d.store.Close()
	p, err := readDiskPolicy(dir)
	if err != nil {
		t.Fatal(err)
	}
	if err = p.localLimits([]byte(`{"stats_tz_beijing":true,"limits":{"model_daily_token_limit":{"global":100,"cn":7},"daily_token_limit":{"global":15}}}`)); err != nil {
		t.Fatal(err)
	}
	midnight := p.dayStart(time.Date(2026, 1, 1, 17, 0, 0, 0, time.UTC))
	if midnight != time.Date(2026, 1, 1, 16, 0, 0, 0, time.UTC).Unix() {
		t.Fatal("wrong quota window")
	}
	p.Since = 100
	for i, at := range []int{99, 100, 101} {
		id := fmt.Sprint("rid-", i)
		row := map[string]any{"at": at, "account": "mock-cn-acct-1", "realm": "cn", "model": "test", "outcome": "completed", "status": 200, "key": "test", "credit": 0.1, "prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}
		if i == 2 {
			row["outcome"] = "client_aborted"
			row["status"] = 499
		}
		if err = d.store.Begin(id); err != nil {
			t.Fatal(err)
		}
		if err = d.store.Commit(id, row); err != nil {
			t.Fatal(err)
		}
	}
	for model, want := range map[string]int{"test": 0, "other": 1} {
		allowed, err := d.dailyAllowed(p, p.Accounts, model)
		if err != nil || len(allowed) != want {
			t.Fatal(model, err, len(allowed))
		}
	}
	p.daily["cn"] = dailyGuard{tokens: 7}
	if a, err := d.dailyAllowed(p, p.Accounts, "other"); err != nil || len(a) != 0 {
		t.Fatal("account daily cap")
	}
}

func TestDailyAllowedExemptsFreeModelsFromCreditCap(t *testing.T) {
	dir, usage := autoFiles(t)
	if err := ledger.InitializeEmpty(usage); err != nil {
		t.Fatal(err)
	}
	d, err := openDeep(filepath.Join(usage, "ledger.sqlite3"), "test-day")
	if err != nil {
		t.Fatal(err)
	}
	defer d.store.Close()
	p, err := readDiskPolicy(dir)
	if err != nil {
		t.Fatal(err)
	}
	if len(p.Accounts) == 0 {
		t.Fatal("expected disk accounts")
	}
	realm := p.Accounts[0].Realm
	p.Since = 100
	p.daily = map[string]dailyGuard{realm: {credits: 1}}
	if err := d.store.Begin("rid-credit"); err != nil {
		t.Fatal(err)
	}
	row := map[string]any{"at": 101, "account": p.Accounts[0].UID, "realm": realm, "model": "paid-model", "outcome": "completed", "status": 200, "key": "test", "credit": 2.0, "prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}
	if err := d.store.Commit("rid-credit", row); err != nil {
		t.Fatal(err)
	}
	if a, err := d.dailyAllowed(p, p.Accounts, "paid-model"); err != nil || len(a) != 0 {
		t.Fatalf("paid model blocked by daily credit cap: len=%d err=%v", len(a), err)
	}
	if a, err := d.dailyAllowed(p, p.Accounts, "hy4flash-free"); err != nil || len(a) != len(p.Accounts) {
		t.Fatalf("free model exempt from daily credit cap: len=%d want=%d err=%v", len(a), len(p.Accounts), err)
	}
	p.daily = map[string]dailyGuard{realm: {tokens: 7}}
	if a, err := d.dailyAllowed(p, p.Accounts, "hy4flash-free"); err != nil || len(a) != 0 {
		t.Fatalf("daily token cap still applies to free models: len=%d err=%v", len(a), err)
	}
}
