package main

import (
	"context"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"path"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

type gateway struct {
	panel                                         *managedPanel
	history                                       responseHistory
	deep                                          *deepEngine
	outboundActive, outboundCalls, outboundErrors uint64
	metrics                                       gatewayMetrics
	slots                                         chan struct{}
	queued, queueLimit                            int
	wait                                          time.Duration
	upstream                                      *http.Transport
	accountPools                                  *accountTransportPool
	mode                                          string
	pending                                       int
	attempts, unacked                             uint64
	active                                        sync.WaitGroup
	cfg                                           bootstrap
	transport                                     *http.Transport
	proxy                                         *httputil.ReverseProxy
	stop                                          chan struct{}
	mu                                            sync.Mutex
	draining                                      bool
	grace                                         time.Duration
	inflight                                      int
	hits                                          map[string]map[string]uint64
}

func (g *gateway) beginDrain(ms int) {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.draining {
		return
	}
	g.draining = true
	if ms > 0 && ms < int(g.grace/time.Millisecond) {
		g.grace = time.Duration(ms) * time.Millisecond
	}
	close(g.stop)
}

// Renew deadlines on progress so healthy SSE streams have no total time limit.
type ipcConn struct{ net.Conn }

func (c ipcConn) Read(p []byte) (int, error) {
	c.SetReadDeadline(time.Now().Add(5 * time.Minute))
	return c.Conn.Read(p)
}
func (c ipcConn) Write(p []byte) (int, error) {
	c.SetWriteDeadline(time.Now().Add(30 * time.Second))
	return c.Conn.Write(p)
}

type streamWriter struct{ http.ResponseWriter }

func (w streamWriter) Unwrap() http.ResponseWriter { return w.ResponseWriter }

// Limit one blocked write, never the interval between healthy events.
// Clear the deadline after progress so an idle stream can resume normally.
// Use the same 30s per-write budget for SSE as normal responses so transient
// client backpressure on long reasoning streams is not misclassified as 499.
var sseWriteTimeout atomic.Int64

func init() {
	sseWriteTimeout.Store(int64(30 * time.Second))
}

func (w streamWriter) deadline() func() {
	timeout := 30 * time.Second
	if media, _, _ := strings.Cut(w.Header().Get("Content-Type"), ";"); strings.EqualFold(strings.TrimSpace(media), "text/event-stream") {
		timeout = time.Duration(sseWriteTimeout.Load())
	}
	rc := http.NewResponseController(w.ResponseWriter)
	rc.SetWriteDeadline(time.Now().Add(timeout))
	return func() { rc.SetWriteDeadline(time.Time{}) }
}
func (w streamWriter) WriteHeader(code int) { defer w.deadline()(); w.ResponseWriter.WriteHeader(code) }
func (w streamWriter) Write(p []byte) (int, error) {
	defer w.deadline()()
	return w.ResponseWriter.Write(p)
}
func (w streamWriter) FlushError() error {
	defer w.deadline()()
	return http.NewResponseController(w.ResponseWriter).Flush()
}

func strip(h http.Header) {
	for k := range h {
		name := strings.ToLower(strings.ReplaceAll(k, "_", "-"))
		if name == "x-wb-plan" || name == "x-wb-transport-error" || strings.HasPrefix(name, "x-wb-internal") || strings.HasPrefix(name, "x-forwarded") || strings.HasPrefix(name, "forwarded") ||
			name == "x-wb-client-ip" || name == "x-real-ip" || name == "true-client-ip" || name == "cf-connecting-ip" || name == "x-client-ip" {
			delete(h, k)
		}
	}
}

func newGateway(b bootstrap) *gateway {
	g := &gateway{cfg: b, stop: make(chan struct{}), grace: time.Duration(b.DrainMS) * time.Millisecond, hits: make(map[string]map[string]uint64)}
	g.slots = make(chan struct{}, delegateLimit)
	g.queueLimit, g.wait = delegateQueueLimit, delegateWait
	g.metrics.fallback = make(map[string]uint64)
	g.metrics.transport = make(map[string]uint64)
	g.mode = "native"
	g.upstream = newUpstreamTransport()
	g.accountPools = newAccountTransportPool(accountTransportPoolMax)
	if g.grace == 0 {
		g.grace = 30 * time.Second
	}
	for _, kind := range []string{"delegate", "native", "rejected"} {
		g.hits[kind] = map[string]uint64{"chat": 0, "responses": 0, "messages": 0, "other": 0}
	}
	target, _ := url.Parse(b.Internal)
	dialer := net.Dialer{Timeout: 3 * time.Second}
	g.transport = &http.Transport{
		DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
			conn, err := dialer.DialContext(ctx, "tcp4", target.Host)
			if err != nil {
				return nil, err
			}
			return ipcConn{conn}, nil
		},
		DisableCompression: true, MaxIdleConnsPerHost: 64, IdleConnTimeout: 60 * time.Second,
		ResponseHeaderTimeout: 5 * time.Minute, ExpectContinueTimeout: time.Second,
	}
	g.proxy = &httputil.ReverseProxy{
		Transport: g.transport, FlushInterval: -1, ErrorLog: log.New(io.Discard, "", 0),
		Rewrite: func(p *httputil.ProxyRequest) {
			out := p.Out
			out.URL.Scheme, out.URL.Host, out.Host = "http", target.Host, p.In.Host
			out.URL.RawQuery = p.In.URL.RawQuery
			out.Trailer = nil
			out.GetBody = nil
			if out.Body == nil && out.Method == "POST" {
				// A client idempotency hint must not make an empty POST replayable.
				out.Header.Del("Idempotency-Key")
				out.Header.Del("X-Idempotency-Key")
			}
			strip(out.Header)
			peer, _, _ := net.SplitHostPort(p.In.RemoteAddr)
			out.Header.Set(tokenHeader, b.Token)
			out.Header.Set(ipHeader, peer)
		},
		ModifyResponse: func(res *http.Response) error {
			strip(res.Header)
			res.Body = delegateBody{res.Body, g, res.Request.Context()}
			res.Trailer = nil
			return nil
		},
		ErrorHandler: g.proxyError,
	}
	return g
}

