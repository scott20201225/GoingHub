package main

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func outboundHeaders(p outboundPlan) http.Header {
	h := auth()
	raw, _ := json.Marshal(p)
	h.Set(planHeader, base64.StdEncoding.EncodeToString(raw))
	return h
}

func callOutbound(t *testing.T, c *http.Client, admin string, p outboundPlan, body []byte) *http.Response {
	t.Helper()
	req, err := http.NewRequest("POST", admin+"/outbound", bytes.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	req.Header = outboundHeaders(p)
	req.Header.Set("Cookie", "admin-only")
	req.Close = true // Python's admin client closes after each response.
	res, err := c.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	return res
}

func TestOutboundCapability(t *testing.T) {
	backend := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == "POST" {
			var ready struct{ Capabilities []string }
			if json.NewDecoder(r.Body).Decode(&ready) != nil || !slices.Contains(ready.Capabilities, "outbound_v1") || !slices.Contains(ready.Capabilities, "delegate") {
				t.Error("missing capability")
			}
		}
		json.NewEncoder(w).Encode(map[string]any{"ok": true, "epoch": config("").Epoch, "version": version, "protocol_major": major})
	}))
	defer backend.Close()
	if err := config(backend.URL).handshake(context.Background(), "", ""); err != nil {
		t.Fatal(err)
	}
}

func TestOutboundPrivate(t *testing.T) {
	f := start(t, func(http.ResponseWriter, *http.Request) { t.Error("admin request delegated") })
	for _, path := range []string{"/outbound", "/%6futbound", "/x/../outbound", "//outbound/"} {
		f.request(t, "POST", f.public+path, "", auth(), 404)
	}
	addr := f.admin + "/outbound"
	f.request(t, "POST", addr, "", nil, 403)
	h := auth()
	h.Set(epochHeader, "old")
	f.request(t, "POST", addr, "", h, 409)
	h = auth()
	h.Add(tokenHeader, "duplicate")
	f.request(t, "POST", addr, "", h, 403)
	f.request(t, "GET", addr, "", auth(), 404)
	h = auth()
	h.Set(planHeader, "bad base64")
	f.request(t, "POST", addr, "", h, 400)
	for _, p := range []outboundPlan{
		{Method: "CONNECT", URL: addr}, {Method: "POST", URL: "file:///invalid"},
		{Method: "POST", URL: addr, Proxy: "unsupported://invalid"},
		{Method: "POST", URL: addr, Headers: map[string]string{"Authorization": config("").Token}},
	} {
		f.request(t, "POST", addr, "", outboundHeaders(p), 400)
	}
}

func TestOutboundRawPool(t *testing.T) {
	body := []byte{0, 0xff, 0, 1, 2, 3}
	var calls atomic.Int32
	var peer atomic.Value
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if calls.Add(1) == 1 {
			peer.Store(r.RemoteAddr)
		} else if peer.Load() != r.RemoteAddr {
			t.Error("upstream socket was not reused")
		}
		data, _ := io.ReadAll(r.Body)
		if !bytes.Equal(body, data) || r.Method != "PUT" || r.URL.RawQuery != "signature=a%2Bb" || r.Header.Get("Authorization") != "Bearer vendor" {
			t.Error("lost signed request")
		}
		for _, k := range []string{planHeader, tokenHeader, epochHeader, transportErrorHeader, "Cookie", "X-Private", "Proxy-Authorization"} {
			if r.Header.Get(k) != "" {
				t.Errorf("leaked %s", k)
			}
		}
		w.Header().Add("X-Multi", "one")
		w.Header().Add("X-Multi", "two")
		w.Header().Set("Content-Encoding", "gzip")
		w.Header().Set(transportErrorHeader, "1")
		w.Header().Set(tokenHeader, "spoof")
		w.Header().Set("Location", "/must-not-follow")
		w.WriteHeader(307)
		w.Write(body)
	}))
	defer up.Close()
	f := start(t, nil)
	f.client.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	p := outboundPlan{URL: up.URL + "/media?signature=a%2Bb", Method: "PUT", Kind: "供应商", TimeoutMS: 2000, Headers: map[string]string{
		"Authorization": "Bearer vendor", tokenHeader: config("").Token, epochHeader: "forged", planHeader: "private", transportErrorHeader: "1",
		"Connection": "X-Private", "X-Private": "private", "Proxy-Authorization": "private", "Content-Length": "500",
	}}
	f.client.Transport.(*http.Transport).DisableCompression = true
	for i := 0; i < 2; i++ {
		res := callOutbound(t, f.client, f.admin, p, body)
		data, err := io.ReadAll(res.Body)
		res.Body.Close()
		if err != nil || res.StatusCode != 307 || res.Header.Get("Location") != "/must-not-follow" || res.Header.Get(transportErrorHeader) != "" || res.Header.Get(tokenHeader) != "" ||
			len(res.Header.Values("X-Multi")) != 2 || res.Header.Get("Content-Encoding") != "gzip" || !bytes.Equal(data, body) {
			t.Fatal("altered upstream response")
		}
	}
	if calls.Load() != 2 {
		t.Fatal("redirect or duplicate send")
	}
}

