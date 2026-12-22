package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func admissionStatus(t *testing.T, g *gateway) map[string]any {
	t.Helper()
	w := httptest.NewRecorder()
	r := httptest.NewRequest("GET", "/status", nil)
	r.Header = auth()
	g.admin(w, r)
	var status map[string]any
	if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &status) != nil || strings.Contains(w.Body.String(), "private-marker") {
		t.Fatal("invalid or unsafe status")
	}
	return status
}

func waitForQueue(t *testing.T, g *gateway, want int) {
	t.Helper()
	deadline := time.Now().Add(time.Second)
	for {
		g.mu.Lock()
		n := g.queued
		g.mu.Unlock()
		if n == want {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("queued=%d want %d", n, want)
		}
		time.Sleep(time.Millisecond)
	}
}

// Reserve a single permit directly to exercise admission without load.
func TestDelegateAdmission(t *testing.T) {
	var calls atomic.Int32
	g := mockGateway(t, nil, func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		io.Copy(w, r.Body)
	})
	g.slots = make(chan struct{}, 1)
	g.slots <- struct{}{}
	g.queueLimit = 1
	result := make(chan *httptest.ResponseRecorder, 1)
	go func() { result <- transportRequest(g, "/panel", " original ") }()
	waitForQueue(t, g, 1)
	s := admissionStatus(t, g)
	if s["queued"] != float64(1) || s["inflight"] != float64(0) {
		t.Fatal("queued counted as active")
	}
	w := transportRequest(g, "/panel", "overflow")
	if w.Code != 503 || w.Header().Get("Retry-After") != "1" || calls.Load() != 0 {
		t.Fatal("queue overflow reached Python")
	}
	<-g.slots
	select {
	case w = <-result:
		if w.Code != 200 || w.Body.String() != " original " || calls.Load() != 1 {
			t.Fatal("queue lost or replayed request")
		}
	case <-time.After(time.Second):
		t.Fatal("admission stuck")
	}
	g.slots <- struct{}{}
	g.wait = 30 * time.Millisecond
	if transportRequest(g, "/panel", "timeout").Code != 503 || calls.Load() != 1 {
		t.Fatal("timeout forwarded")
	}
	g.wait = delegateWait
	public := httptest.NewServer(g)
	defer public.Close()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	req, _ := http.NewRequestWithContext(ctx, "POST", public.URL+"/panel", strings.NewReader("cancelled"))
	done := make(chan struct{})
	go func() {
		defer close(done)
		if res, err := public.Client().Do(req); err == nil {
			res.Body.Close()
		}
	}()
	waitForQueue(t, g, 1)
	cancel()
	<-done
	waitForQueue(t, g, 0)
	<-g.slots
	public.Close()
	s = admissionStatus(t, g)
	if calls.Load() != 1 || s["inflight"] != float64(0) || s["queued"] != float64(0) {
		t.Fatal("cancelled request escaped")
	}
}

func TestDelegateMetricsAndNoReplay(t *testing.T) {
	var calls atomic.Int32
	g := mockGateway(t, func(w http.ResponseWriter, op string, m map[string]any) {
		if op != "prepare" {
			t.Error(op)
		}
		time.Sleep(4 * time.Millisecond)
		io.WriteString(w, `{"decision":"delegate","reason":"private-marker"}`)
	}, func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		io.Copy(io.Discard, r.Body)
		if r.URL.Path == "/lost" {
			panic(http.ErrAbortHandler)
		}
		w.WriteHeader(204)
	})
	if transportRequest(g, "/v1/chat/completions", "{}").Code != 204 {
		t.Fatal("delegate failed")
	}
	req := httptest.NewRequest("POST", "/lost", strings.NewReader("private-marker"))
	req.Header.Set("Idempotency-Key", "private-marker")
	w := httptest.NewRecorder()
	g.ServeHTTP(w, req)
	if calls.Load() != 2 || w.Code != 502 || strings.Contains(w.Body.String(), "private-marker") {
		t.Fatal("ambiguous response replayed or leaked")
	}
	s := admissionStatus(t, g)
	if s["connections_new"] != float64(1) || s["connections_reused"] != float64(2) || s["goroutines"].(float64) < 1 ||
		s["ipc_calls"] != float64(1) || s["ipc_errors"] != float64(0) || s["ipc_latency_ms"].(float64) < 1 || s["ipc_latency_max_ms"] != s["ipc_latency_ms"] {
		t.Fatalf("wrong metrics %v", s)
	}
	reasons := s["fallback_reasons"].(map[string]any)
	if reasons["python_delegate"] != float64(1) || reasons["other_route"] != float64(1) || len(s["transport_errors"].(map[string]any)) != 1 {
		t.Fatal("incorrect reason counters")
	}
}

