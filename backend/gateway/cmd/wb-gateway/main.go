package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"io"
	"log"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"runtime"
	"strconv"
	"strings"
	"syscall"
	"time"
	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

const (
	version     = "2.8.5"
	major       = 1
	minor       = 0
	tokenHeader = "X-WB-Internal-Token"
	epochHeader = "X-WB-Internal-Epoch"
	ipHeader    = "X-WB-Client-IP"
	maxFrame    = 2 << 20
	// maxChatBody caps chat/completion ingress bodies. It is deliberately
	// separate from maxFrame: maxFrame also bounds IPC frames, the stdin
	// bootstrap line and the Gemini bridge, all of which must stay small.
	//
	// PATCHED-BY-OPS (2026-12-15): upstream rejected anything over 2 MiB with
	// 413 before the request reached the provider, which made every long
	// CodeArts session fail (clients resend the whole conversation each turn,
	// and long sessions reach ~10 MB). 32 MiB matches the media route limit and
	// leaves room for deep_trim.go to shrink the payload without rejecting the
	// client outright.
	maxChatBody = 32 << 20
)

type bootstrap struct {
	Resident     bool     `json:"resident,omitempty"`
	LedgerPath   string   `json:"ledger_path,omitempty"`
	NativeRoutes []string `json:"native_routes"`
	Major        int      `json:"protocol_major"`
	Minor        int      `json:"protocol_minor"`
	Epoch        string   `json:"epoch"`
	Token        string   `json:"ipc_token"`
	Internal     string   `json:"internal_url"`
	Listen       string   `json:"listen_addr"`
	DrainMS      int      `json:"drain_timeout_ms"`
	Version      string   `json:"version"`
}

func (b bootstrap) validate() error {
	if b.Version != version {
		return errors.New("unsupported supervisor build")
	}
	if b.Major != major || b.Minor < 0 {
		return errors.New("unsupported IPC version")
	}
	if b.Token == "" || b.Epoch == "" || strings.ContainsAny(b.Token+b.Epoch, " \t\r\n") {
		return errors.New("invalid IPC credentials")
	}
	u, err := url.Parse(b.Internal)
	if err != nil || u.Scheme != "http" || u.Hostname() != "127.0.0.1" || b.Internal != "http://"+u.Host {
		return errors.New("invalid IPC origin")
	}
	port, err := strconv.Atoi(u.Port())
	if err != nil || port < 1 || port > 65535 {
		return errors.New("invalid IPC port")
	}
	if _, _, err := net.SplitHostPort(b.Listen); err != nil {
		return errors.New("invalid public address")
	}
	if len(b.NativeRoutes) == 0 {
		return errors.New("native routes required")
	}
	for _, route := range b.NativeRoutes {
		if route != "chat" && route != "messages" && route != "responses" {
			return errors.New("unknown native route")
		}
	}
	if b.DrainMS < 0 || b.DrainMS > 3600000 {
		return errors.New("invalid drain timeout")
	}
	return nil
}

