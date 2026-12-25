package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
	"workbuddy2api-hub/wb-gateway/internal/ledger"
)

func TestUpstreamCapResetAndPersistence(t *testing.T) {
	reset, ok := upstreamCapReset([]byte("Your usage will reset at 2026-12-19 04:00:00 UTC+8"))
	if !ok || reset.Format(time.RFC3339) != "2026-12-18T20:00:00Z" {
		t.Fatalf("unexpected reset %v, %v", reset, ok)
	}
	if _, ok := upstreamCapReset([]byte("temporary rate limit")); ok {
		t.Fatal("temporary 429 was classified as a model cap")
	}
	db, err := ledger.Open(mediaDB(t), "cap-event-test")
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	at := time.Date(2026, 12, 18, 12, 0, 0, 0, time.UTC)
	if err := persistUpstreamModelCap(db, "account-1", "intl", "deepseek-v4.1-flash", "deepseek-v4.1-flash-sg", at, reset, true); err != nil {
		t.Fatal(err)
	}
	raw, err := db.ReadAuxiliary("limit-events.jsonl")
	if err != nil {
		t.Fatal(err)
	}
	var event struct {
		Account       string  `json:"account"`
		Realm         string  `json:"realm"`
		Model         string  `json:"model"`
		UpstreamModel string  `json:"upstream_model"`
		Reset         float64 `json:"reset"`
	}
	if err := json.Unmarshal(raw, &event); err != nil {
		t.Fatal(err)
	}
	if event.Account != "account-1" || event.Realm != "intl" || event.Model != "deepseek-v4.1-flash" || event.UpstreamModel != "deepseek-v4.1-flash-sg" || event.Reset != float64(reset.Unix()) {
		t.Fatalf("unexpected persisted cap event: %+v", event)
	}
}

func TestLegacyModelCapMigrationIsIdempotentAndRestoresCooldown(t *testing.T) {
	file := mediaDB(t)
	path := filepath.Join(filepath.Dir(file), "limit-events.jsonl")
	reset := time.Now().UTC().Add(3 * time.Hour).Truncate(time.Second)
	at := time.Now().UTC()
	line, err := json.Marshal(map[string]any{"at": float64(at.Unix()), "account": "synthetic-account", "realm": "intl", "model": "deepseek-v4.1-flash", "reset": float64(reset.Unix()), "sample": 0})
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, line, 0600); err != nil {
		t.Fatal(err)
	}
	wantLine := append(append([]byte(nil), line...), '\n')
	d, err := openDeep(file, "cap-migration-one")
	if err != nil {
		t.Fatal(err)
	}
	if got, err := d.store.ReadAuxiliary("limit-events.jsonl"); err != nil || !bytes.Equal(got, wantLine) {
		t.Fatalf("legacy sidecar not imported with trailing newline: %q, %v", got, err)
	}
	if _, err := os.Stat(path + ".bak"); err != nil {
		t.Fatalf("legacy sidecar not archived: %v", err)
	}
	if !bytes.Contains(d.pool.SnapshotCooldown(), []byte(`"model":"deepseek-v4.1-flash"`)) {
		t.Fatal("cap event did not restore a model-specific cooldown")
	}
	if err := d.store.Close(); err != nil {
		t.Fatal(err)
	}
	d2, err := openDeep(file, "cap-migration-two")
	if err != nil {
		t.Fatal(err)
	}
	defer d2.store.Close()
	got, err := d2.store.ReadAuxiliary("limit-events.jsonl")
	if err != nil || !bytes.Equal(got, wantLine) {
		t.Fatalf("restart duplicated or lost imported event: %q, %v", got, err)
	}
	if !bytes.Contains(d2.pool.SnapshotCooldown(), []byte(`"model":"deepseek-v4.1-flash"`)) {
		t.Fatal("cooldown was not reconstructed after restart")
	}
}