func TestOutboundProxyChoice(t *testing.T) {
	var proxied atomic.Int32
	proxy := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !r.URL.IsAbs() || r.Header.Get(tokenHeader) != "" {
			t.Error("bad proxy request")
		}
		proxied.Add(1)
		w.WriteHeader(204)
	}))
	defer proxy.Close()
	for _, key := range []string{"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"} {
		t.Setenv(key, proxy.URL)
	}
	t.Setenv("NO_PROXY", "")
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(201) }))
	defer up.Close()
	g := newGateway(config(up.URL))
	defer g.upstream.CloseIdleConnections()
	// Use a non-loopback host label (net/http normally skips env proxies
	// for localhost). The dialer only opens the two local mock addresses.
	dial := g.upstream.DialContext
	g.upstream.DialContext = func(ctx context.Context, network, addr string) (net.Conn, error) {
		if addr == "provider.invalid:80" {
			addr = up.Listener.Addr().String()
		}
		if addr != up.Listener.Addr().String() && addr != proxy.Listener.Addr().String() {
			t.Error("unexpected dial")
			return nil, net.ErrClosed
		}
		return dial(ctx, network, addr)
	}
	for _, via := range []string{"", proxy.URL} {
		p := outboundPlan{URL: "http://provider.invalid/test", Method: "GET", Proxy: via}
		req := httptest.NewRequest("POST", "/outbound", nil)
		req.Header = outboundHeaders(p)
		w := httptest.NewRecorder()
		g.admin(w, req)
		if via == "" && w.Code != 201 || via != "" && w.Code != 204 {
			t.Fatal("wrong proxy selection")
		}
	}
	if proxied.Load() != 1 {
		t.Fatal("ambient proxy used")
	}
}

func TestOutboundStreamAndCancel(t *testing.T) {
	cancelled := make(chan struct{})
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		for i := 0; i < 5; i++ {
			io.WriteString(w, "data: x\n\n")
			w.(http.Flusher).Flush()
			time.Sleep(70 * time.Millisecond)
		}
		select {
		case <-r.Context().Done():
			close(cancelled)
		case <-time.After(3 * time.Second):
			t.Error("upstream still active")
		}
	}))
	defer up.Close()
	g := newGateway(config(up.URL))
	defer g.upstream.CloseIdleConnections()
	server := httptest.NewUnstartedServer(http.HandlerFunc(g.admin))
	server.Config.ReadTimeout = 100 * time.Millisecond
	server.Config.WriteTimeout = 100 * time.Millisecond
	server.Start()
	defer server.Close()
	p := outboundPlan{Method: "GET", URL: up.URL, TimeoutMS: 250}
	res := callOutbound(t, server.Client(), server.URL, p, nil)
	defer res.Body.Close()
	if res.StatusCode != 200 {
		t.Fatal(res.StatusCode)
	}
	if admissionStatus(t, g)["outbound_active"] != float64(1) {
		t.Fatal("missing active stream")
	}
	buf := make([]byte, 5*len("data: x\n\n"))
	if _, err := io.ReadFull(res.Body, buf); err != nil || string(buf) != strings.Repeat("data: x\n\n", 5) {
		t.Fatal("stream truncated", err)
	}
	start := time.Now()
	res.Body.Close()
	select {
	case <-cancelled:
	case <-time.After(2 * time.Second):
		t.Fatal("cancel timeout")
	}
	t.Logf("cancel propagation %v", time.Since(start))
	server.Close()
	s := admissionStatus(t, g)
	if s["outbound_calls"] != float64(1) || s["outbound_errors"] != float64(1) || s["outbound_active"] != float64(0) {
		t.Fatal("incorrect counters")
	}
}

func TestOutboundFailure(t *testing.T) {
	var calls atomic.Int32
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		io.Copy(io.Discard, r.Body)
		switch r.URL.Path {
		case "/warm":
			w.Header().Set(transportErrorHeader, "1")
			w.WriteHeader(502)
		case "/wait":
			select {
			case <-r.Context().Done():
			case <-time.After(2 * time.Second):
				t.Error("timeout not enforced")
			}
		case "/lost":
			panic(http.ErrAbortHandler)
		case "/short":
			w.Header().Set("Content-Length", "100")
			io.WriteString(w, "cut")
		}
	}))
	defer up.Close()
	f := start(t, nil)
	for _, path := range []string{"/warm", "/lost", "/wait", "/short"} {
		p := outboundPlan{Method: "GET", URL: up.URL + path, TimeoutMS: 2000}
		if path == "/wait" {
			p.TimeoutMS = 80
		}
		res := callOutbound(t, f.client, f.admin, p, nil)
		raw, err := io.ReadAll(res.Body)
		res.Body.Close()
		if path == "/short" {
			if err == nil || string(raw) != "cut" {
				t.Fatal("truncation masked")
			}
			continue
		}
		if res.StatusCode != 502 || (res.Header.Get(transportErrorHeader) == "1") != (path != "/warm") {
			t.Fatalf("wrong error marker %s", path)
		}
	}
	if calls.Load() != 4 {
		t.Fatalf("duplicate send: %d", calls.Load())
	}
}