func (b bootstrap) handshake(ctx context.Context, admin, public string) error {
	client := http.Client{Transport: &http.Transport{DisableKeepAlives: true}, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	for _, step := range []string{"hello", "ready"} {
		var body io.Reader
		method := "GET"
		if step == "ready" {
			method = "POST"
			caps := []string{"delegate", "outbound_v1"}
			if b.LedgerPath != "" {
				caps = append(caps, "deep_v1")
			}
			for _, k := range []string{"chat", "responses", "messages"} {
				if b.enabled(k) {
					caps = append(caps, "native_"+k)
				}
			}
			data, _ := json.Marshal(map[string]any{
				"epoch": b.Epoch, "protocol_major": major, "protocol_minor": minor,
				"version": version, "capabilities": caps,
				"admin_url": admin, "listen_addr": public,
			})
			body = bytes.NewReader(data)
		}
		req, err := http.NewRequestWithContext(ctx, method, b.Internal+"/_internal/gateway/"+step, body)
		if err != nil {
			return errors.New("invalid control request")
		}
		req.Header.Set(tokenHeader, b.Token)
		req.Header.Set(epochHeader, b.Epoch)
		if body != nil {
			req.Header.Set("Content-Type", "application/json")
		}
		res, err := client.Do(req)
		if err != nil {
			return errors.New("IPC " + step + " unavailable")
		}
		data, err := io.ReadAll(io.LimitReader(res.Body, maxFrame+1))
		res.Body.Close()
		var reply struct {
			OK             bool
			Epoch, Version string
			Major          int `json:"protocol_major"`
			Minor          int `json:"protocol_minor"`
		}
		if err != nil || len(data) > maxFrame || res.StatusCode != 200 || json.Unmarshal(data, &reply) != nil || !reply.OK || reply.Epoch != b.Epoch {
			return errors.New("IPC " + step + " rejected")
		}
		if step == "hello" && (reply.Major != major || reply.Minor < 0 || reply.Version != version) {
			return errors.New("incompatible supervisor")
		}
	}
	return nil
}

func matches(h http.Header, key, value string) bool {
	return len(h.Values(key)) == 1 && subtle.ConstantTimeCompare([]byte(h.Get(key)), []byte(value)) == 1
}

func (g *gateway) admin(w http.ResponseWriter, r *http.Request) {
	if !matches(r.Header, tokenHeader, g.cfg.Token) || len(r.Header.Values(ipHeader)) != 0 {
		w.WriteHeader(403)
		return
	}
	if !matches(r.Header, epochHeader, g.cfg.Epoch) {
		w.WriteHeader(409)
		return
	}
	if r.Method == "POST" && r.URL.Path == "/outbound" {
		g.outbound(w, r)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Content-Type", "application/json")
	switch {
	case r.Method == "GET" && r.URL.Path == "/credit-guard" && g.deep != nil && g.deep.pool != nil:
		policy := g.deep.policy.Load()
		if policy == nil {
			w.WriteHeader(503)
			return
		}
		accounts := append([]dispatch.Account(nil), policy.Accounts...)
		for i, a := range accounts {
			if rule := policy.Guards.resolve(a.Realm); rule != nil && a.Guard != nil {
				guard := *a.Guard
				guard.Cost = rule.Fallback
				accounts[i].Guard = &guard
			}
		}
		json.NewEncoder(w).Encode(map[string]any{"ok": true, "epoch": g.cfg.Epoch, "accounts": g.deep.pool.CreditSnapshot(accounts)})
	case r.Method == "POST" && r.URL.Path == "/probe" && g.deep != nil:
		http.NewResponseController(w).SetWriteDeadline(time.Now().Add(45 * time.Second))
		g.probe(w, r)
	case r.Method == "POST" && r.URL.Path == "/tls-bridge":
		var req struct {
			Address string `json:"address"`
			Secret  string `json:"secret"`
		}
		data, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 4096))
		if err != nil || json.Unmarshal(data, &req) != nil || setRefreshBridgeEndpoint(req.Address, req.Secret) != nil {
			http.Error(w, "invalid bridge endpoint", 400)
			return
		}
		json.NewEncoder(w).Encode(map[string]any{"ok": true, "epoch": g.cfg.Epoch})
	case r.Method == "POST" && g.panel != nil && r.URL.Path == "/refresh-account":
		http.NewResponseController(w).SetWriteDeadline(time.Now().Add(45 * time.Second))
		var req struct {
			Epoch string `json:"epoch"`
			UID   string `json:"uid"`
		}
		data, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxFrame))
		if err != nil || json.Unmarshal(data, &req) != nil || req.Epoch != g.cfg.Epoch || strings.TrimSpace(req.UID) == "" {
			http.Error(w, "invalid refresh request", 400)
			return
		}
		err = diskRefreshForce(r.Context(), g.panel.accounts, req.UID, true)
		if _, revoked := err.(refreshRevocation); g.panel.watcher != nil && (err == nil || revoked) {
			g.panel.watcher.reload(time.Now())
		}
		if err != nil {
			json.NewEncoder(w).Encode(map[string]any{"ok": true, "epoch": g.cfg.Epoch, "refreshed": false, "error": err.Error()})
			return
		}
		json.NewEncoder(w).Encode(map[string]any{"ok": true, "epoch": g.cfg.Epoch, "refreshed": true})
	case r.Method == "POST" && g.panel != nil && r.URL.Path == "/switch-python":
		if os.Getenv("WB_UPGRADE_LAUNCH") != "1" || os.Getenv("WB_UPGRADE_LOCKED") != "0" || os.Getenv("WB_UPGRADE_MODE") != "go" || !g.panel.switchPython.CompareAndSwap(false, true) {
			w.WriteHeader(409)
			return
		}
		json.NewEncoder(w).Encode(map[string]any{"ok": true, "epoch": g.cfg.Epoch})
		// Let the authenticated action return before draining the public listener.
		time.AfterFunc(700*time.Millisecond, func() { g.beginDrain(0) })
	case r.Method == "GET" && r.URL.Path == "/keepalive-status" && g.deep != nil:
		json.NewEncoder(w).Encode(mergeKeepaliveStatus(g.deep.keepaliveState(), g.cfg.Epoch))
	case r.Method == "POST" && r.URL.Path == "/keepalive-run" && g.deep != nil:
		g.deep.keepaliveState().requestRun()
		json.NewEncoder(w).Encode(map[string]any{"ok": true, "epoch": g.cfg.Epoch, "queued": true})
	case r.Method == "POST" && g.panel != nil && (r.URL.Path == "/reload" || r.URL.Path == "/restart-panel"):
		if r.URL.Path == "/reload" {
			g.panel.watcher.mu.Lock()
			g.panel.watcher.next = time.Time{}
			ok := g.panel.watcher.reloadLocked(time.Now())
			g.panel.watcher.mu.Unlock()
			if !ok {
				http.Error(w, "policy unavailable", 503)
				return
			}
		} else {
			select {
			case g.panel.restart <- struct{}{}:
			default:
			}
		}
		json.NewEncoder(w).Encode(map[string]any{"ok": true, "epoch": g.cfg.Epoch})
	case r.Method == "POST" && r.URL.Path == "/clear-unresolved" && g.deep != nil && g.deep.store != nil:
		cleared, err := g.deep.store.ClearUnresolved()
		if err != nil {
			http.Error(w, "clear unresolved failed", 503)
			return
		}
		g.deep.blocked.Store(false)
		json.NewEncoder(w).Encode(map[string]any{"ok": true, "epoch": g.cfg.Epoch, "cleared": cleared})
	case r.Method == "POST" && r.URL.Path == "/policy" && g.deep != nil && g.panel == nil:
		var p deepPolicy
		data, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxFrame))
		if err != nil {
			log.Printf("Go /policy rejected: body read failed: %v", err)
			http.Error(w, "policy rejected: body read failed", 400)
			return
		}
		if err := json.Unmarshal(data, &p); err != nil {
			log.Printf("Go /policy rejected: invalid JSON: %v", err)
			http.Error(w, "policy rejected: invalid JSON", 400)
			return
		}
		if reason := g.deep.installWithReason(&p); reason != "" {
			log.Printf("Go /policy rejected: %s", reason)
			http.Error(w, "policy rejected: "+reason, 400)
			return
		}
		json.NewEncoder(w).Encode(map[string]any{"ok": true, "renew_uid": g.deep.renewDue(&p, time.Now().Unix())})
	case r.Method == "GET" && r.URL.Path == "/status":
		var active, settled int64
		var deepQueued, chatLimit, chatActive int
		var blocked, autoRoute, autoTrim, guard, retry bool
		if g.deep != nil {
			active = g.deep.active.Load()
			settled = g.deep.settled.Load()
			policy := g.deep.policy.Load()
			if g.deep.pool != nil {
				// Keep the displayed limit and permit counts on the same
				// revision without doing policy file I/O under the pool lock.
				for {
					deepQueued, chatActive = g.deep.pool.Counts()
					latest := g.deep.policy.Load()
					if policy == latest {
						break
					}
					policy = latest
				}
			}
			if policy != nil {
				chatLimit = policy.Limit
				autoRoute = goOption("AUTO_ROUTE", policy.AutoRoute)
				autoTrim = goOption("AUTO_TRIM", policy.AutoTrim)
				guard = goOption("CONTEXT_GUARD", policy.ContextGuard)
				retry = policy.RetryTransient
			}
			blocked = g.deep.blocked.Load() || !policy.current()
		}
		g.mu.Lock()
		var panelPID int64
		var panelRestarts uint64
		var panelHealthy bool
		if g.panel != nil {
			panelPID = g.panel.pid.Load()
			panelRestarts = g.panel.restarts.Load()
			panelHealthy = g.panel.peer.Load() != nil
		}
		m := &g.metrics
		mean := m.total / time.Duration(max(m.calls, 1))
		data, _ := json.Marshal(map[string]any{
			"ok": true, "epoch": g.cfg.Epoch, "version": version,
			"independent": g.deep != nil, "deep_active": active, "deep_settled": settled, "deep_blocked": blocked, "active_engine": "go", "mode": g.mode, "hits": g.hits, "native_routes": g.cfg.NativeRoutes,
			"managed_panel": g.panel != nil, "panel_healthy": panelHealthy, "panel_restarts": panelRestarts, "panel_pid": panelPID,
			"go_auto_route": autoRoute, "go_auto_trim": autoTrim, "go_context_guard": guard, "go_retry_transient": retry,
			"deep_queued": deepQueued, "deep_chat_limit": chatLimit, "deep_chat_active": chatActive,
			"queued": g.queued, "goroutines": runtime.NumGoroutine(),
			"outbound_active": g.outboundActive, "outbound_calls": g.outboundCalls, "outbound_errors": g.outboundErrors,
			"connections_new": m.fresh, "connections_reused": m.reused,
			"ipc_calls": m.calls, "ipc_errors": m.failures,
			"ipc_latency_ms": mean.Milliseconds(), "ipc_latency_max_ms": m.max.Milliseconds(),
			"fallback_reasons": m.fallback, "transport_errors": m.transport,
			"inflight": g.inflight, "draining": g.draining, "pending_settlements": g.pending,
			"native_attempts": g.attempts, "settlement_failures": g.unacked,
		})
		g.mu.Unlock()
		w.Write(data)
	case r.Method == "POST" && r.URL.Path == "/drain":
		var d struct {
			Epoch     string
			TimeoutMS int `json:"timeout_ms"`
		}
		data, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxFrame))
		if err != nil || (len(data) > 0 && json.Unmarshal(data, &d) != nil) || d.TimeoutMS < 0 {
			w.WriteHeader(400)
			return
		}
		if d.Epoch != g.cfg.Epoch {
			w.WriteHeader(409)
			return
		}
		g.beginDrain(d.TimeoutMS)
		g.mu.Lock()
		pending := g.pending
		g.mu.Unlock()
		json.NewEncoder(w).Encode(map[string]any{"ok": true, "draining": true, "pending": pending})
	default:
		w.WriteHeader(404)
	}
}

