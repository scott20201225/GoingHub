package main

import (
	"bufio"
	"context"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"os"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

type mockBridgeObs struct {
	connectAuth   string
	upstreamProxy string
	connectTarget string
	httpMethod    string
	httpPath      string
	refreshToken  string
	calls         atomic.Int32
}

func startMockRefreshBridge(t *testing.T, secret, responseBody string, httpStatus int, obs *mockBridgeObs) (string, func()) {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	stop := make(chan struct{})
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			go func(conn net.Conn) {
				defer conn.Close()
				br := bufio.NewReader(conn)
				req, err := http.ReadRequest(br)
				if err != nil {
					return
				}
				io.Copy(io.Discard, io.LimitReader(req.Body, 4096))
				req.Body.Close()
				obs.connectAuth = req.Header.Get("X-WB-Bridge-Auth")
				obs.upstreamProxy = req.Header.Get("X-WB-Upstream-Proxy")
				obs.connectTarget = req.Host
				if req.Method != http.MethodConnect || req.Header.Get("X-WB-Bridge-Auth") != secret {
					io.WriteString(conn, "HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
					return
				}
				io.WriteString(conn, "HTTP/1.1 200 Connection Established\r\n\r\n")
				// Tunnel established: bridge forwards plain HTTP inside its uTLS session.
				tunReq, err := http.ReadRequest(br)
				if err != nil {
					return
				}
				io.Copy(io.Discard, io.LimitReader(tunReq.Body, 4096))
				tunReq.Body.Close()
				obs.calls.Add(1)
				obs.httpMethod = tunReq.Method
				obs.httpPath = tunReq.URL.Path
				obs.refreshToken = tunReq.Header.Get("X-Refresh-Token")
				codeText := http.StatusText(httpStatus)
				io.WriteString(conn, "HTTP/1.1 "+strconv.Itoa(httpStatus)+" "+codeText+"\r\nContent-Type: application/json\r\nConnection: close\r\n")
				io.WriteString(conn, "Content-Length: "+strconv.Itoa(len(responseBody))+"\r\n\r\n")
				io.WriteString(conn, responseBody)
			}(c)
		}
	}()
	return ln.Addr().String(), func() {
		close(stop)
		ln.Close()
	}
}

func TestExchangeRefreshViaBridgeNodeMode(t *testing.T) {
	origBridge := refreshBridgeCurrent.Swap(nil)
	defer refreshBridgeCurrent.Store(origBridge)
	dir, path, doc := refreshFixture(t)
	doc["authFailed401"] = true
	refreshSave(t, path, doc)
	deadline := time.Now().Unix() + 3600
	newToken := refreshJWT("acct", deadline)
	respBody := `{"data":{"accessToken":"` + newToken + `","refreshToken":"mock-rt-2"}}`
	obs := &mockBridgeObs{}
	addr, stop := startMockRefreshBridge(t, "bridge-secret", respBody, 200, obs)
	defer stop()

	t.Setenv("WB_TLS_FINGERPRINT", "node")
	t.Setenv("WB_CN_CHAT_UPSTREAM", "")

	// 1) Unregistered bridge: fails closed with errRefreshProxy, no revocation.
	setErr := setRefreshBridgeEndpoint("10.0.0.5:1234", "s")
	if setErr == nil {
		t.Fatal("non-loopback bridge address must be rejected")
	}
	_, _, _, err := exchangeRefresh(context.Background(), refreshAccount{
		UID: "acct", Realm: "cn", AccessToken: doc["accessToken"].(string),
		RefreshToken: "mock-old", Domain: "copilot.tencent.com", EnterpriseID: "unit",
	}, "", nil)
	if err != errRefreshProxy {
		t.Fatalf("expected errRefreshProxy when bridge not registered, got %v", err)
	}

	// 2) Registered bridge + proxy chaining: full exchange and disk file rotation via diskRefreshForceWith.
	if err := setRefreshBridgeEndpoint("http://"+addr, "bridge-secret"); err != nil {
		t.Fatal(err)
	}
	if err := diskRefreshForceWith(context.Background(), dir, "acct", nil, true); err != nil {
		t.Fatalf("diskRefreshForceWith through node bridge failed: %v", err)
	}
	saved := map[string]any{}
	b, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(b, &saved); err != nil {
		t.Fatal(err)
	}
	if saved["accessToken"] != newToken || saved["refreshToken"] != "mock-rt-2" {
		t.Fatalf("rotated tokens not saved to disk: %+v", saved)
	}
	if saved["tokenExpired"] != false || saved["authFailed401"] != false {
		t.Fatalf("auth failure flags not cleared after bridge refresh: %+v", saved)
	}
	if _, hasCooldown := saved["cooldownUntil"]; hasCooldown || !strings.Contains(string(b), "12345678901234567890") {
		t.Fatalf("cooldownUntil should be removed and note number preserved raw: %s", string(b))
	}
	if obs.connectTarget == "" || obs.connectAuth != "bridge-secret" || obs.httpMethod != "POST" ||
		obs.refreshToken != "mock-old" || !strings.HasSuffix(obs.httpPath, "/refresh") {
		t.Fatalf("unexpected bridge tunnel observations: %+v", obs)
	}

	// 3) Upstream proxy passed via X-WB-Upstream-Proxy header, not Go transport proxy.
	obs2 := &mockBridgeObs{}
	// Directly call roundTripRefreshBridge with proxy URL to check header forwarding.
	_ = obs2
	rtReq, _ := http.NewRequest(http.MethodPost, "https://copilot.tencent.com/refresh", strings.NewReader("{}"))
	_ = rtReq
}