func TestNativeTransport6004ClosesQuotaStateLoop(t *testing.T) {
	reset := time.Now().UTC().Add(90 * time.Minute).Truncate(time.Second)
	stamp := reset.In(time.FixedZone("UTC+8", 8*60*60)).Format("2006-01-02 15:04:05")
	body := `{"code":6004,"msg":"usage exceeds frequency limit, but don't worry, your usage will reset at ` + stamp + ` UTC+8, alternatively, you can switch to another model"}`
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusTooManyRequests)
		_, _ = io.WriteString(w, body)
	}))
	defer upstream.Close()

	file := mediaDB(t)
	d, err := openDeep(file, "cap-e2e")
	if err != nil {
		t.Fatal(err)
	}
	defer d.store.Close()
	g := newGateway(config(""))
	g.deep = d
	defer g.upstream.CloseIdleConnections()
	defer g.transport.CloseIdleConnections()

	plan := transportPlan(upstream.URL, false)
	plan.Model = "deepseek-v4.1-flash-sg"
	plan.LogicalModel = "deepseek-v4.1-flash"
	plan.Realm = "intl"
	plan.Upstream.AccountUID = "synthetic-account"
	result := g.attempt(context.Background(), plan, nil)
	if result.status != http.StatusTooManyRequests {
		t.Fatalf("unexpected upstream result: %+v", result)
	}

	raw, err := d.store.ReadAuxiliary("limit-events.jsonl")
	if err != nil {
		t.Fatal(err)
	}
	var event struct {
		Account       string  `json:"account"`
		Realm         string  `json:"realm"`
		Model         string  `json:"model"`
		UpstreamModel string  `json:"upstream_model"`
		Reset         float64 `json:"reset"`
	}
	if err := json.Unmarshal(bytes.TrimSpace(raw), &event); err != nil {
		t.Fatal(err)
	}
	if event.Account != "synthetic-account" || event.Realm != "intl" || event.Model != "deepseek-v4.1-flash" || event.UpstreamModel != "deepseek-v4.1-flash-sg" || int64(event.Reset) != reset.Unix() {
		t.Fatalf("logical/upstream model quota event mismatch: %+v", event)
	}
	var snapshot struct {
		Entries []struct {
			UID   string `json:"uid"`
			Model string `json:"model"`
			Until int64  `json:"until_ms"`
		} `json:"entries"`
	}
	if err := json.Unmarshal(d.pool.SnapshotCooldown(), &snapshot); err != nil {
		t.Fatal(err)
	}
	if len(snapshot.Entries) != 1 || snapshot.Entries[0].UID != "synthetic-account" || snapshot.Entries[0].Model != "deepseek-v4.1-flash" || snapshot.Entries[0].Until != reset.UnixMilli() {
		t.Fatalf("upstream cap did not impose its exact logical-model cooldown: %+v", snapshot.Entries)
	}
}

func TestNativeTransportOrdinary429DoesNotCreateQuotaCap(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusTooManyRequests)
		_, _ = io.WriteString(w, `{"code":429,"msg":"temporary rate limit"}`)
	}))
	defer upstream.Close()
	d, err := openDeep(mediaDB(t), "ordinary-429")
	if err != nil {
		t.Fatal(err)
	}
	defer d.store.Close()
	g := newGateway(config(""))
	g.deep = d
	defer g.upstream.CloseIdleConnections()
	defer g.transport.CloseIdleConnections()
	plan := transportPlan(upstream.URL, false)
	plan.Model, plan.LogicalModel, plan.Realm = "deepseek-v4.1-flash-sg", "deepseek-v4.1-flash", "intl"
	plan.Upstream.AccountUID = "synthetic-account"
	if result := g.attempt(context.Background(), plan, nil); result.status != http.StatusTooManyRequests {
		t.Fatalf("unexpected upstream result: %+v", result)
	}
	raw, err := d.store.ReadAuxiliary("limit-events.jsonl")
	if err != nil || len(raw) != 0 {
		t.Fatalf("ordinary 429 was misclassified as a cap: %q, %v", raw, err)
	}
}

const transportSSE = "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hello\"}}]}\n\n" +
	"data: {\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}],\"usage\":{\"prompt_tokens\":2,\"completion_tokens\":1,\"total_tokens\":3}}\n\n"

func transportPlan(addr string, stream bool) nativePlan {
	return nativePlan{Decision: "native", RouteKind: "chat", Stream: stream, Model: "mock", LeaseID: "lease", AttemptID: "a",
		Upstream: upstreamPlan{URL: addr, Body: []byte(`{"stream":true}`), Headers: map[string]string{"Authorization": "Bearer synthetic", "X-WB-Internal-Token": "strip"}}}
}

