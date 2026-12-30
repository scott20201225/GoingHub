package main

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"
)

// No test here creates a connection. The only production entry point call
// uses an already cancelled context.
type refreshMock func(*http.Request) (*http.Response, error)

func (fn refreshMock) RoundTrip(r *http.Request) (*http.Response, error) { return fn(r) }

func refreshJWT(uid string, expiry int64) string {
	raw, _ := json.Marshal(map[string]any{"sub": uid, "exp": expiry, "enterprise_id": "unit"})
	return "e30." + base64.RawURLEncoding.EncodeToString(raw) + ".fake"
}

func refreshResponse(code int, data string) *http.Response {
	return &http.Response{StatusCode: code, Body: io.NopCloser(strings.NewReader(data)), Header: http.Header{"Location": []string{"https://other.invalid/"}}}
}

func refreshSave(t *testing.T, path string, v any) []byte {
	t.Helper()
	b, err := json.Marshal(v)
	if err != nil || os.WriteFile(path, b, 0600) != nil {
		t.Fatal("fixture write")
	}
	return b
}

func refreshFixture(t *testing.T) (string, string, map[string]any) {
	t.Helper()
	t.Setenv("WB_CN_CHAT_UPSTREAM", "")
	t.Setenv("WB_TLS_FINGERPRINT", "auto")
	t.Setenv("HTTPS_PROXY", "http://ignored.invalid:1234")
	dir := t.TempDir()
	path := filepath.Join(dir, "imported-account.json")
	doc := map[string]any{"uid": "acct", "realm": "cn", "enabled": true, "accessToken": refreshJWT("acct", time.Now().Unix()-5), "refreshToken": "mock-old", "expiresAt": time.Now().Unix() - 5, "tokenExpired": true, "lastAuthError": "old", "cooldownUntil": 123, "note": map[string]any{"number": json.Number("12345678901234567890")}}
	refreshSave(t, path, doc)
	return dir, path, doc
}

func TestDiskRefreshRotation(t *testing.T) {
	for _, realm := range []string{"cn", "intl"} {
		t.Run(realm, func(t *testing.T) {
			dir, path, doc := refreshFixture(t)
			doc["realm"] = realm
			doc["expiresAt"] = time.Now().Add(time.Hour).UnixMilli() // earlier JWT wins
			if realm == "intl" {
				doc["proxySlot"] = "s"
				doc["proxy"] = "http://wrong.invalid:1234"
				refreshSave(t, filepath.Join(dir, "settings.json"), map[string]any{"proxy_slots": []any{map[string]any{"id": "s", "url": "socks5h://proxy.invalid:1080", "enabled": true}}})
			}
			doc["deviceToken"] = "mock-dev-tok"
			refreshSave(t, path, doc)
			before, err := refreshIdentity(path)
			if err != nil {
				t.Fatal(err)
			}
			deadline := time.Now().Unix() + 3600
			token := refreshJWT("acct", deadline)
			calls := 0
			tr := refreshMock(func(r *http.Request) (*http.Response, error) {
				calls++
				raw, _ := io.ReadAll(r.Body)
				host, expectedDomain, source, lang, origin, clientVer, clientProduct := "copilot.tencent.com", "www.workbuddy.cn", "plugin", "zh-CN", "https://www.workbuddy.cn", "5.13.2", "WorkBuddy"
				if realm == "intl" {
					host, expectedDomain, source, lang, origin, clientVer, clientProduct = "www.workbuddy.ai", "www.workbuddy.ai", "plugin", "en-US", "https://www.workbuddy.ai", "5.13.4", "workbuddy-ai"
				}
				if r.Method != "POST" || r.URL.String() != "https://"+host+"/v2/plugin/auth/token/refresh" || string(raw) != "{}" || r.GetBody != nil {
					t.Fatal("wrong request")
				}
				expected := map[string]string{"X-User-Id": "acct", "X-Refresh-Token": "mock-old", "X-Domain": expectedDomain, "X-Enterprise-Id": "unit", "Origin": origin, "Referer": origin + "/", "X-Auth-Refresh-Source": source, "Accept-Language": lang, "Authorization": "", "X-CodeBuddy-Request": "1", "User-Agent": "WorkBuddy/" + clientVer, "X-Client-Version": clientVer, "X-Client-Product": clientProduct}
				if realm == "cn" {
					expected["X-Device-Token"] = "mock-dev-tok"
				} else {
					expected["X-Device-Token"] = ""
				}
				for k, v := range expected {
					if r.Header.Get(k) != v {
						t.Fatal("wrong header", k)
					}
				}
				if r.Header.Get("X-Client-Platform") == "" || r.Header.Get("X-Trace-ID") == "" || r.Header.Get("X-B3-TraceId") != r.Header.Get("X-Trace-ID") || r.Header.Get("b3") == "" {
					t.Fatal("missing client platform or trace headers")
				}
				proxy, err := newUpstreamTransport().Proxy(r)
				if err != nil || realm == "cn" && proxy != nil || realm == "intl" && (proxy == nil || proxy.String() != "socks5h://proxy.invalid:1080") {
					t.Fatal("proxy routing")
				}
				if realm == "intl" {
					return refreshResponse(200, `{"data":{"accessToken":"`+token+`"}}`), nil
				}
				return refreshResponse(200, `{"data":{"data":{"accessToken":"`+token+`","refreshToken":"mock-new"}}}`), nil
			})
			for i := 0; i < 2; i++ {
				if err := diskRefreshWith(context.Background(), dir, "acct", tr); err != nil {
					t.Fatal(err)
				}
			}
			raw, ok := localRead(path)
			var got refreshAccount
			want := "mock-new"
			if realm == "intl" {
				want = "mock-old"
			}
			if !ok || calls != 1 || json.Unmarshal(raw, &got) != nil || got.RefreshToken != want || got.AccessToken != token || localEpoch(got.ExpiresAt) != deadline || !bytes.Contains(raw, []byte("12345678901234567890")) || bytes.Contains(raw, []byte("cooldownUntil")) || !bytes.Contains(raw, []byte(`"tokenExpired": false`)) {
				t.Fatal("rotation or metadata preservation")
			}
			after, _ := os.Stat(path)
			if os.SameFile(before, after) || runtime.GOOS != "windows" && after.Mode().Perm()&0077 != 0 {
				t.Fatal("not a private atomic replacement")
			}
		})
	}
}