func route(p string) string {
	switch strings.TrimRight(strings.TrimPrefix(p, "/v1"), "/") {
	case "/chat/completions", "/completions":
		return "chat"
	case "/responses", "/responses/compact":
		return "responses"
	case "/messages", "/messages/count_tokens":
		return "messages"
	}
	return "other"
}

func reserved(p string) bool {
	p = strings.ToLower(strings.ReplaceAll(p, "\\", "/"))
	for _, candidate := range []string{"/" + strings.TrimLeft(p, "/"), path.Clean("/" + p)} {
		if candidate == "/outbound" || strings.HasPrefix(candidate, "/outbound/") || candidate == "/_internal" || strings.HasPrefix(candidate, "/_internal/") {
			return true
		}
	}
	return false
}

type pinnedAccount struct{}

func (g *gateway) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	key := route(r.URL.Path)
	code := 0
	switch {
	case reserved(r.URL.Path):
		code = 404
	case r.Method == "CONNECT" || r.Header.Get("Upgrade") != "":
		code = 400
	}

	g.mu.Lock()
	if g.draining {
		code = 503
	}
	if code != 0 {
		g.hits["rejected"][key]++
		g.mu.Unlock()
		if code == http.StatusNotFound {
			w.Header().Set("Content-Type", "application/json; charset=utf-8")
			w.WriteHeader(code)
			_, _ = w.Write([]byte(`{"error": {"message": "not found", "type": "invalid_request_error", "code": 404}}`))
			return
		}
		http.Error(w, http.StatusText(code), code)
		return
	}
	g.active.Add(1)
	g.inflight++
	g.mu.Unlock()
	defer g.active.Done()
	defer func() { g.mu.Lock(); g.inflight--; g.mu.Unlock() }()
	if g.deep != nil {
		if strings.HasPrefix(r.URL.Path, "/u/") {
			uid, suffix, ok := strings.Cut(r.URL.Path[3:], "/")
			if !ok || uid == "" || len(uid) > 256 || strings.ContainsAny(uid, "\\") || r.URL.RawPath != "" || route("/"+suffix) == "other" || r.Method != "POST" && r.Method != "OPTIONS" {
				http.NotFound(w, r)
				return
			}
			r = r.Clone(context.WithValue(r.Context(), pinnedAccount{}, uid))
			r.URL.Path = "/" + suffix
		}
		isDiscovery := r.URL.Path == "/v1/models" || r.URL.Path == "/models" || r.URL.Path == "/codex/models" || strings.HasPrefix(r.URL.Path, "/v1beta/models/")
		if (g.deep.standalone || g.deep.resident) && (route(r.URL.Path) != "other" || isDiscovery) {
			w.Header().Set("Access-Control-Allow-Origin", "*")
			w.Header().Set("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
			w.Header().Set("Access-Control-Allow-Headers", "Authorization, Content-Type, X-API-Key, Api-Key, X-Auth-Token, X-Goog-Api-Key, Anthropic-Version, Anthropic-Beta, X-Realm, X-Session-ID")
			if r.Method == "OPTIONS" {
				w.WriteHeader(http.StatusNoContent)
				return
			}
		}
		if g.serveCompat(w, r) {
			return
		}
		if !g.deepServe(w, r) {
			g.delegate(w, r, key, "other_route")
		}
		return
	}
	reason := "route_disabled"
	if key == "other" {
		if g.cfg.enabled("chat") && g.tryGemini(w, r) {
			return
		}
		reason = "other_route"
	} else if g.cfg.enabled(key) {
		reason = g.tryNative(streamWriter{w}, r, key)
		if reason == "" {
			return
		}
	}
	g.delegate(w, r, key, reason)
}

func (g *gateway) hit(bucket, key string) {
	g.mu.Lock()
	g.hits[bucket][key]++
	g.mu.Unlock()
}

func (b bootstrap) enabled(key string) bool {
	for _, k := range b.NativeRoutes {
		if k == key {
			return true
		}
	}
	return false
}