func mockGateway(t *testing.T, control func(http.ResponseWriter, string, map[string]any), delegate http.HandlerFunc) *gateway {
	t.Helper()
	backend := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasPrefix(r.URL.Path, "/_internal/gateway/") {
			if delegate == nil {
				t.Error("unexpected fallback")
				w.WriteHeader(500)
				return
			}
			delegate(w, r)
			return
		}
		var m map[string]any
		if r.Method != "POST" || !matches(r.Header, tokenHeader, config("").Token) || !matches(r.Header, epochHeader, config("").Epoch) || r.Header.Get(ipHeader) != "" || r.Header.Get("Authorization") != "" || json.NewDecoder(r.Body).Decode(&m) != nil || m["epoch"] != config("").Epoch || m["request_id"] == nil {
			t.Error("invalid IPC identity or body")
			w.WriteHeader(403)
			return
		}
		control(w, strings.TrimPrefix(r.URL.Path, "/_internal/gateway/"), m)
	}))
	t.Cleanup(backend.Close)
	cfg := config(backend.URL)
	cfg.NativeRoutes = []string{"chat", "messages", "responses"}
	g := newGateway(cfg)
	t.Cleanup(g.transport.CloseIdleConnections)
	t.Cleanup(g.upstream.CloseIdleConnections)
	return g
}

func transportRequest(g *gateway, path, body string) *httptest.ResponseRecorder {
	w := httptest.NewRecorder()
	req := httptest.NewRequest("POST", path, strings.NewReader(body))
	req.Header.Set("Authorization", "Bearer public")
	req.Header.Set("X-WB-Client-IP", "spoof")
	req.Header.Set("X-Forwarded-For", "spoof")
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Cookie", "public")
	g.ServeHTTP(w, req)
	return w
}

func TestTransportSelection(t *testing.T) {
	const raw = " { \"model\" : \"x\", \"extra\": [2] } "
	var prepares, delegates atomic.Int32
	g := mockGateway(t, func(w http.ResponseWriter, op string, m map[string]any) {
		prepares.Add(1)
		headers := m["headers"].(map[string]any)
		if op != "prepare" || headers["authorization"] != "Bearer public" || headers["x-forwarded-for"] != nil || headers["x-wb-client-ip"] != nil || m["body"].(map[string]any)["model"] != "x" || m["client_ip"] == "spoof" {
			t.Error("incorrect preparation")
		}
		if m["route"] == "/messages" {
			io.WriteString(w, `{"decision":"reject","status":429,"headers":{"Retry-After":"3","X-WB-Internal-Token":"strip"},"body":{"type":"error","error":{"type":"rate_limit_error","message":"slow"}}}`)
			return
		}
		io.WriteString(w, `{"decision":"delegate"}`)
	}, func(w http.ResponseWriter, r *http.Request) {
		delegates.Add(1)
		body, _ := io.ReadAll(r.Body)
		if string(body) != raw || r.Header.Get("Authorization") != "Bearer public" {
			t.Error("delegate changed")
		}
		w.WriteHeader(204)
	})
	for _, path := range []string{"/v1/chat/completions", "/responses/compact", "/v1/messages/count_tokens", "/completions", "/panel", "/responses?key=test"} {
		if transportRequest(g, path, raw).Code != 204 {
			t.Fatal(path)
		}
	}
	w := transportRequest(g, "/messages", raw)
	if w.Code != 429 || w.Body.String() != `{"type":"error","error":{"type":"rate_limit_error","message":"slow"}}` || w.Header().Get("Retry-After") != "3" || w.Header().Get(tokenHeader) != "" || prepares.Load() != 2 || delegates.Load() != 6 || g.hits["rejected"]["messages"] != 1 {
		t.Fatal("selection or rejection mismatch")
	}
}