func TestDiskRefreshLockAndConflict(t *testing.T) {
	for _, kind := range []string{"account", "identity", "slot", "restore", "cancel", "revoked"} {
		t.Run(kind, func(t *testing.T) {
			dir, path, doc := refreshFixture(t)
			settings := filepath.Join(dir, "settings.json")
			if kind == "slot" {
				doc["proxySlot"] = "p"
				refreshSave(t, settings, map[string]any{"proxy_slots": []any{map[string]any{"id": "p", "url": "proxy.invalid:8080"}}})
			}
			want := refreshSave(t, path, doc)
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			tr := refreshMock(func(r *http.Request) (*http.Response, error) {
				if err := diskRefreshWith(ctx, dir, "acct", nil); err != errRefreshBusy {
					t.Fatal("parallel renewal was not excluded", err)
				}
				switch kind {
				case "identity":
					if err := os.WriteFile(path+".new", want, 0600); err != nil {
						t.Fatal(err)
					}
					if err := os.Rename(path+".new", path); err != nil {
						t.Fatal(err)
					}
				case "account":
					doc["note"] = "updated"
					want = refreshSave(t, path, doc)
				case "revoked":
					doc["refreshToken"] = "new-login"
					want = refreshSave(t, path, doc)
					return refreshResponse(401, `{"msg":"refresh token revoked"}`), nil
				case "slot":
					refreshSave(t, settings, map[string]any{})
				case "restore":
					d := filepath.Join(dir, ".wb-data-backup")
					if err := os.Mkdir(d, 0700); err != nil {
						t.Fatal(err)
					}
					refreshSave(t, filepath.Join(d, "state.json"), map[string]string{"phase": "restoring"})
				case "cancel":
					cancel()
				}
				return refreshResponse(200, `{"data":{"accessToken":"`+refreshJWT("acct", time.Now().Unix()+3600)+`"}}`), nil
			})
			err := diskRefreshWith(ctx, dir, "acct", tr)
			if kind == "cancel" && err != context.Canceled || kind != "cancel" && err != errRefreshChanged {
				t.Fatal(err)
			}
			raw, _ := localRead(path)
			if !bytes.Equal(raw, want) {
				t.Fatal("overwrote concurrent state")
			}
			if files, _ := filepath.Glob(filepath.Join(dir, "*.tmp")); len(files) != 0 {
				t.Fatal("temporary file left")
			}
		})
	}
}

