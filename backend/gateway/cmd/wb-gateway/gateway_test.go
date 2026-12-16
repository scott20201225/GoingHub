package main

import (
	"bufio"
	"context"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func config(origin string) bootstrap {
	return bootstrap{Major: 1, Version: "2.7.7", Token: "fixture-secret", Epoch: "fixture-epoch", Listen: "127.0.0.1:0", Internal: origin, DrainMS: 2000}
}

func TestBootstrap(t *testing.T) {
	good := config("http://127.0.0.1:12345")
	good.NativeRoutes = []string{"chat"}
	if err := good.validate(); err != nil {
		t.Fatal(err)
	}
	for _, change := range []func(*bootstrap){
		func(b *bootstrap) { b.NativeRoutes = nil }, func(b *bootstrap) { b.NativeRoutes = []string{"bad"} },
		func(b *bootstrap) { b.Major++ }, func(b *bootstrap) { b.Token = "" }, func(b *bootstrap) { b.Epoch = "" },
		func(b *bootstrap) { b.Version = "old" }, func(b *bootstrap) { b.Internal = "http://localhost:1234" },
		func(b *bootstrap) { b.Internal += "@127.0.0.1:9000" }, func(b *bootstrap) { b.Internal += "/bad" },
		func(b *bootstrap) { b.Internal = "http://127.0.0.1:0" },
	} {
		b := good
		change(&b)
		if b.validate() == nil {
			t.Fatal("accepted invalid bootstrap")
		}
	}
	for _, input := range []string{"", "{}\n", strings.Repeat("x", maxFrame+5) + "\n"} {
		if run(context.Background(), strings.NewReader(input)) == nil {
			t.Fatal("bad stdin accepted")
		}
	}
}

func TestControlFailure(t *testing.T) {
	for _, mode := range []string{"redirect", "epoch", "major", "version", "ready"} {
		t.Run(mode, func(t *testing.T) {
			s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if mode == "redirect" {
					http.Redirect(w, r, "/unexpected", 307)
					return
				}
				reply := map[string]any{"ok": true, "epoch": "fixture-epoch", "protocol_major": 1, "version": "2.7.7"}
				switch mode {
				case "epoch":
					reply["epoch"] = "wrong"
				case "major":
					reply["protocol_major"] = 2
				case "version":
					reply["version"] = "old"
				case "ready":
					if r.Method == "POST" {
						reply["ok"] = false
					}
				}
				json.NewEncoder(w).Encode(reply)
			}))
			defer s.Close()
			ctx, cancel := context.WithTimeout(context.Background(), time.Second)
			defer cancel()
			if config(s.URL).handshake(ctx, "", "") == nil {
				t.Fatal("bad handshake succeeded")
			}
		})
	}
}

type fixture struct {
	public, admin string
	stdin         *io.PipeWriter
	done          chan struct{}
	client        *http.Client
	cancel        context.CancelFunc
}

func start(t *testing.T, handler http.HandlerFunc) *fixture {
	t.Helper()
	ready := make(chan map[string]any, 1)
	backend := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasPrefix(r.URL.Path, "/_internal/") {
			if !matches(r.Header, tokenHeader, "fixture-secret") || !matches(r.Header, ipHeader, "127.0.0.1") || r.Header.Get(epochHeader) != "" {
				t.Error("bad delegate identity")
			}
			handler(w, r)
			return
		}
		if !matches(r.Header, tokenHeader, "fixture-secret") || !matches(r.Header, epochHeader, "fixture-epoch") || r.Header.Get(ipHeader) != "" {
			t.Error("bad control identity")
		}
		switch r.Method + " " + r.URL.Path {
		case "GET /_internal/gateway/hello":
			json.NewEncoder(w).Encode(map[string]any{"ok": true, "protocol_major": 1, "protocol_minor": 0, "epoch": "fixture-epoch", "version": "2.7.7"})
		case "POST /_internal/gateway/ready":
			var msg map[string]any
			if json.NewDecoder(r.Body).Decode(&msg) != nil || msg["epoch"] != "fixture-epoch" || msg["version"] != "2.7.7" || msg["protocol_major"] != float64(1) {
				t.Error("bad ready body")
			}
			json.NewEncoder(w).Encode(map[string]any{"ok": true, "epoch": "fixture-epoch"})
			ready <- msg
		default:
			t.Error("unexpected control request")
			w.WriteHeader(404)
		}
	}))
	t.Cleanup(backend.Close)
	stdin, writer := io.Pipe()
	ctx, cancel := context.WithCancel(context.Background())
	f := &fixture{stdin: writer, done: make(chan struct{}), cancel: cancel, client: &http.Client{Transport: &http.Transport{}, Timeout: 4 * time.Second}}
	go func() {
		defer close(f.done)
		if err := run(ctx, stdin); err != nil {
			t.Error(err)
		}
	}()
	t.Cleanup(func() {
		writer.Close()
		cancel()
		f.client.CloseIdleConnections()
		f.wait(t)
	})
	cfg := config(backend.URL)
	cfg.NativeRoutes = []string{"messages"}
	if err := json.NewEncoder(writer).Encode(cfg); err != nil {
		t.Fatal(err)
	}
	select {
	case msg := <-ready:
		f.public = "http://" + msg["listen_addr"].(string)
		f.admin = msg["admin_url"].(string)
		if !strings.HasPrefix(f.admin, "http://127.0.0.1:") || f.admin == f.public {
			t.Fatal("bad admin URL")
		}
	case <-time.After(3 * time.Second):
		t.Fatal("ready timeout")
	}
	return f
}