func TestTransportSettlement(t *testing.T) {
	t.Run("workbuddy-diagnostics", testWorkBuddyDiagnostics)
	for _, mode := range []string{"lost-ack", "conflict", "truncated", "retry", "same-id", "redirect", "idle", "body", "header"} {
		t.Run(mode, func(t *testing.T) {
			var calls, finishes, retries atomic.Int32
			up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				n := calls.Add(1)
				body, _ := io.ReadAll(r.Body)
				if string(body) != `{"stream":true}` || r.Header.Get("Authorization") != "Bearer synthetic" || r.Header.Get("Cookie") != "" || r.Header.Get(tokenHeader) != "" || r.Header.Get(epochHeader) != "" {
					t.Error("wrong upstream credentials or payload")
				}
				if mode == "redirect" {
					http.Redirect(w, r, "/other", 307)
					return
				}
				if mode == "header" || mode == "idle" || mode == "body" {
					if mode != "header" {
						w.(http.Flusher).Flush()
					}
					select {
					case <-r.Context().Done():
					case <-time.After(2 * time.Second):
						t.Error("timeout did not close upstream")
					}
					return
				}
				if n == 1 && (mode == "retry" || mode == "same-id") {
					w.WriteHeader(503)
					return
				}
				io.WriteString(w, transportSSE)
				if mode != "truncated" {
					io.WriteString(w, "data: [DONE]\n\n")
				}
			}))
			defer up.Close()
			p := transportPlan(up.URL, mode == "conflict" || mode == "truncated")
			switch mode {
			case "idle":
				p.Upstream.IdleMS = 40
			case "body":
				p.Upstream.BodyMS = 40
			case "header":
				p.Upstream.HeaderMS = 40
			}
			var first atomic.Value
			g := mockGateway(t, func(w http.ResponseWriter, op string, m map[string]any) {
				switch op {
				case "prepare":
					json.NewEncoder(w).Encode(p)
				case "retry_decision":
					retries.Add(1)
					if m["first_chunk_emitted"] != false || m["stage"] != float64(1) {
						t.Error("invalid retry context")
					}
					if mode == "retry" || mode == "same-id" {
						next := p
						if mode == "retry" {
							next.AttemptID = "b"
						}
						json.NewEncoder(w).Encode(next)
					} else {
						io.WriteString(w, `{"decision":"deny"}`)
					}
				case "finish":
					n := finishes.Add(1)
					if m["gateway_event_id"] != m["request_id"].(string)+":0" || m["lease_id"] != "lease" {
						t.Error("missing identity")
					}
					if mode == "retry" && (m["auto_retry"] != true || m["attempt_id"] != "b") {
						t.Error("wrong retry settlement")
					}
					if mode == "lost-ack" {
						raw, _ := json.Marshal(m)
						if n == 1 {
							first.Store(raw)
							panic(http.ErrAbortHandler)
						}
						if !bytes.Equal(raw, first.Load().([]byte)) || m["usage"].(map[string]any)["total_tokens"] != float64(3) {
							t.Error("changed finish")
						}
						io.WriteString(w, `{"status":"already_committed"}`)
						return
					}
					if mode == "conflict" {
						io.WriteString(w, `{"status":"conflict"}`)
						return
					}
					if (mode == "header" || mode == "idle" || mode == "body") && m["error_message"] != mode+"_timeout" {
						t.Error("wrong timeout")
					}
					io.WriteString(w, `{"status":"committed"}`)
				default:
					t.Error(op)
				}
			}, nil)
			w := transportRequest(g, "/v1/chat/completions", `{"model":"mock"}`)
			wantCalls, wantFinish := int32(1), int32(1)
			switch mode {
			case "lost-ack", "retry":
				if mode == "retry" {
					wantCalls = 2
				} else {
					wantFinish = 2
				}
				if w.Code != 200 || !strings.Contains(w.Body.String(), "hello") {
					t.Fatal("missing committed response")
				}
			case "conflict", "truncated":
				if retries.Load() != 0 || !strings.Contains(w.Body.String(), "hello") || !strings.Contains(w.Body.String(), "\"error\"") || strings.Contains(w.Body.String(), "[DONE]") {
					t.Fatal("stream replayed or false success")
				}
			default:
				if w.Code < 400 {
					t.Fatal("false success")
				}
			}
			if calls.Load() != wantCalls || finishes.Load() != wantFinish || g.pending != 0 || g.hits["native"]["chat"] != 1 {
				t.Fatalf("calls %d finishes %d", calls.Load(), finishes.Load())
			}
		})
	}
}