func TestDiskRefreshNoSend(t *testing.T) {
	dir, path, doc := refreshFixture(t)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if diskRefresh(ctx, dir, "acct") != context.Canceled {
		t.Fatal("cancelled")
	}
	reject := refreshMock(func(*http.Request) (*http.Response, error) { t.Fatal("unexpected exchange"); return nil, nil })
	check := func(uid string) {
		t.Helper()
		if err := diskRefreshWith(context.Background(), dir, uid, reject); err == nil || strings.Contains(err.Error(), "mock-old") {
			t.Fatal("did not reject safely")
		}
	}
	for _, uid := range []string{"", "../acct", "other"} {
		check(uid)
	}
	for field, value := range map[string]any{"enabled": false, "apiKey": true, "accountBanned": true, "refreshRevoked": true, "accessToken": "ck_static", "realm": "unknown", "proxySlot": "absent", "proxy": "ftp://bad.invalid:90", "domain": "bad\nheader", "refreshToken": ""} {
		old, exists := doc[field]
		doc[field] = value
		refreshSave(t, path, doc)
		check("acct")
		if exists {
			doc[field] = old
		} else {
			delete(doc, field)
		}
	}
	refreshSave(t, path, doc)
	t.Setenv("WB_CN_CHAT_UPSTREAM", "https://copilot.tencent.com.other.invalid")
	check("acct")
	t.Setenv("WB_CN_CHAT_UPSTREAM", "")
	refreshSave(t, filepath.Join(dir, "another.json"), doc)
	check("acct")
}

func TestDiskRefreshFailure(t *testing.T) {
	dir, path, _ := refreshFixture(t)
	original, _ := localRead(path)
	for _, v := range []struct {
		status int
		raw    string
	}{
		{0, "mock-old"}, {307, "redirect"}, {401, "mock-old"}, {200, `{"data":{}}`}, {200, `{"data":{"accessToken":"invalid"}}`},
		{401, `{"code":12153,"msg":"refresh token failed"}`},
		{400, `{"error":"invalid_grant","error_description":"token expired"}`},
		{401, `{"code":12153,"msg":"invalid_grant","externalRevocation":false}`},
		{401, `{"msg":"invalid_grant (externalRevocation=false)"}`},
		{401, `<html>refresh token revoked</html>`},
		{401, `{"msg":"unauthorized","debug":"refresh token revoked"}`},
		{401, `{"msg":"refresh token revoked","msg":"other"}`},
		{503, `{"msg":"refresh token revoked"}`},
		{200, `{"data":{"accessToken":"` + refreshJWT("wrong", time.Now().Unix()+600) + `"}}`},
		{200, `{"data":{"accessToken":"` + refreshJWT("acct", 1) + `"}}`},
		{200, `{"data":{"accessToken":"duplicate","accessToken":"` + refreshJWT("acct", time.Now().Unix()+600) + `"}}`},
	} {
		calls := 0
		err := diskRefreshWith(context.Background(), dir, "acct", refreshMock(func(*http.Request) (*http.Response, error) {
			calls++
			if v.status == 0 {
				return nil, errors.New(v.raw)
			}
			return refreshResponse(v.status, v.raw), nil
		}))
		raw, _ := localRead(path)
		if calls != 1 || err != errRefreshRemote || !bytes.Equal(original, raw) {
			t.Fatal("unsafe failure handling", v.status)
		}
	}
}