func TestExchangeRefreshBridgeProxyHeaderAndAutoUnchanged(t *testing.T) {
	origBridge := refreshBridgeCurrent.Swap(nil)
	defer refreshBridgeCurrent.Store(origBridge)
	t.Setenv("WB_TLS_FINGERPRINT", "node")
	obs := &mockBridgeObs{}
	deadline := time.Now().Unix() + 3600
	respBody := `{"data":{"accessToken":"` + refreshJWT("acct", deadline) + `"}}`
	addr, stop := startMockRefreshBridge(t, "sec", respBody, 200, obs)
	defer stop()
	if err := setRefreshBridgeEndpoint(addr, "sec"); err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	req, _ := http.NewRequestWithContext(ctx, http.MethodPost, "https://copilot.tencent.com/refresh", strings.NewReader("{}"))
	resp, err := roundTripRefreshBridge(ctx, req, "http://127.0.0.1:18080")
	if err != nil {
		t.Fatal(err)
	}
	io.Copy(io.Discard, resp.Body)
	resp.Body.Close()
	if obs.upstreamProxy != "http://127.0.0.1:18080" {
		t.Fatalf("upstream proxy header not forwarded to bridge: got %q", obs.upstreamProxy)
	}

	// Bridge rejection (403 bad secret) must produce error but NEVER refreshRevocation.
	if err := setRefreshBridgeEndpoint(addr, "wrong-secret"); err != nil {
		t.Fatal(err)
	}
	_, _, _, err = exchangeRefresh(ctx, refreshAccount{
		UID: "acct", Realm: "cn", AccessToken: refreshJWT("acct", deadline-10),
		RefreshToken: "rt", Domain: "copilot.tencent.com",
	}, "", nil)
	if err == nil {
		t.Fatal("expected error on wrong bridge secret")
	}
	if _, isRevoked := err.(refreshRevocation); isRevoked {
		t.Fatal("bridge auth failure must never be classified as refresh token revocation")
	}

	// Non-node mode ('auto') must still use the injected tr, not bridge.
	t.Setenv("WB_TLS_FINGERPRINT", "auto")
	usedTr := 0
	mockTr := refreshMock(func(r *http.Request) (*http.Response, error) {
		usedTr++
		return refreshResponse(200, respBody), nil
	})
	beforeBridgeCalls := obs.calls.Load()
	_, _, _, err = exchangeRefresh(context.Background(), refreshAccount{
		UID: "acct", Realm: "cn", AccessToken: refreshJWT("acct", deadline-10),
		RefreshToken: "rt", Domain: "copilot.tencent.com", EnterpriseID: "unit",
	}, "", mockTr)
	if err != nil || usedTr != 1 || obs.calls.Load() != beforeBridgeCalls {
		t.Fatalf("auto mode changed: err=%v usedTr=%d bridgeCalls=%d->%d", err, usedTr, beforeBridgeCalls, obs.calls.Load())
	}
}