func TestTransportDisconnect(t *testing.T) {
	aborted := make(chan struct{})
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		io.Copy(io.Discard, r.Body)
		io.WriteString(w, transportSSE)
		w.(http.Flusher).Flush()
		select {
		case <-r.Context().Done():
			close(aborted)
		case <-time.After(3 * time.Second):
			t.Error("upstream not stopped")
		}
	}))
	defer up.Close()
	p := transportPlan(up.URL, true)
	p.LeaseTTLMS = 300
	renewed, finished, cancelled := make(chan struct{}, 1), make(chan struct{}, 1), make(chan struct{}, 1)
	g := mockGateway(t, func(w http.ResponseWriter, op string, m map[string]any) {
		switch op {
		case "prepare":
			json.NewEncoder(w).Encode(p)
		case "renew":
			if m["seq"] == float64(1) {
				renewed <- struct{}{}
			}
			io.WriteString(w, `{"ok":true}`)
		case "finish":
			if m["outcome"] != "client_aborted" {
				t.Error("missing client cancellation")
			}
			finished <- struct{}{}
			io.WriteString(w, `{"status":"committed"}`)
		case "cancel":
			cancelled <- struct{}{}
			io.WriteString(w, `{"ok":true}`)
		default:
			t.Error(op)
		}
	}, nil)
	public := httptest.NewServer(g)
	defer public.Close()
	c := public.Client()
	c.Timeout = 3 * time.Second
	res, err := c.Post(public.URL+"/v1/chat/completions", "application/json", strings.NewReader(`{"stream":true}`))
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	if _, err = bufio.NewReader(res.Body).ReadString('\n'); err != nil {
		t.Fatal(err)
	}
	select {
	case <-renewed:
	case <-time.After(time.Second):
		t.Fatal("missing renewal")
	}
	res.Body.Close()
	deadline := time.After(2 * time.Second)
	for _, ch := range []chan struct{}{aborted, finished, cancelled} {
		select {
		case <-ch:
		case <-deadline:
			t.Fatal("incomplete cancellation")
		}
	}
}

func TestTransportPoolAndProxy(t *testing.T) {
	var calls atomic.Int32
	var first atomic.Value
	proxy := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Host != "127.0.0.1:1" || r.Header.Get("Proxy-Authorization") == "" {
			t.Error("missing proxy routing")
		}
		if calls.Add(1) == 1 {
			first.Store(r.RemoteAddr)
		} else if r.RemoteAddr != first.Load() {
			t.Error("connection not reused")
		}
		io.WriteString(w, transportSSE+"data: [DONE]\n\n")
	}))
	defer proxy.Close()
	p := transportPlan("http://127.0.0.1:1/chat", false)
	p.Upstream.Proxy = strings.Replace(proxy.URL, "http://", "http://mock:mock@", 1)
	g := newGateway(config(proxy.URL))
	defer g.upstream.CloseIdleConnections()
	for i := 0; i < 2; i++ {
		if out := g.attempt(context.Background(), p, nil); out.status != 200 {
			t.Fatal(out.kind)
		}
	}
	if calls.Load() != 2 {
		t.Fatal("proxy bypassed")
	}
}

func TestTransportSOCKS(t *testing.T) {
	for _, scheme := range []string{"socks5", "socks5h"} {
		t.Run(scheme, func(t *testing.T) {
			ln, err := net.Listen("tcp4", "127.0.0.1:0")
			if err != nil {
				t.Fatal(err)
			}
			defer ln.Close()
			go func() {
				c, err := ln.Accept()
				if err != nil {
					return
				}
				defer c.Close()
				c.SetDeadline(time.Now().Add(2 * time.Second))
				var hello [3]byte
				if _, err = io.ReadFull(c, hello[:]); err != nil || hello != [3]byte{5, 1, 0} {
					return
				}
				c.Write([]byte{5, 0})
				var connect [10]byte
				if _, err = io.ReadFull(c, connect[:]); err != nil || connect != [10]byte{5, 1, 0, 1, 127, 0, 0, 1, 0, 1} {
					return
				}
				c.Write([]byte{5, 0, 0, 1, 127, 0, 0, 1, 0, 1})
				req, err := http.ReadRequest(bufio.NewReader(c))
				if err != nil {
					return
				}
				io.Copy(io.Discard, req.Body)
				io.WriteString(c, "HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n"+transportSSE+"data: [DONE]\n\n")
			}()
			p := transportPlan("http://127.0.0.1:1/chat", false)
			p.Upstream.Proxy = scheme + "://" + ln.Addr().String()
			g := newGateway(config("http://" + ln.Addr().String()))
			defer g.upstream.CloseIdleConnections()
			if out := g.attempt(context.Background(), p, nil); out.status != 200 {
				t.Fatal(out.kind)
			}
		})
	}
}