func (f *fixture) wait(t *testing.T) {
	t.Helper()
	select {
	case <-f.done:
	case <-time.After(4 * time.Second):
		t.Fatal("shutdown timed out")
	}
}

func (f *fixture) request(t *testing.T, method, addr, data string, h http.Header, want int) string {
	t.Helper()
	req, err := http.NewRequest(method, addr, strings.NewReader(data))
	if err != nil {
		t.Fatal(err)
	}
	if h != nil {
		req.Header = h
	}
	res, err := f.client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	body, err := io.ReadAll(res.Body)
	if err != nil || res.StatusCode != want || strings.Contains(string(body), "fixture-secret") {
		t.Fatalf("unexpected response %d (%v)", res.StatusCode, err)
	}
	return string(body)
}

func auth() http.Header {
	h := make(http.Header)
	h.Set(tokenHeader, "fixture-secret")
	h.Set(epochHeader, "fixture-epoch")
	return h
}

func TestIngressAndStatus(t *testing.T) {
	f := start(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/chat/completions" {
			data, _ := io.ReadAll(r.Body)
			if string(data) != "payload" || r.URL.RawQuery != "a=%2f&a=2" || r.Host != "panel.test:8888" || r.Header.Get("Cookie") != "session=test" || r.Header.Get("Origin") != "http://panel.test:8888" || r.Header.Get("Authorization") != "Bearer test" {
				t.Error("lost public request fields")
			}
			for key := range r.Header {
				if r.Header.Get(key) == "spoof" {
					t.Errorf("forwarded spoofed %s", key)
				}
			}
			w.Header().Set(tokenHeader, "fixture-secret")
			w.Header().Add("Set-Cookie", "a=1")
			w.Header().Add("Set-Cookie", "b=2")
			w.WriteHeader(401)
			io.WriteString(w, "denied")
			return
		}
		w.WriteHeader(204)
	})
	req, _ := http.NewRequest("POST", f.public+"/chat/completions?a=%2f&a=2", strings.NewReader("payload"))
	req.Host = "panel.test:8888"
	req.Header.Set("Authorization", "Bearer test")
	req.Header.Set("Origin", "http://panel.test:8888")
	req.Header.Set("Cookie", "session=test")
	for _, key := range []string{tokenHeader, epochHeader, ipHeader, "X-WB-Internal-Test", "Forwarded", "X-Forwarded-For", "X-Forwarded-Port", "X-Real-IP", "CF-Connecting-IP", "X-Hop"} {
		req.Header.Add(key, "spoof")
	}
	req.Header.Set("Connection", "X-Hop, X-WB-Internal-Token")
	res, err := f.client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	body, err := io.ReadAll(res.Body)
	res.Body.Close()
	if err != nil || string(body) != "denied" || res.StatusCode != 401 || len(res.Cookies()) != 2 || res.Header.Get(tokenHeader) != "" {
		t.Fatal("proxy response mismatch")
	}
	for _, p := range []string{"/v1/responses", "/messages", "/v1/messages/count_tokens", "/v1/responses/compact", "/panel"} {
		f.request(t, "POST", f.public+p, "", nil, 204)
	}
	for _, p := range []string{"/_internal", "/_internal/gateway/status", "//_internal/gateway/hello", "/%5finternal%2fgateway/ready", "/x/../_internal/drain", "/_internal/../panel"} {
		f.request(t, "GET", f.public+p, "", auth(), 404)
	}
	for _, p := range []string{"/status", "/drain"} {
		method := "GET"
		if p == "/drain" {
			method = "POST"
		}
		f.request(t, method, f.admin+p, "", nil, 403)
		h := auth()
		h.Set(epochHeader, "old")
		f.request(t, method, f.admin+p, "", h, 409)
		h = auth()
		h.Set(ipHeader, "127.0.0.1")
		f.request(t, method, f.admin+p, "", h, 403)
		h = auth()
		h.Add(tokenHeader, "extra")
		f.request(t, method, f.admin+p, "", h, 403)
	}
	f.request(t, "POST", f.admin+"/drain", "{}", auth(), 409)
	f.request(t, "POST", f.admin+"/drain", "{\"epoch\":\"old\"}", auth(), 409)
	raw := f.request(t, "GET", f.admin+"/status", "", auth(), 200)
	var status struct {
		Hits     map[string]map[string]int
		Inflight int
	}
	if json.Unmarshal([]byte(raw), &status) != nil || status.Inflight != 0 {
		t.Fatal("bad status")
	}
	for route, want := range map[string]int{"chat": 1, "responses": 2, "messages": 2, "other": 1} {
		if status.Hits["delegate"][route] != want || status.Hits["native"][route] != 0 || len(status.Hits["native"]) != 4 || status.Hits["rejected"]["other"] != 6 {
			t.Fatal(raw)
		}
	}
	f.request(t, "POST", f.admin+"/drain", "{\"epoch\":\"fixture-epoch\",\"timeout_ms\":1000}", auth(), 200)
	f.wait(t)
	for _, addr := range []string{f.public, f.admin} {
		ln, err := net.Listen("tcp4", strings.TrimPrefix(addr, "http://"))
		if err != nil {
			t.Fatal(err)
		}
		ln.Close()
	}
}