func TestDiskRefreshRevoked(t *testing.T) {
	for _, tc := range []struct {
		status     int
		body, want string
	}{
		{401, `{"code":12153,"msg":"12153:refresh token failed:idsvc token: invalid_grant: refresh token revoked (http 401) private-detail"}`, "HTTP 401: 12153 invalid_grant refresh token revoked"},
		{401, `{"code":"12153","msg":"refresh token revoked","reason":"externalRevocation"}`, "HTTP 401: 12153 refresh token revoked externalRevocation"},
		{401, `{"msg":"externalRevocation"}`, "HTTP 401: externalRevocation"},
		{401, `{"data":{"externalRevocation":true,"code":12153}}`, "HTTP 401: 12153 externalRevocation"},
		{400, `{"error":"invalid_grant","error_description":"refresh token revoked"}`, "HTTP 400: invalid_grant refresh token revoked"},
	} {
		t.Run(tc.want, func(t *testing.T) {
			dir, path, doc := refreshFixture(t)
			now := time.Now().Unix()
			// The old access token would still be usable without the durable marker.
			doc["accessToken"], doc["expiresAt"] = refreshJWT("acct", now+120), now+120
			doc["tokenExpired"], doc["credits"] = false, 500
			refreshSave(t, path, doc)
			calls := 0
			tr := refreshMock(func(*http.Request) (*http.Response, error) {
				calls++
				return refreshResponse(tc.status, tc.body), nil
			})
			err := diskRefreshWith(context.Background(), dir, "acct", tr)
			if err != refreshRevocation(tc.want) {
				t.Fatal("unexpected error", err)
			}
			raw, _ := localRead(path)
			var saved map[string]any
			if err := json.Unmarshal(raw, &saved); err != nil {
				t.Fatal(err)
			}
			when, _ := saved["lastAuthErrorAt"].(float64)
			if saved["refreshRevoked"] != true || saved["tokenExpired"] != true ||
				saved["authFailed401"] != true || saved["enabled"] != false || saved["lastAuthError"] != tc.want || when < float64(now) ||
				saved["accessToken"] != doc["accessToken"] || saved["refreshToken"] != doc["refreshToken"] || bytes.Contains(raw, []byte("private-detail")) {
				t.Fatal("missing revocation, changed credentials or unredacted error")
			}
			// A panel save may drop runtime flags before the next Go startup.
			delete(saved, "tokenExpired")
			delete(saved, "authFailed401")
			refreshSave(t, path, saved)
			p := &deepPolicy{}
			if err := diskAccounts(dir, []byte("{}"), p); err != nil || len(p.Accounts) != 0 || len(p.Renew) != 0 {
				t.Fatal("revoked account was admitted or scheduled", err)
			}
			for _, force := range []bool{false, true} {
				if err := diskRefreshForceWith(context.Background(), dir, "acct", tr, force); err != errRefreshAccount || calls != 1 {
					t.Fatal("revoked account retried", err)
				}
			}
			saved["refreshRevoked"], saved["lastAuthError"] = false, ""
			saved["enabled"] = true
			saved["refreshToken"], saved["accessToken"] = "new-login", refreshJWT("acct", now+600)
			refreshSave(t, path, saved)
			if err := diskAccounts(dir, []byte("{}"), p); err != nil || len(p.Accounts) != 1 || len(p.Renew) != 1 {
				t.Fatal("new login not usable", err)
			}
		})
	}
}

func TestDiskRefreshLegacyRevocation(t *testing.T) {
	for message, want := range map[string]bool{
		`HTTP 401: {"code":12153,"msg":"invalid_grant: refresh token revoked"}`:     true,
		`HTTP 401: {"code":12153,"msg":"invalid_grant","externalRevocation":false}`: false,
		`HTTP 503: refresh token revoked`:                                           false,
		`HTTP 401: invalid_grant`:                                                   false,
	} {
		doc := diskCredential{RefreshRevoked: true, LastAuthError: message}
		if doc.explicitlyRevoked() != want {
			t.Errorf("unexpected diagnosis for %s", message)
		}
	}
}

func TestDiskRefreshForceNonExpiring(t *testing.T) {
	dir, path, doc := refreshFixture(t)
	doc["expiresAt"] = time.Now().Unix() + 7200
	doc["accessToken"] = refreshJWT("acct", time.Now().Unix()+7200)
	refreshSave(t, path, doc)

	reject := refreshMock(func(*http.Request) (*http.Response, error) {
		t.Fatal("force=false must skip healthy token")
		return nil, nil
	})
	if err := diskRefreshForceWith(context.Background(), dir, "acct", reject, false); err != nil {
		t.Fatal("non-forced healthy skip:", err)
	}

	// Legacy invalid_grant records should retain the existing manual action.
	doc["refreshRevoked"], doc["lastAuthError"] = true, "HTTP 401: invalid_grant"
	refreshSave(t, path, doc)
	nextDeadline := time.Now().Unix() + 10800
	nextToken := refreshJWT("acct", nextDeadline)
	calls := 0
	tr := refreshMock(func(*http.Request) (*http.Response, error) {
		calls++
		return refreshResponse(200, `{"data":{"data":{"accessToken":"`+nextToken+`","refreshToken":"mock-forced"}}}`), nil
	})
	if err := diskRefreshForceWith(context.Background(), dir, "acct", tr, true); err != nil {
		t.Fatal("forced refresh:", err)
	}
	raw, ok := localRead(path)
	var got refreshAccount
	if !ok || calls != 1 || json.Unmarshal(raw, &got) != nil || got.RefreshToken != "mock-forced" || got.AccessToken != nextToken {
		t.Fatal("forced rotation failed")
	}
}