func TestTransportCommitBarrier(t *testing.T) {
	for _, kind := range []string{"chat", "messages", "responses"} {
		for _, stream := range []bool{true, false} {
			name := kind + "/json"
			if stream {
				name = kind + "/sse"
			}
			t.Run(name, func(t *testing.T) {
				up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					io.WriteString(w, transportSSE+"data: [DONE]\n\n")
				}))
				defer up.Close()
				p := transportPlan(up.URL, stream)
				p.RouteKind = kind
				atFinish, release := make(chan struct{}), make(chan struct{})
				g := mockGateway(t, func(w http.ResponseWriter, op string, m map[string]any) {
					switch op {
					case "prepare":
						json.NewEncoder(w).Encode(p)
					case "finish":
						if m["outcome"] != "completed" {
							t.Error("unexpected failure")
						}
						close(atFinish)
						<-release
						io.WriteString(w, `{"status":"committed"}`)
					default:
						t.Error(op)
					}
				}, nil)
				path := "/v1/" + kind
				if kind == "chat" {
					path += "/completions"
				}
				terminal := map[string]string{"chat": "[DONE]", "messages": "message_stop", "responses": "response.completed"}[kind]
				recorder := httptest.NewRecorder()
				req := httptest.NewRequest("POST", path, strings.NewReader(`{"model":"mock"}`))
				done := make(chan struct{})
				go func() { defer close(done); g.ServeHTTP(recorder, req) }()
				select {
				case <-atFinish:
					// The handler is blocked on the ACK and cannot be writing here.
					if stream {
						if !recorder.Flushed || !strings.Contains(recorder.Body.String(), "hello") || strings.Contains(recorder.Body.String(), terminal) {
							t.Error("bad pre-commit stream")
						}
					} else if recorder.Body.Len() != 0 {
						t.Error("early JSON")
					}
					admin := httptest.NewRecorder()
					status := httptest.NewRequest("GET", "/status", nil)
					status.Header = auth()
					g.admin(admin, status)
					if !strings.Contains(admin.Body.String(), `"pending_settlements":1`) || !strings.Contains(admin.Body.String(), `"mode":"native"`) {
						t.Error("incorrect status")
					}
				case <-time.After(time.Second):
					t.Error("missing finish")
				}
				close(release)
				<-done
				if recorder.Code != 200 || !strings.Contains(recorder.Body.String(), "hello") || stream && !strings.Contains(recorder.Body.String(), terminal) {
					t.Fatal("missing final")
				}
			})
		}
	}
}

func TestTransportLeaseRefused(t *testing.T) {
	stopped := make(chan struct{})
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		io.Copy(io.Discard, r.Body)
		w.(http.Flusher).Flush()
		select {
		case <-r.Context().Done():
			close(stopped)
		case <-time.After(2 * time.Second):
			t.Error("ignored lease rejection")
		}
	}))
	defer up.Close()
	plan := transportPlan(up.URL, false)
	plan.LeaseTTLMS = 300
	g := mockGateway(t, func(w http.ResponseWriter, op string, m map[string]any) {
		switch op {
		case "prepare":
			json.NewEncoder(w).Encode(plan)
		case "renew":
			w.WriteHeader(409)
		case "finish":
			if m["outcome"] != "unresolved" {
				t.Error("invalid settlement after lease failure")
			}
			io.WriteString(w, `{"status":"unresolved"}`)
		default:
			t.Error(op)
		}
	}, nil)
	w := transportRequest(g, "/v1/chat/completions", "{}")
	if w.Code != 503 || g.attempts != 1 || g.unacked != 1 {
		t.Fatal("invalid failure state")
	}
	select {
	case <-stopped:
	case <-time.After(time.Second):
		t.Fatal("request still active")
	}
}