func run(ctx context.Context, stdin io.Reader) error {
	startup, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()
	frames := make(chan []byte, 1)
	eof := make(chan struct{})
	go func() {
		defer close(eof)
		r := bufio.NewReaderSize(stdin, maxFrame+1)
		line, err := r.ReadSlice('\n')
		if err != nil {
			close(frames)
			return
		}
		frames <- bytes.Clone(line)
		io.Copy(io.Discard, r)
	}()
	var b bootstrap
	select {
	case <-startup.Done():
		return errors.New("bootstrap timeout")
	case line := <-frames:
		if json.Unmarshal(line, &b) != nil {
			return errors.New("invalid bootstrap")
		}
	}
	if err := b.validate(); err != nil {
		return err
	}
	go func() {
		select {
		case <-eof:
			cancel()
		case <-startup.Done():
		}
	}()
	public, err := net.Listen("tcp", b.Listen)
	if err != nil {
		return errors.New("public bind failed")
	}
	defer public.Close()
	local, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		return errors.New("admin bind failed")
	}
	defer local.Close()
	g := newGateway(b)
	if b.LedgerPath != "" {
		g.deep, err = openDeep(b.LedgerPath, b.Epoch)
		if err != nil {
			return err
		}
		g.deep.resident = b.Resident
		defer g.deep.store.Close()
	}
	defer g.transport.CloseIdleConnections()
	defer g.upstream.CloseIdleConnections()
	quiet := log.New(io.Discard, "", 0)
	admin := &http.Server{
		Handler: http.HandlerFunc(g.admin), ErrorLog: quiet, DisableGeneralOptionsHandler: true,
		ReadTimeout: 5 * time.Second, WriteTimeout: 5 * time.Second,
		IdleTimeout: 10 * time.Second, MaxHeaderBytes: maxPlanHeader + 16384,
	}
	ingress := &http.Server{
		Handler: g, ErrorLog: quiet, DisableGeneralOptionsHandler: true,
		ReadHeaderTimeout: 10 * time.Second, ReadTimeout: 2 * time.Minute, IdleTimeout: 90 * time.Second,
	}
	failed := make(chan error, 2)
	go func() { failed <- admin.Serve(local) }()
	defer admin.Close()
	if b.Resident {
		if g.deep == nil {
			return errors.New("resident requires direct ledger")
		}
		if err := json.NewEncoder(os.Stdout).Encode(map[string]string{"admin": "http://" + local.Addr().String()}); err != nil {
			return err
		}
	} else if err := b.handshake(startup, "http://"+local.Addr().String(), public.Addr().String()); err != nil {
		return err
	}
	cancel()
	go func() { failed <- ingress.Serve(public) }()
	defer ingress.Close()
	select {
	case <-ctx.Done():
	case <-eof:
	case <-g.stop:
	case <-failed:
		return errors.New("gateway listener stopped")
	}
	g.beginDrain(0)
	drain, done := context.WithTimeout(context.Background(), g.grace)
	defer done()
	if ingress.Shutdown(drain) != nil {
		ingress.Close()
		// Close interrupts the client sockets. Allow detached settlement RPCs to finish.
		drained := make(chan struct{})
		go func() { g.active.Wait(); close(drained) }()
		select {
		case <-drained:
		case <-time.After(5 * time.Second):
		}
	}
	// Keep status available during public drain and flush the admin ACK.
	finish, stop := context.WithTimeout(context.Background(), time.Second)
	defer stop()
	admin.Shutdown(finish)
	return nil
}

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	start := run
	if len(os.Args) >= 2 && os.Args[1] == "--autonomous" {
		start = autonomous
	} else if len(os.Args) == 2 && os.Args[1] == "--standalone" {
		start = standalone
	}
	if err := start(ctx, os.Stdin); err != nil {
		if sw, ok := err.(*pythonSwitch); ok {
			stop()
			if err := replaceLauncher(sw.args); err != nil {
				log.Fatal("cannot restart upgrade launcher")
			}
			return
		}
		log.Fatal(err)
	}
}
