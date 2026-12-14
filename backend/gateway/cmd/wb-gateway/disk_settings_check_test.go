package main

import (
	"bytes"
	"context"
	"errors"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func checkConfigFixture(t *testing.T) (string, string) {
	t.Helper()
	diskSettingsEnv(t)
	root := t.TempDir()
	dir := filepath.Join(root, "accounts")
	if err := os.Mkdir(dir, 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("WB_PROXY_CATALOG_DIR", filepath.Join(root, "catalog"))
	t.Setenv("WB_MEDIA_DIR", filepath.Join(root, "media"))
	t.Setenv("WB_POOL_SCOPE", "")
	t.Setenv("WB_POOL_SEPARATION", "0")
	t.Setenv("WB_EMBEDDINGS_ENABLED", "0")
	t.Setenv("WB_CN_CHAT_UPSTREAM", "http://127.0.0.1:1")
	diskFixtureAccount(t, dir, "fixture-cn", nil)
	return dir, filepath.Join(root, "absent-usage")
}

func TestDiskSettingsKeyPrecedence(t *testing.T) {
	dir, _ := checkConfigFixture(t)
	t.Setenv("API_KEY", "env-secret")
	for _, c := range []struct{ name, raw, id, accepted string }{
		{"environment", `{}`, "launcher", "env-secret"},
		{"override", `{"launcher_key":"file-secret"}`, "launcher", "env-secret"},
		{"legacy", `{"api_key_set":true,"api_key":"old-secret","launcher_key":"file-secret"}`, "legacy", "old-secret"},
		{"managed", `{"api_keys":[{"id":"managed","key":"panel-secret","realm":"cn","models":["glm-5.3"]}],"api_key_set":true,"api_key":"old-secret"}`, "managed", "panel-secret"},
		{"revoked", `{"api_keys":[],"api_key_set":true,"api_key":"old-secret","launcher_key":"file-secret"}`, "", ""},
		{"disabled", `{"api_keys":[{"id":"k","key":"panel-secret","enabled":false}]}`, "", ""},
		{"deleted", `{"api_keys":[{"id":"k","key":"","deleted_at":"yesterday"}]}`, "", ""},
	} {
		t.Run(c.name, func(t *testing.T) {
			if err := os.WriteFile(filepath.Join(dir, "settings.json"), []byte(c.raw), 0600); err != nil {
				t.Fatal(err)
			}
			p, err := readDiskPolicy(dir)
			if err != nil || !p.current() {
				t.Fatal("valid policy rejected", err)
			}
			if c.id == "" && len(p.Keys) != 0 || c.id != "" && (len(p.Keys) != 1 || p.Keys[0].ID != c.id) {
				t.Fatal("key policy mismatch")
			}
			cfg := p.local.filter(p, p.Config)
			for _, secret := range []string{"", "env-secret", "file-secret", "panel-secret", "old-secret", "wrong"} {
				lease, status, _ := dispatch.New().Acquire(context.Background(), cfg, dispatch.Input{Secret: secret, Realm: "cn", Model: "glm-5.3"}, nil)
				if secret != "" && secret == c.accepted {
					if status != 200 || lease == nil {
						t.Fatal("authorized request denied", status)
					}
					lease.Release(200)
				} else if lease != nil || status != 401 {
					t.Fatal("unexpected authorization", status)
				}
			}
		})
	}
	t.Setenv("API_KEY", "")
	var p deepPolicy
	if diskSettings([]byte(`{"launcher_key":"file-secret"}`), &p) != nil || len(p.Keys) != 1 || p.Keys[0].ID != "launcher" || p.Keys[0].Secret != "file-secret" {
		t.Fatal("launcher key lost")
	}
}

func TestDiskSettingsNoImplicitAuth(t *testing.T) {
	diskSettingsEnv(t)
	t.Setenv("API_KEY", "env-secret")
	for _, raw := range []string{`{"api_keys":null}`, `{"api_keys":"bad"}`, `{"api_key_set":true}`, `{"api_key_set":true,"api_key":""}`, `{"api_key": "orphan"}`, `{"api_key_set":false}`, `{"auth_disabled":true}`, `{"launcher_key":null}`, `{"API_KEYS":[]}`, `{"apiKeys":[]}`, `{"api-keys":[]}`, `{"api_keys":[{"id":"x","key":"credit","permissions":true}]}`} {
		if diskSettings([]byte(raw), new(deepPolicy)) == nil {
			t.Fatal("invalid auth policy activated fallback")
		}
	}
	for _, value := range []string{"", " ", "abc\r\n"} {
		t.Setenv("API_KEY", value)
		if diskSettings([]byte("{}"), new(deepPolicy)) == nil {
			t.Fatal("invalid environment secret accepted")
		}
	}
}

func checkConfigTree(t *testing.T, dir string) map[string]time.Time {
	t.Helper()
	files := map[string]time.Time{}
	err := filepath.WalkDir(dir, func(path string, entry fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		// Windows directory enumeration may cache the parent timestamp.
		info, err := os.Lstat(path)
		if err != nil {
			return err
		}
		files[path] = info.ModTime()
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	return files
}

func TestDiskCheckConfigReadOnly(t *testing.T) {
	dir, usage := checkConfigFixture(t)
	t.Setenv("API_KEY", "env-secret")
	diskFixtureAccount(t, dir, "expired", map[string]any{"expiresAt": time.Now().Unix() - 5})
	saveAuthority(t, filepath.Join(dir, "settings.json"), map[string]any{})
	before := checkConfigTree(t, filepath.Dir(dir))
	var out bytes.Buffer
	// Even conflicting startup options cannot start a worker, bootstrap a DB,
	// renew an expired account or try to use this invalid listener.
	args := []string{"--check-config", "--accounts-dir", dir, "--usage-dir", usage, "--init-ledger", "--panel", "--listen", "invalid"}
	if err := runDisk(context.Background(), args, &out); err != nil || out.String() != "{\"ok\":true}\n" {
		t.Fatal("preflight failed", err)
	}
	if !reflect.DeepEqual(before, checkConfigTree(t, filepath.Dir(dir))) {
		t.Fatal("preflight changed files")
	}
	if err := os.Remove(filepath.Join(dir, "settings.json")); err != nil {
		t.Fatal(err)
	}
	out.Reset()
	if err := runDisk(context.Background(), args, &out); err == nil || out.String() != "{\"ok\":false,\"reason\":\"settings\"}\n" {
		t.Fatal("missing settings reactivated fallback")
	}
	if _, err := os.Stat(filepath.Join(dir, "settings.json")); !os.IsNotExist(err) {
		t.Fatal("preflight wrote settings")
	}
}

func TestDiskCheckConfigReasons(t *testing.T) {
	for _, c := range []struct{ stage, raw string }{
		{"settings", `{"api_keys":[],"sensitive":"private"`},
		{"auth", `{"api_key_set":true,"api_key":"","launcher_key":"private"}`},
		{"auth", `{"auth_disabled":true,"api_keys":[]}`},
		{"accounts", `{"api_keys":[],"proxy_slots":"private"}`},
		{"providers", `{"api_keys":[],"embeddings":"private"}`},
		{"media", `{"api_keys":[],"media":{"video_max_seconds":-1}}`},
		{"restore", `{"api_keys":[]}`},
		{"policy", `{"api_keys":[]}`},
		{"", `{"api_keys":[],"launcher_key":"private"}`},
	} {
		t.Run(c.stage+"check", func(t *testing.T) {
			dir, usage := checkConfigFixture(t)
			t.Setenv("API_KEY", "private")
			if err := os.WriteFile(filepath.Join(dir, "settings.json"), []byte(c.raw), 0600); err != nil {
				t.Fatal(err)
			}
			if c.stage == "restore" {
				control := filepath.Join(dir, ".wb-data-backup")
				if err := os.Mkdir(control, 0700); err != nil {
					t.Fatal(err)
				}
				saveAuthority(t, filepath.Join(control, "state.json"), map[string]any{"phase": "restoring"})
			}
			args := []string{"--check-config", "--accounts-dir", dir, "--usage-dir", usage}
			if c.stage == "policy" {
				args = append(args, "--unknown", "private")
			}
			var out bytes.Buffer
			err := runDisk(context.Background(), args, &out)
			want := "{\"ok\":true}\n"
			if c.stage != "" {
				want = "{\"ok\":false,\"reason\":\"" + c.stage + "\"}\n"
			}
			if (err != nil) != (c.stage != "") || out.String() != want {
				t.Fatal("wrong or unsafe preflight output", out.String())
			}
		})
	}
	var out bytes.Buffer
	if reportDiskCheck(&out, errors.New("private")) == nil || out.String() != "{\"ok\":false,\"reason\":\"policy\"}\n" {
		t.Fatal("unsanitized error")
	}
}

// Exercise the real CLI entry without replacing the installed gateway.
func TestDiskCheckConfigCLI(t *testing.T) {
	if os.Getenv("WB_TEST_CHECK_CHILD") == "1" {
		os.Args = []string{os.Args[0], "--autonomous", "--check-config", "--accounts-dir", os.Args[len(os.Args)-2], "--usage-dir", os.Args[len(os.Args)-1]}
		main()
		os.Exit(0)
	}
	dir, usage := checkConfigFixture(t)
	t.Setenv("API_KEY", "synthetic-sensitive-key")
	for _, bad := range []bool{false, true} {
		cfg := map[string]any{}
		if bad {
			cfg["auth_disabled"] = true
		}
		saveAuthority(t, filepath.Join(dir, "settings.json"), cfg)
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		cmd := exec.CommandContext(ctx, os.Args[0], "-test.run=^TestDiskCheckConfigCLI$", "--", dir, usage)
		cmd.Env = append(os.Environ(), "WB_TEST_CHECK_CHILD=1")
		var stdout, stderr bytes.Buffer
		cmd.Stdout, cmd.Stderr = &stdout, &stderr
		err := cmd.Run()
		cancel()
		expected := "{\"ok\":true}\n"
		if bad {
			expected = "{\"ok\":false,\"reason\":\"auth\"}\n"
		}
		if (err != nil) != bad || stdout.String() != expected || strings.Contains(stderr.String(), "synthetic-sensitive-key") || strings.Contains(stderr.String(), dir) {
			t.Fatal("unexpected CLI status or unsafe output", err)
		}
	}
}
