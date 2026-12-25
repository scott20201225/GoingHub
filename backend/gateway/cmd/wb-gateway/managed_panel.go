package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"time"
)

// The inference listener and the ledger are never handed off to the worker.
// Publish a fresh, immutable reverse proxy only after the private handshake.
type managedPanel struct {
	switchPython                  atomic.Bool
	python, root, accounts, usage string
	watcher                       *diskWatcher
	peer                          atomic.Pointer[gateway]
	pid                           atomic.Int64
	restarts                      atomic.Uint64
	restart                       chan struct{}
}

func (p *managedPanel) serve(w http.ResponseWriter, r *http.Request) {
	peer := p.peer.Load()
	if peer == nil {
		w.Header().Set("Retry-After", "2")
		http.Error(w, "management service restarting", 503)
		return
	}
	peer.ServeHTTP(w, r)
}

// Dashboard requests authenticate with a panel session, not an inference
// key. Keep this list exact: a session header must never redirect generation.
func panelCatalog(r *http.Request) bool {
	if r.Method != "GET" {
		return false
	}
	switch r.URL.Path {
	case "/v1/models", "/models", "/codex/models", "/v1/media/models", "/v1/media/tasks", "/v1/usage", "/v1/balance-summary":
		// When WB_PANEL_LOOPBACK_OPEN is active, local dashboard requests have no
		// panel token; forward these discovery/summary endpoints to Python so they
		// retain full catalog metadata and dynamic model lists.
		return r.Header.Get("X-Panel-Token") != "" || panelLoopbackAllowed(r)
	}
	return false
}

// panelWatermarkRequest reports browser panel requests to the watermark strip
// endpoint that carry a panel session header. They delegate to Python so the
// panel session (not an API key in browser localStorage) authenticates them.
// API-key clients without X-Panel-Token continue to Go's native serveAux.
func panelWatermarkRequest(r *http.Request) bool {
	// Delegate only browser panel-session requests that carry NO API key.
	// Requests with an API key must stay on Go's native serveAux even if they
	// also carry a stale/garbage X-Panel-Token header (TestM29Aux contract).
	return r != nil && r.Method == "POST" &&
		r.URL.Path == "/v1/images/strip-watermark" &&
		r.Header.Get("X-Panel-Token") != "" && deepSecret(r) == ""
}

// Never delegate an inference path, even while the management worker is down.
func panelPath(name string) bool {
	clean := path.Clean("/" + strings.ReplaceAll(name, "\\", "/"))
	if reserved(name) || deepRoute(clean) != "" {
		return false
	}
	// External account management APIs authenticate with external API keys in
	// Python; delegate them to the worker instead of falling into Go 404.
	if clean == "/v1/accounts" || clean == "/v1/accounts/authorize" ||
		strings.HasPrefix(clean, "/v1/accounts/authorize/") {
		return true
	}
	for _, prefix := range []string{"/v1", "/v1beta", "/models", "/codex", "/messages", "/responses", "/completions", "/chat", "/images", "/audio", "/videos", "/embeddings", "/mcp", "/u"} {
		if clean == prefix || strings.HasPrefix(clean, prefix+"/") {
			return false
		}
	}
	return true
}

func (p *managedPanel) start(ctx context.Context, g *gateway) (func(), error) {
	l, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		return nil, errors.New("private control listener unavailable")
	}
	admin := &http.Server{Handler: http.HandlerFunc(g.admin), ReadHeaderTimeout: 5 * time.Second, IdleTimeout: 30 * time.Second, ReadTimeout: 30 * time.Second, ErrorLog: log.New(io.Discard, "", 0)}
	c, cancel := context.WithCancel(ctx)
	done := make(chan struct{})
	go func() { _ = admin.Serve(l) }()
	go func() {
		defer close(done)
		backoff := time.Second
		for c.Err() == nil {
			since := time.Now()
			manual := p.worker(c, g, "http://"+l.Addr().String())
			if c.Err() != nil {
				return
			}
			if manual || time.Since(since) > time.Minute {
				backoff = time.Second
			}
			if !manual {
				log.Print("management worker unavailable; retrying")
				select {
				case <-c.Done():
					return
				case <-time.After(backoff):
				}
				backoff = min(30*time.Second, 2*backoff)
			}
			p.restarts.Add(1)
		}
	}()
	return func() { cancel(); <-done; admin.Close(); l.Close() }, nil
}

func (p *managedPanel) worker(ctx context.Context, g *gateway, admin string) bool {
	host, port, _ := net.SplitHostPort(g.cfg.Listen)
	args := []string{"-X", "utf8", "-u", filepath.Join(p.root, "wb_proxy.py"), "--host", host, "--port", port, "--accounts-dir", p.accounts, "--usage-dir", p.usage, "--gateway-engine", "go"}
	if host == "0.0.0.0" {
		args = append(args, "--lan")
	}
	cmd := exec.Command(p.python, args...)
	cmd.Dir = p.root
	cmd.Env = append(os.Environ(), "WB_RESIDENT_WORKER=1", "WB_GO_PARENT=1", "WB_GATEWAY_ENGINE=go", "WB_GATEWAY_DEEP=1", "WB_GATEWAY_NATIVE_ROUTES=chat,responses,messages")
	input, err := cmd.StdinPipe()
	if err != nil {
		return false
	}
	defer input.Close()
	out, err := cmd.StdoutPipe()
	if err != nil {
		return false
	}
	defer out.Close()
	if cmd.Start() != nil {
		return false
	}
	p.pid.Store(int64(cmd.Process.Pid))
	defer p.pid.Store(0)
	ready := make(chan string, 1)
	exited := make(chan struct{})
	go func() {
		scan := bufio.NewScanner(out)
		scan.Buffer(make([]byte, 4096), 1<<20)
		sent := false
		for scan.Scan() {
			if !sent && strings.HasPrefix(scan.Text(), "WB_PANEL_READY=") {
				addr := strings.TrimSpace(strings.TrimPrefix(scan.Text(), "WB_PANEL_READY="))
				h, v, err := net.SplitHostPort(addr)
				n, e := strconv.Atoi(v)
				if err == nil && e == nil && h == "127.0.0.1" && n > 0 && n <= 65535 {
					ready <- addr
					sent = true
				}
			}
		}
		if scan.Err() != nil {
			io.Copy(io.Discard, out)
		}
		_ = cmd.Wait()
		close(exited)
	}()
	defer func() {
		if peer := p.peer.Swap(nil); peer != nil {
			peer.transport.CloseIdleConnections()
			peer.upstream.CloseIdleConnections()
		}
		input.Close()
		select {
		case <-exited:
		case <-time.After(6 * time.Second):
			_ = cmd.Process.Kill()
			<-exited
		}
	}()
	info := struct {
		bootstrap
		Admin string `json:"admin"`
		PID   int    `json:"pid"`
	}{g.cfg, admin, os.Getpid()}
	if json.NewEncoder(input).Encode(info) != nil {
		return false
	}
	select {
	case <-ctx.Done():
		return false
	case <-exited:
		return false
	case <-time.After(60 * time.Second):
		return false
	case addr := <-ready:
		// First boot may persist panel defaults. Bind them before advertising readiness.
		p.watcher.reload(time.Now())
		b := g.cfg
		b.Internal = "http://" + addr
		b.NativeRoutes = nil
		p.peer.Store(newGateway(b))
	}
	select {
	case <-ctx.Done():
		return false
	case <-exited:
		return false
	case <-p.restart:
		select {
		case <-ctx.Done():
		case <-time.After(650 * time.Millisecond):
		}
		return true
	}
}