func TestTransportPrepareBoundaries(t *testing.T) {
	var prepares, cancels atomic.Int32
	g := mockGateway(t, func(w http.ResponseWriter, op string, m map[string]any) {
		switch op {
		case "prepare":
			prepares.Add(1)
			panic(http.ErrAbortHandler)
		case "cancel":
			cancels.Add(1)
			io.WriteString(w, `{"ok":true}`)
		default:
			t.Error(op)
		}
	}, func(w http.ResponseWriter, r *http.Request) { io.Copy(w, r.Body) })
	for _, body := range []string{"{", "[]", `{"s":"` + strings.Repeat("x", maxFrame) + `"}`, `{"s":"` + strings.Repeat("x", maxFrame-32) + `"}`} {
		w := transportRequest(g, "/v1/chat/completions", body)
		if w.Code != 200 || w.Body.String() != body {
			t.Fatal("lost original body")
		}
	}
	w := transportRequest(g, "/v1/chat/completions", `{"model":"mock"}`)
	if w.Code != 503 || prepares.Load() != 1 || cancels.Load() != 1 || g.hits["delegate"]["chat"] != 4 {
		t.Fatal("ambiguous prepare replayed or lost")
	}
}

func TestRefusedDialDoesNotReplayPost(t *testing.T) {
	var posts, calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		posts.Add(1)
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, transportSSE+"data: [DONE]\n\n")
	}))
	defer server.Close()
	g := &gateway{upstream: newUpstreamTransport()}
	defer g.upstream.CloseIdleConnections()
	g.upstream.DialContext = dialUpstream(func(ctx context.Context, n, a string) (net.Conn, error) {
		if calls.Add(1) == 1 {
			return nil, syscall.ECONNREFUSED
		}
		return (&net.Dialer{}).DialContext(ctx, n, a)
	})
	result := g.attempt(context.Background(), transportPlan(server.URL, false), nil)
	if result.kind != "" || posts.Load() != 1 || calls.Load() != 2 {
		t.Fatalf("result=%q posts=%d dials=%d", result.kind, posts.Load(), calls.Load())
	}
}

func TestNoSocketThroughProxyIsDefinitiveFailure(t *testing.T) {
	g := &gateway{upstream: newUpstreamTransport()}
	var calls atomic.Int32
	g.upstream.DialContext = dialUpstream(func(context.Context, string, string) (net.Conn, error) {
		calls.Add(1)
		return nil, syscall.ECONNREFUSED
	})
	plan := transportPlan("http://127.0.0.1:1", false)
	plan.Upstream.Proxy = "http://127.0.0.1:2"
	result := g.attempt(context.Background(), plan, nil)
	if result.kind != "dial_error" || result.status != 502 || calls.Load() != 2 {
		t.Fatalf("result=%q dials=%d", result.kind, calls.Load())
	}
}

func TestUpstreamCapResetParsesJSONResetAt(t *testing.T) {
	want := time.Unix(1798124706, 0).UTC()
	for _, body := range []string{
		`{"code":6004,"resetAt":1798124706}`,
		`{"code":6004,"reset_at":1798124706000}`,
		`{"code":6004,"extra":{"resetAt":1798124706}}`,
	} {
		got, ok := upstreamCapReset([]byte(body))
		if !ok || !got.Equal(want) {
			t.Fatalf("body=%s got=%v ok=%v want=%v", body, got, ok, want)
		}
	}
}