func TestStream(t *testing.T) {
	for _, mode := range []string{"eof", "signal", "disconnect", "deadline"} {
		t.Run(mode, func(t *testing.T) {
			release := make(chan struct{})
			cancelled := make(chan struct{})
			f := start(t, func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				io.WriteString(w, "data: first\n\n")
				w.(http.Flusher).Flush()
				select {
				case <-release:
					io.WriteString(w, "data: [DONE]\n\n")
				case <-r.Context().Done():
					close(cancelled)
				}
			})
			res, err := f.client.Get(f.public + "/v1/chat/completions")
			if err != nil {
				t.Fatal(err)
			}
			defer res.Body.Close()
			reader := bufio.NewReader(res.Body)
			if line, err := reader.ReadString('\n'); err != nil || line != "data: first\n" {
				t.Fatal("first frame buffered")
			}
			switch mode {
			case "disconnect":
				res.Body.Close()
			case "deadline":
				f.request(t, "POST", f.admin+"/drain", "{\"epoch\":\"fixture-epoch\",\"timeout_ms\":80}", auth(), 200)
			default:
				if mode == "eof" {
					f.stdin.Close()
				} else {
					f.cancel()
				}
				until := time.Now().Add(time.Second)
				for {
					raw := f.request(t, "GET", f.admin+"/status", "", auth(), 200)
					var state struct {
						Draining bool
						Inflight int
					}
					if json.Unmarshal([]byte(raw), &state) == nil && state.Draining && state.Inflight == 1 {
						break
					}
					if time.Now().After(until) {
						t.Fatal("not draining")
					}
					time.Sleep(time.Millisecond)
				}
				close(release)
				data, err := io.ReadAll(reader)
				if err != nil || string(data) != "\ndata: [DONE]\n\n" {
					t.Fatal("lost final frame")
				}
				f.wait(t)
				return
			}
			select {
			case <-cancelled:
			case <-time.After(2 * time.Second):
				t.Fatal("backend not cancelled")
			}
		})
	}
}