func TestDelegateDialFailure(t *testing.T) {
	g := newGateway(config("http://127.0.0.1:1"))
	defer g.transport.CloseIdleConnections()
	g.transport.DialContext = func(context.Context, string, string) (net.Conn, error) {
		return nil, &net.OpError{Op: "dial", Net: "tcp", Err: errors.New("private-marker")}
	}
	w := transportRequest(g, "/panel", "{}")
	if w.Code != 503 || strings.Contains(w.Body.String(), "private-marker") {
		t.Fatal("dial failure misclassified")
	}
	if admissionStatus(t, g)["transport_errors"].(map[string]any)["delegate_dial"] != float64(1) {
		t.Fatal("missing dial count")
	}
}

// A zero-buffer pipe makes the very first write block, deterministically.
// The upstream and control plane are real, isolated loopback HTTP servers.
type stalledWriter struct {
	*httptest.ResponseRecorder
	net.Conn
}

func (w stalledWriter) Write(data []byte) (int, error) { return w.Conn.Write(data) }

func TestT018StalledSSE(t *testing.T) {
	for _, native := range []bool{true, false} {
		name := "delegate"
		if native {
			name = "native"
		}
		t.Run(name, func(t *testing.T) {
			prevTimeout := sseWriteTimeout.Swap(int64(time.Second))
			t.Cleanup(func() { sseWriteTimeout.Store(prevTimeout) })
			aborted := make(chan struct{})
			send := func(w http.ResponseWriter, r *http.Request) {
				io.Copy(io.Discard, r.Body)
				w.Header().Set("Content-Type", "text/event-stream")
				io.WriteString(w, transportSSE)
				w.(http.Flusher).Flush()
				select {
				case <-r.Context().Done():
					close(aborted)
				case <-time.After(3 * time.Second):
					t.Error("upstream left running")
				}
			}
			up := httptest.NewServer(http.HandlerFunc(send))
			defer up.Close()
			var finished, cancelled atomic.Int32
			g := mockGateway(t, func(w http.ResponseWriter, op string, m map[string]any) {
				switch op {
				case "prepare":
					json.NewEncoder(w).Encode(transportPlan(up.URL, true))
				case "finish":
					if m["outcome"] != "client_aborted" {
						t.Error("wrong outcome")
					}
					finished.Add(1)
					io.WriteString(w, `{"status":"committed"}`)
				case "cancel":
					cancelled.Add(1)
					io.WriteString(w, `{"ok":true}`)
				default:
					t.Error(op)
				}
			}, send)
			if !native {
				g.cfg.NativeRoutes = nil
			}
			writer, peer := net.Pipe()
			defer writer.Close()
			defer peer.Close()
			done := make(chan struct{})
			start := time.Now()
			deadline := time.After(2 * time.Second)
			go func() {
				defer close(done)
				g.ServeHTTP(stalledWriter{httptest.NewRecorder(), writer}, httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"stream":true}`)))
			}()
			for _, ch := range []chan struct{}{done, aborted} {
				select {
				case <-ch:
				case <-deadline:
					t.Fatal("release exceeded 2s")
				}
			}
			if g.inflight != 0 || g.pending != 0 || len(g.slots) != 0 || native && (finished.Load() != 1 || cancelled.Load() != 1) {
				t.Fatal("incomplete release")
			}
			t.Logf("blocked write to release: %v", time.Since(start))
		})
	}
}

func TestDelegateDrainAndControl(t *testing.T) {
	g := mockGateway(t, func(w http.ResponseWriter, op string, m map[string]any) {
		if op != "renew" {
			t.Error(op)
		}
		w.WriteHeader(409)
	}, nil)
	g.slots = make(chan struct{}, 1)
	g.slots <- struct{}{}
	result := make(chan int, 1)
	go func() { result <- transportRequest(g, "/panel", "queued").Code }()
	waitForQueue(t, g, 1)
	if err := g.post(context.Background(), "renew", g.identity("mock", nativePlan{}), new(map[string]any)); !errors.Is(err, errIPCRejected) {
		t.Fatalf("unexpected control result %v", err)
	}
	g.beginDrain(0)
	select {
	case code := <-result:
		if code != 503 {
			t.Fatal("drain admitted queued request")
		}
	case <-time.After(time.Second):
		t.Fatal("drain did not cancel queue")
	}
	<-g.slots
	s := admissionStatus(t, g)
	if s["ipc_errors"] != float64(1) || s["queued"] != float64(0) || s["inflight"] != float64(0) {
		t.Fatal("missing control failure or queue leak")
	}
}

func TestDelegateTruncatedBody(t *testing.T) {
	var calls atomic.Int32
	g := mockGateway(t, nil, func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		w.Header().Set("Content-Length", "100")
		io.WriteString(w, "partial")
	})
	public := httptest.NewServer(g)
	defer public.Close()
	res, err := public.Client().Post(public.URL+"/panel", "application/json", strings.NewReader("{}"))
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	data, err := io.ReadAll(res.Body)
	if err == nil || string(data) != "partial" || calls.Load() != 1 {
		t.Fatal("truncation masked or replayed")
	}
	if admissionStatus(t, g)["transport_errors"].(map[string]any)["delegate_eof"] != float64(1) {
		t.Fatal("truncation not recorded")
	}
}