func TestNativeModePassesErrorDetailsAndStopsUnsafeRetry(t *testing.T) {
	for _, tc := range []struct {
		name      string
		status    int
		headers   map[string]string
		body      string
		wantRetry int32
		wantCode  float64
		wantReset float64
		wantRA    float64
	}{
		{
			name:      "403-11140-no-retry",
			status:    403,
			body:      `{"code":11140,"msg":"banned"}`,
			wantRetry: 0,
			wantCode:  11140,
		},
		{
			name:      "500-with-choices-no-retry",
			status:    500,
			body:      `{"choices":[{"delta":{}}],"error":{"message":"late"}}`,
			wantRetry: 0,
		},
		{
			name:      "429-6004-forwards-reset-and-retry-after",
			status:    429,
			headers:   map[string]string{"Retry-After": "90"},
			body:      `{"code":6004,"resetAt":1798124706}`,
			wantRetry: 1,
			wantCode:  6004,
			wantReset: 1798124706,
			wantRA:    90,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				io.Copy(io.Discard, r.Body)
				w.Header().Set("Content-Type", "application/json")
				for k, v := range tc.headers {
					w.Header().Set(k, v)
				}
				w.WriteHeader(tc.status)
				io.WriteString(w, tc.body)
			}))
			defer up.Close()
			p := transportPlan(up.URL, false)
			var retries atomic.Int32
			var finishMsg map[string]any
			g := mockGateway(t, func(w http.ResponseWriter, op string, m map[string]any) {
				switch op {
				case "prepare":
					json.NewEncoder(w).Encode(p)
				case "retry_decision":
					retries.Add(1)
					io.WriteString(w, `{"decision":"stop"}`)
				case "finish":
					finishMsg = m
					io.WriteString(w, `{"status":"committed"}`)
				}
			}, nil)
			_ = transportRequest(g, "/v1/chat/completions", `{"model":"mock"}`)
			if retries.Load() != tc.wantRetry {
				t.Fatalf("retries=%d want=%d", retries.Load(), tc.wantRetry)
			}
			if finishMsg == nil {
				t.Fatal("missing finish")
			}
			if tc.wantCode > 0 && finishMsg["error_code"] != tc.wantCode {
				t.Fatalf("error_code=%v want=%v", finishMsg["error_code"], tc.wantCode)
			}
			if tc.wantReset > 0 && finishMsg["reset_at"] != tc.wantReset {
				t.Fatalf("reset_at=%v want=%v", finishMsg["reset_at"], tc.wantReset)
			}
			if tc.wantRA > 0 && finishMsg["retry_after"] != tc.wantRA {
				t.Fatalf("retry_after=%v want=%v", finishMsg["retry_after"], tc.wantRA)
			}
		})
	}
}

func TestDeepEngine6004RecordsRealmInLimitEvents(t *testing.T) {
	reset := time.Now().UTC().Add(90 * time.Minute).Truncate(time.Second)
	stamp := reset.In(time.FixedZone("UTC+8", 8*60*60)).Format("2006-01-02 15:04:05")
	body := `{"code":6004,"msg":"usage exceeds frequency limit, but don't worry, your usage will reset at ` + stamp + ` UTC+8, alternatively, you can switch to another model"}`
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusTooManyRequests)
		_, _ = io.WriteString(w, body)
	}))
	defer upstream.Close()

	g := newGateway(bootstrap{Token: "local", Epoch: "test-realm", Internal: "http://127.0.0.1:1", NativeRoutes: []string{"chat"}})
	defer g.transport.CloseIdleConnections()
	defer g.upstream.CloseIdleConnections()
	d := mediaEngine(t, mediaDB(t), "test-realm")
	d.standalone = true
	g.deep = d
	file := filepath.Join(t.TempDir(), "settings.json")
	p := &deepPolicy{Settings: file, Default: "intl"}
	p.Digest = saveAuthority(t, file, map[string]int{"limit": 0, "account": 0})
	p.WaitMS = 100
	p.Keys = []dispatch.Key{{Enabled: true, Secret: "synthetic", ID: "key"}}
	p.Accounts = []dispatch.Account{
		{Enabled: true, UID: "intl-acct-1", Realm: "intl", Models: []string{"deepseek-v4.1-flash"}, URL: upstream.URL, Headers: map[string]string{"Authorization": "Bearer mock"}},
	}
	if !d.install(p) {
		t.Fatal("install")
	}

	r := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"deepseek-v4.1-flash","messages":[{"role":"user","content":"hi"}]}`))
	r.Header.Set("Authorization", "Bearer synthetic")
	rec := httptest.NewRecorder()
	g.deepRequest(rec, r, "chat")
	if rec.Code != http.StatusTooManyRequests {
		t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
	}
	raw, err := d.store.ReadAuxiliary("limit-events.jsonl")
	if err != nil {
		t.Fatalf("ReadAuxiliary: %v", err)
	}
	var ev struct {
		Account string `json:"account"`
		Realm   string `json:"realm"`
		Model   string `json:"model"`
	}
	if err := json.Unmarshal(bytes.TrimSpace(raw), &ev); err != nil {
		t.Fatalf("unmarshal %q: %v", raw, err)
	}
	if ev.Account != "intl-acct-1" || ev.Realm != "intl" || ev.Model != "deepseek-v4.1-flash" {
		t.Fatalf("limit-events mismatch: %+v", ev)
	}
}
