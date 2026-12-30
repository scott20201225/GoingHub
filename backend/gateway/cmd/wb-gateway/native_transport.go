package main

import (
	"bytes"
	"container/list"
	"context"
	"crypto/rand"
	"crypto/tls"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"log"
	"mime"
	"net"
	"net/http"
	"net/url"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
	"unicode/utf8"

	"workbuddy2api-hub/wb-gateway/internal/ledger"
)

type nativePlan struct {
	RequestID    string            `json:"request_id"`
	Decision     string            `json:"decision"`
	RouteKind    string            `json:"route_kind"`
	LeaseID      string            `json:"lease_id"`
	AttemptID    string            `json:"attempt_id"`
	LeaseTTLMS   int               `json:"lease_ttl_ms"`
	KeyID        string            `json:"key_id"`
	Realm        string            `json:"realm"`
	Model        string            `json:"model"`
	LogicalModel string            `json:"logical_model,omitempty"`
	BilledModel  string            `json:"billed_model"`
	EchoModel    string            `json:"echo_model"`
	Effort       string            `json:"effort"`
	Stream       bool              `json:"stream"`
	Plan         map[string]any    `json:"plan"`
	Upstream     upstreamPlan      `json:"upstream"`
	Status       int               `json:"status"`
	Headers      map[string]string `json:"headers"`
	Body         json.RawMessage   `json:"body"`
	Redact       *redactSession    `json:"-"`
}

type upstreamPlan struct {
	URL        string            `json:"url"`
	Headers    map[string]string `json:"headers"`
	Body       []byte            `json:"body_b64"`
	RawBody    []byte            `json:"-"`
	Encoding   string            `json:"body_encoding"`
	Proxy      string            `json:"proxy"`
	HeaderMS   int               `json:"header_timeout_ms"`
	IdleMS     int               `json:"idle_timeout_ms"`
	BodyMS     int               `json:"body_timeout_ms"`
	AccountUID string            `json:"account_uid"`
}

func cleanHeaders(h http.Header) {
	strip(h)
	for _, line := range h.Values("Connection") {
		for _, k := range strings.Split(line, ",") {
			h.Del(strings.TrimSpace(k))
		}
	}
	for _, k := range []string{"Connection", "Proxy-Connection", "Proxy-Authorization", "Proxy-Authenticate",
		"Keep-Alive", "Transfer-Encoding", "Trailer", "Te", "Upgrade", "Content-Length", "Host"} {
		h.Del(k)
	}
}

var errIPCRejected = errors.New("IPC rejected")

func (g *gateway) rpc(ctx context.Context, op string, data []byte, reply any) (rpcErr error) {
	start := time.Now()
	defer func() { g.observeRPC(start, rpcErr) }()
	if len(data) > maxFrame {
		return errors.New("oversized IPC frame")
	}
	req, err := http.NewRequestWithContext(ctx, "POST", g.cfg.Internal+"/_internal/gateway/"+op, bytes.NewReader(data))
	if err != nil {
		return err
	}
	req.Header.Set(tokenHeader, g.cfg.Token)
	req.Header.Set(epochHeader, g.cfg.Epoch)
	req.Header.Set("Content-Type", "application/json")
	res, err := g.transport.RoundTrip(g.trace(req))
	if err != nil {
		return err
	}
	defer res.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(res.Body, maxFrame+1))
	if res.StatusCode >= 300 && res.StatusCode < 500 {
		return errIPCRejected
	}
	if err != nil || len(raw) > maxFrame || res.StatusCode != 200 {
		return errors.New("IPC unavailable")
	}
	return json.Unmarshal(raw, reply)
}

func (g *gateway) post(ctx context.Context, op string, msg map[string]any, reply any) error {
	ctx, stop := context.WithTimeout(ctx, 3*time.Second)
	defer stop()
	data, err := json.Marshal(msg)
	if err != nil {
		return err
	}
	return g.rpc(ctx, op, data, reply)
}

// Only a request that has never been prepared or was explicitly delegated
// may reach the compatibility proxy. Preserve bytes even on parse failure.
func (g *gateway) tryNative(w streamWriter, r *http.Request, key string) string {
	if r.Method != "POST" || r.ContentLength <= 0 || r.ContentLength > maxFrame ||
		len(r.TransferEncoding) > 0 || r.Header.Get("Content-Encoding") != "" || r.URL.RawPath != "" {
		return "request_shape"
	}
	// Support ?key= / ?api_key= / ?realm= on the native path too so query-key
	// clients and Authorization: Bearer clients behave identically instead of
	// one silently falling back to Python classic and bypassing native guards.
	qkey, qrealm := "", ""
	if r.URL.RawQuery != "" {
		q, err := url.ParseQuery(r.URL.RawQuery)
		if err != nil {
			return "request_shape"
		}
		for name, vals := range q {
			switch strings.ToLower(name) {
			case "key", "api_key", "api-key":
				if len(vals) != 1 {
					return "request_shape"
				}
				v := strings.TrimSpace(vals[0])
				if v == "" {
					continue
				}
				if qkey != "" && qkey != v {
					return "request_shape"
				}
				qkey = v
			case "realm":
				if len(vals) != 1 {
					return "request_shape"
				}
				v := strings.TrimSpace(vals[0])
				if v == "" {
					continue
				}
				if qrealm != "" && qrealm != v {
					return "request_shape"
				}
				qrealm = v
			default:
				return "request_shape"
			}
		}
		if qkey != "" {
			// If any header credential is already present and disagrees with the
			// query key, keep the legacy delegate path (ambiguous credential).
			if hdr := r.Header.Get("Authorization"); hdr != "" {
				parts := strings.Fields(hdr)
				if len(parts) != 2 || !strings.EqualFold(parts[0], "Bearer") || parts[1] != qkey {
					return "request_shape"
				}
			}
			if xk := r.Header.Get("X-Api-Key"); xk != "" && xk != qkey {
				return "request_shape"
			}
			if gk := r.Header.Get("X-Goog-Api-Key"); gk != "" && gk != qkey {
				return "request_shape"
			}
		}
	}
	switch strings.TrimPrefix(r.URL.Path, "/v1") {
	case "/chat/completions", "/responses", "/messages":
	default:
		return "unsupported_route"
	}
	if ct := r.Header.Get("Content-Type"); ct != "" {
		m, _, err := mime.ParseMediaType(ct)
		if err != nil || m != "application/json" {
			return "content_type"
		}
	}
	h := r.Header.Clone()
	cleanHeaders(h)
	if qkey != "" && h.Get("Authorization") == "" && h.Get("X-Api-Key") == "" && h.Get("X-Goog-Api-Key") == "" {
		h.Set("Authorization", "Bearer "+qkey)
	}
	if qrealm != "" && h.Get("X-Realm") == "" {
		h.Set("X-Realm", qrealm)
	}
	headers := map[string]string{"host": r.Host}
	for k, v := range h {
		if len(v) != 1 || !utf8.ValidString(v[0]) {
			return "headers"
		}
		headers[strings.ToLower(k)] = v[0]
	}
	start := time.Now()
	raw, err := io.ReadAll(io.LimitReader(r.Body, maxFrame+1))
	if err != nil || int64(len(raw)) != r.ContentLength {
		g.hit("rejected", key)
		nativeError(w, key, 400, false, "invalid request body")
		return ""
	}
	r.Body = io.NopCloser(bytes.NewReader(raw))
	var body map[string]any
	if !utf8.Valid(raw) || json.Unmarshal(raw, &body) != nil || body == nil {
		return "invalid_json"
	}
	var id [16]byte
	if _, err = rand.Read(id[:]); err != nil {
		return "request_id"
	}
	rid := "req_" + hex.EncodeToString(id[:])
	ip, _, _ := net.SplitHostPort(r.RemoteAddr)
	frame, err := json.Marshal(map[string]any{
		"epoch": g.cfg.Epoch, "request_id": rid, "route": r.URL.Path, "method": r.Method,
		"ts_ms": start.UnixMilli(), "client_ip": ip, "headers": headers, "body": body,
	})
	if err != nil || len(frame) > maxFrame {
		return "frame_limit"
	}
	ctx, stop := context.WithTimeout(r.Context(), 5*time.Minute)
	defer stop()
	var p nativePlan
	if err = g.rpc(ctx, "prepare", frame, &p); err == nil {
		switch p.Decision {
		case "delegate":
			return "python_delegate"
		case "reject":
			if p.Status >= 400 && p.Status <= 599 && len(p.Body) > 0 {
				g.hit("rejected", key)
				w.Header().Set("Content-Type", "application/json; charset=utf-8")
				for k, v := range p.Headers {
					w.Header().Set(k, v)
				}
				cleanHeaders(w.Header())
				w.Header().Del("Authorization")
				w.WriteHeader(p.Status)
				w.Write(p.Body)
				return ""
			}
		case "native":
			if p.LeaseID != "" && p.AttemptID != "" && p.RouteKind == key && (p.RequestID == "" || p.RequestID == rid) {
				g.hit("native", key)
				g.runNative(w, r, rid, p, start)
				return ""
			}
		}
	}
	// prepare may already have reserved a slot, even when the ACK was lost.
	if err != nil || p.Decision == "native" {
		g.cancelLease(rid, p, "prepare_aborted")
	}
	g.hit("rejected", key)
	nativeError(w, key, 503, false, "gateway unavailable")
	return ""
}

func nativeError(w streamWriter, key string, status int, started bool, message string) {
	detail := map[string]any{"message": message, "type": "server_error", "code": status}
	envelope := map[string]any{"error": detail}
	prefix := "data: "
	if key == "messages" {
		envelope["type"] = "error"
		envelope["error"] = map[string]any{"message": message, "type": "api_error"}
		prefix = "event: error\ndata: "
	} else if started && key == "responses" {
		envelope = map[string]any{"type": "error", "message": message, "code": "server_error", "param": nil}
		prefix = "event: error\ndata: "
	} else if started {
		detail["type"] = "upstream_error"
		detail["param"] = nil
		detail["code"] = "upstream_stream_error"
	}
	data, _ := json.Marshal(envelope)
	if started {
		w.Write([]byte(prefix + string(data) + "\n\n"))
	} else {
		w.Header().Set("Content-Type", "application/json; charset=utf-8")
		w.WriteHeader(status)
		w.Write(data)
	}
}

type proxyContextKey struct{}

func withUpstreamProxy(ctx context.Context, raw string) (context.Context, bool) {
	if raw == "" {
		// A direct hop must not inherit a proxy from a parent request.
		if u, _ := ctx.Value(proxyContextKey{}).(*url.URL); u != nil {
			ctx = context.WithValue(ctx, proxyContextKey{}, (*url.URL)(nil))
		}
		return ctx, true
	}
	proxy, err := url.Parse(raw)
	if err != nil || proxy.Hostname() == "" || proxy.RawQuery != "" || proxy.ForceQuery || proxy.Fragment != "" || proxy.Path != "" && proxy.Path != "/" || proxy.Port() == "0" {
		return ctx, false
	}
	switch proxy.Scheme {
	case "http", "https", "socks5", "socks5h":
		return context.WithValue(ctx, proxyContextKey{}, proxy), true
	default:
		return ctx, false
	}
}

// upstreamDialError is only returned before the transport obtains a socket.
// A failed write, lost response or missing usage must still block replay.
type upstreamDialError struct{ error }

func (e *upstreamDialError) Unwrap() error { return e.error }

type dialFunc func(context.Context, string, string) (net.Conn, error)

func dialUpstream(dial dialFunc) dialFunc {
	return func(ctx context.Context, network, addr string) (net.Conn, error) {
		conn, err := dial(ctx, network, addr)
		if err == nil {
			return conn, nil
		}
		// WSAECONNREFUSED is distinct from Go's synthetic Windows ECONNREFUSED.
		refused := errors.Is(err, syscall.ECONNREFUSED) || (runtime.GOOS == "windows" && errors.Is(err, syscall.Errno(10061)))
		if refused && ctx.Err() == nil {
			// A short burst can fill the listener's accept queue. Only redial TCP,
			// never replay a POST or retry a TLS, proxy handshake or read error.
			select {
			case <-ctx.Done():
				return nil, ctx.Err()
			case <-time.After(50 * time.Millisecond):
			}
			conn, err = dial(ctx, network, addr)
			if err == nil {
				return conn, nil
			}
		}
		return nil, &upstreamDialError{err}
	}
}

const (
	accountTransportPoolMax    = 256
	accountMaxIdleConns        = 16
	accountMaxIdleConnsPerHost = 6
)

type accountTransportEntry struct {
	uid        string
	base       *http.Transport
	singleConn bool
	tr         *http.Transport
}

type accountTransportPool struct {
	mu      sync.Mutex
	max     int
	entries map[string]*list.Element
	order   *list.List
}

func newAccountTransportPool(maxEntries int) *accountTransportPool {
	if maxEntries <= 0 {
		maxEntries = accountTransportPoolMax
	}
	return &accountTransportPool{
		max:     maxEntries,
		entries: make(map[string]*list.Element),
		order:   list.New(),
	}
}

func (p *accountTransportPool) get(uid string, base *http.Transport) *http.Transport {
	return p.getWithMode(uid, base, false)
}

func (p *accountTransportPool) getWithMode(uid string, base *http.Transport, singleConn bool) *http.Transport {
	p.mu.Lock()
	var evicted []*http.Transport
	if elem, ok := p.entries[uid]; ok {
		entry := elem.Value.(*accountTransportEntry)
		if entry.base == base && entry.singleConn == singleConn {
			p.order.MoveToFront(elem)
			tr := entry.tr
			p.mu.Unlock()
			return tr
		}
		// Base transport or connection mode changed: retire stale clone.
		evicted = append(evicted, entry.tr)
		p.order.Remove(elem)
		delete(p.entries, uid)
	}
	tr := base.Clone()
	if singleConn {
		tr.MaxConnsPerHost = 1
		tr.MaxIdleConns = 1
		tr.MaxIdleConnsPerHost = 1
	} else {
		tr.MaxConnsPerHost = 0
		tr.MaxIdleConns = accountMaxIdleConns
		tr.MaxIdleConnsPerHost = accountMaxIdleConnsPerHost
	}
	elem := p.order.PushFront(&accountTransportEntry{uid: uid, base: base, singleConn: singleConn, tr: tr})
	p.entries[uid] = elem
	limit := p.max
	if limit <= 0 {
		limit = accountTransportPoolMax
	}
	for p.order.Len() > limit {
		back := p.order.Back()
		if back == nil {
			break
		}
		old := back.Value.(*accountTransportEntry)
		p.order.Remove(back)
		delete(p.entries, old.uid)
		evicted = append(evicted, old.tr)
	}
	p.mu.Unlock()
	for _, old := range evicted {
		old.CloseIdleConnections()
	}
	return tr
}

func (p *accountTransportPool) drop(uid string) {
	if p == nil || uid == "" {
		return
	}
	p.mu.Lock()
	elem, ok := p.entries[uid]
	var tr *http.Transport
	if ok {
		tr = elem.Value.(*accountTransportEntry).tr
		p.order.Remove(elem)
		delete(p.entries, uid)
	}
	p.mu.Unlock()
	if tr != nil {
		tr.CloseIdleConnections()
	}
}

func (p *accountTransportPool) closeIdle() {
	if p == nil {
		return
	}
	p.mu.Lock()
	trs := make([]*http.Transport, 0, len(p.entries))
	for _, elem := range p.entries {
		trs = append(trs, elem.Value.(*accountTransportEntry).tr)
	}
	p.mu.Unlock()
	for _, tr := range trs {
		tr.CloseIdleConnections()
	}
}

func (g *gateway) upstreamFor(uid string) *http.Transport {
	return g.upstreamForMode(uid, false)
}

func (g *gateway) upstreamForRealm(uid, realm string) *http.Transport {
	singleConn := false
	if g != nil && g.deep != nil {
		if p := g.deep.policy.Load(); p != nil {
			singleConn = p.SlowMode.SingleConnectionFor(realm)
		}
	}
	return g.upstreamForMode(uid, singleConn)
}

func (g *gateway) upstreamForMode(uid string, singleConn bool) *http.Transport {
	if g == nil || g.upstream == nil {
		return nil
	}
	uid = strings.TrimSpace(uid)
	if uid == "" {
		return g.upstream
	}
	g.mu.Lock()
	pool := g.accountPools
	if pool == nil {
		pool = newAccountTransportPool(accountTransportPoolMax)
		g.accountPools = pool
	}
	base := g.upstream
	g.mu.Unlock()
	return pool.getWithMode(uid, base, singleConn)
}

func (g *gateway) dropAccountIdle(uid string) {
	if g == nil {
		return
	}
	uid = strings.TrimSpace(uid)
	if uid == "" {
		return
	}
	g.mu.Lock()
	pool := g.accountPools
	g.mu.Unlock()
	if pool != nil {
		pool.drop(uid)
	}
}

func (g *gateway) closeUpstreamIdle() {
	if g == nil {
		return
	}
	g.mu.Lock()
	base := g.upstream
	pool := g.accountPools
	g.mu.Unlock()
	if pool != nil {
		pool.closeIdle()
	}
	if base != nil {
		base.CloseIdleConnections()
	}
}

func newUpstreamTransport() *http.Transport {
	return &http.Transport{
		// Direct, CONNECT and SOCKS pools already include the target.
		// Go omits it for plain HTTP through a forward proxy. Scope that
		// connection key by origin too, using a local-only URL fragment.
		// Neither the proxy request nor its credentials include fragments.
		Proxy: func(r *http.Request) (*url.URL, error) {
			u, _ := r.Context().Value(proxyContextKey{}).(*url.URL)
			if u != nil && r.URL.Scheme == "http" && (u.Scheme == "http" || u.Scheme == "https") {
				scoped := *u
				scoped.Fragment = strings.ToLower(r.URL.Host)
				return &scoped, nil
			}
			return u, nil
		},
		DialContext:         dialUpstream((&net.Dialer{Timeout: 30 * time.Second, KeepAlive: 30 * time.Second}).DialContext),
		TLSHandshakeTimeout: 15 * time.Second, MaxIdleConns: 256, MaxIdleConnsPerHost: 64, IdleConnTimeout: 90 * time.Second,
		MaxResponseHeaderBytes: 1 << 20,
	}
}

func upstreamRetryAfter(value string, now time.Time) time.Duration {
	value = strings.TrimSpace(value)
	if seconds, err := strconv.ParseUint(value, 10, 64); err == nil {
		return time.Duration(min(seconds, 86400)) * time.Second
	}
	if until, err := http.ParseTime(value); err == nil && until.After(now) {
		return min(until.Sub(now), 24*time.Hour)
	}
	return 0
}

func budget(ms int, fallback time.Duration) time.Duration {
	if ms <= 0 || ms > 86400000 {
		return fallback
	}
	return time.Duration(ms) * time.Millisecond
}

var (
	errHeader = errors.New("header_timeout")
	errIdle   = errors.New("idle_timeout")
	errBody   = errors.New("body_timeout")
	errLease  = errors.New("lease_expired")
	errClient = errors.New("client_aborted")
)

// Block on the downstream write before reading more. Time spent writing to
// a slow client is covered by streamWriter, not by the upstream idle timer.
type idleReader struct {
	src    io.Reader
	idle   time.Duration
	cancel context.CancelCauseFunc
}

func (r idleReader) Read(b []byte) (int, error) {
	timer := time.AfterFunc(r.idle, func() { r.cancel(errIdle) })
	n, err := r.src.Read(b)
	timer.Stop()
	return n, err
}

type attemptResult struct {
	safeRetry       bool
	channelRejected bool
	errCode         int64
	errDetail       string
	resetAt         int64
	retryAfter      int
	nativeResult
	status int
	kind   string
}

// Only log fixed labels and numbers. Transport errors and upstream messages
// can contain credentials, proxy addresses or echoed request data.
func upstreamFailureReason(err error, kind string) string {
	var dns *net.DNSError
	var cert *tls.CertificateVerificationError
	var timeout net.Error
	switch {
	case errors.As(err, &dns):
		return "dns"
	case errors.As(err, &cert):
		return "tls_certificate"
	case errors.As(err, &timeout) && timeout.Timeout():
		return "timeout"
	case errors.Is(err, io.ErrUnexpectedEOF), errors.Is(err, io.EOF):
		return "eof"
	default:
		return kind
	}
}

func upstreamFailureCode(detail []byte) int64 {
	var envelope struct {
		Code  json.RawMessage `json:"code"`
		Error json.RawMessage `json:"error"`
		Data  json.RawMessage `json:"data"`
	}
	if json.Unmarshal(detail, &envelope) != nil {
		return 0
	}
	var nested struct {
		Code json.RawMessage `json:"code"`
		Data json.RawMessage `json:"data"`
	}
	_ = json.Unmarshal(envelope.Error, &nested)
	var nestedData struct {
		Code json.RawMessage `json:"code"`
	}
	_ = json.Unmarshal(nested.Data, &nestedData)
	var topData struct {
		Code json.RawMessage `json:"code"`
	}
	_ = json.Unmarshal(envelope.Data, &topData)
	for _, raw := range []json.RawMessage{envelope.Code, nested.Code, nestedData.Code, topData.Code} {
		if len(raw) == 0 {
			continue
		}
		var n json.Number
		if json.Unmarshal(raw, &n) == nil {
			if v, err := n.Int64(); err == nil && v != 0 {
				return v
			}
		}
		var s string
		if json.Unmarshal(raw, &s) == nil {
			if v, err := strconv.ParseInt(strings.TrimSpace(s), 10, 64); err == nil && v != 0 {
				return v
			}
		}
	}
	return 0
}

var upstreamResetPattern = regexp.MustCompile(`(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})\s*UTC([+-]\d{1,2})(?::?(\d{2}))?`)

func upstreamCapReset(detail []byte) (time.Time, bool) {
	match := upstreamResetPattern.FindSubmatch(detail)
	if len(match) == 4 {
		hour, err := strconv.Atoi(string(match[2]))
		if err == nil {
			minute := 0
			if len(match[3]) > 0 {
				minute, err = strconv.Atoi(string(match[3]))
				if err != nil || minute > 59 {
					goto jsonFallback
				}
			}
			offset := hour * 3600
			if hour < 0 {
				offset -= minute * 60
			} else {
				offset += minute * 60
			}
			stamp := strings.ReplaceAll(string(match[1]), "T", " ")
			if parsed, err := time.ParseInLocation("2006-01-02 15:04:05", stamp, time.FixedZone("upstream", offset)); err == nil {
				return parsed.UTC(), true
			}
		}
	}
jsonFallback:
	start := bytes.IndexByte(detail, '{')
	end := bytes.LastIndexByte(detail, '}')
	if start >= 0 && end > start {
		var obj map[string]any
		if json.Unmarshal(detail[start:end+1], &obj) == nil && obj != nil {
			cands := []any{obj["resetAt"], obj["reset_at"]}
			if extra, ok := obj["extra"].(map[string]any); ok {
				cands = append(cands, extra["resetAt"], extra["reset_at"])
			}
			for _, cand := range cands {
				if sec, ok := parseResetEpochAny(cand); ok {
					return time.Unix(sec, 0).UTC(), true
				}
			}
		}
	}
	return time.Time{}, false
}

func parseResetEpochAny(v any) (int64, bool) {
	var f float64
	switch t := v.(type) {
	case float64:
		f = t
	case int64:
		f = float64(t)
	case json.Number:
		var err error
		f, err = t.Float64()
		if err != nil {
			return 0, false
		}
	default:
		return 0, false
	}
	if f > 1e11 {
		f /= 1000.0
	}
	if f <= 0 || f > 4102444800 {
		return 0, false
	}
	return int64(f), true
}

func persistUpstreamModelCap(store *ledger.Store, account, realm, model, upstreamModel string, at, reset time.Time, bestEffort bool) error {
	if store == nil || account == "" || model == "" || reset.IsZero() || !reset.After(at) || reset.After(at.Add(7*24*time.Hour)) {
		return errors.New("invalid upstream model cap")
	}
	event := map[string]any{"at": float64(at.UnixMilli()) / 1000, "account": account, "model": model, "realm": realm, "reset": float64(reset.UnixMilli()) / 1000, "sample": 0}
	if upstreamModel != "" && upstreamModel != model {
		event["upstream_model"] = upstreamModel
	}
	raw, err := json.Marshal(event)
	if err != nil {
		return err
	}
	raw = append(raw, '\n')
	if bestEffort {
		return store.AppendAuxiliaryBestEffort("limit-events.jsonl", raw)
	}
	return store.AppendAuxiliary("limit-events.jsonl", raw)
}

func (g *gateway) attempt(parent context.Context, p nativePlan, emit func([]byte) error) (out attemptResult) {
	u := p.Upstream
	started := time.Now()
	var err error
	var httpStatus int
	var code int64
	defer func() {
		if out.kind == "" || parent.Err() != nil {
			return
		}
		log.Printf("Go WorkBuddy upstream kind=%s reason=%s upstream_http=%d status=%d code=%d proxy=%t elapsed_ms=%d",
			out.kind, upstreamFailureReason(err, out.kind), httpStatus, out.status, code, u.Proxy != "", time.Since(started).Milliseconds())
	}()
	bad := attemptResult{status: 502, kind: "invalid_plan"}
	if len(u.Body) == 0 || (u.Encoding != "" && u.Encoding != "identity" && u.Encoding != "gzip") {
		return bad
	}
	ctx, cancel := context.WithCancelCause(parent)
	defer cancel(nil)
	ctx, ok := withUpstreamProxy(ctx, u.Proxy)
	if !ok {
		return bad
	}
	req, err := http.NewRequestWithContext(ctx, "POST", u.URL, bytes.NewReader(u.Body))
	if err != nil || req.URL.Hostname() == "" || req.URL.User != nil || (req.URL.Scheme != "http" && req.URL.Scheme != "https") {
		return bad
	}
	// A non-rewindable POST cannot be transparently replayed on a stale
	// pooled connection. RoundTrip also never follows a redirect.
	req.GetBody = nil
	for k, v := range u.Headers {
		req.Header.Set(k, v)
	}
	cleanHeaders(req.Header)
	if u.Encoding == "gzip" {
		// Python has already encoded and compressed the exact upstream bytes.
		req.Header.Set("Content-Encoding", "gzip")
	}
	req.Header.Del("Idempotency-Key")
	req.Header.Del("X-Idempotency-Key")
	req.Header.Del("Accept-Encoding")
	if ctx.Err() != nil {
		return attemptResult{status: 503, kind: "cancelled"}
	}
	g.mu.Lock()
	g.attempts++
	g.mu.Unlock()
	timer := time.AfterFunc(budget(u.HeaderMS, defaultHeaderTimeoutSeconds*time.Second), func() { cancel(errHeader) })
	started = time.Now()
	res, err := g.upstreamForRealm(u.AccountUID, p.Realm).RoundTrip(g.trace(req))
	timer.Stop()
	if err != nil && u.AccountUID != "" {
		g.dropAccountIdle(u.AccountUID)
	}
	var retryAfterSec int
	if err == nil {
		switch res.StatusCode {
		case http.StatusOK:
			if g.deep != nil && g.deep.pool != nil && u.AccountUID != "" {
				g.deep.pool.ObserveHeaders(u.AccountUID, time.Since(started))
			}
		case http.StatusTooManyRequests:
			if delay := upstreamRetryAfter(res.Header.Get("Retry-After"), time.Now()); delay > 0 {
				retryAfterSec = int(delay.Seconds())
				if g.deep != nil && g.deep.pool != nil && u.AccountUID != "" {
					logical := p.LogicalModel
					if logical == "" {
						logical = p.Model
					}
					if policy := g.deep.policy.Load(); policy != nil && p.EchoModel != "" {
						requested := p.EchoModel
						if mapped := policy.Aliases[strings.ToLower(requested)]; mapped != "" {
							requested = mapped
						}
						if policy.IntlModels[strings.ToLower(requested)] == p.Model {
							logical = requested
						}
					}
					g.deep.pool.RetryAfter(u.AccountUID, logical, delay)
				}
			}
		}
	}
	out = attemptResult{status: 502, kind: "transport_error", retryAfter: retryAfterSec}
	var dialErr *upstreamDialError
	if errors.As(err, &dialErr) {
		out.kind = "dial_error"
		return out
	}
	if err == nil {
		defer res.Body.Close()
		httpStatus = res.StatusCode
		if res.StatusCode != 200 {
			// Small error responses (including 429) can return the socket
			// to the pool. Bound both the diagnostic read and its duration.
			var detail []byte
			if res.ContentLength != 0 && (res.ContentLength <= 16384 || res.ContentLength == -1) {
				stop := time.AfterFunc(250*time.Millisecond, func() { cancel(errBody) })
				var readErr error
				detail, readErr = io.ReadAll(io.LimitReader(res.Body, 16385))
				if readErr == nil && len(detail) <= 16384 {
					var envelope map[string]json.RawMessage
					if json.Unmarshal(detail, &envelope) == nil && envelope != nil {
						out.safeRetry = envelope["usage"] == nil && envelope["choices"] == nil && envelope["output"] == nil && envelope["content"] == nil && (envelope["message"] != nil || envelope["error"] != nil)
					} else if res.StatusCode >= 500 && res.StatusCode <= 599 {
						// Non-JSON 5xx (e.g. CDN/WAF HTML 502/503/504) with no completion payload
						// is safe to fail over when nothing has been emitted to the client yet.
						lower := bytes.ToLower(detail)
						out.safeRetry = !bytes.Contains(lower, []byte(`"usage"`)) && !bytes.Contains(lower, []byte(`"choices"`)) && !bytes.Contains(lower, []byte(`"output"`))
					}
				}
				stop.Stop()
			} else if res.ContentLength == 0 && res.StatusCode >= 500 && res.StatusCode <= 599 {
				out.safeRetry = true
			}
			if len(detail) > 0 {
				limit := len(detail)
				if limit > 2000 {
					limit = 2000
					for limit > 0 && !utf8.RuneStart(detail[limit]) {
						limit--
					}
				}
				out.errDetail = string(detail[:limit])
			}
			if len(detail) <= 16384 && (strings.Contains(strings.ToLower(res.Header.Get("Content-Type")), "json") || bytes.HasPrefix(bytes.TrimSpace(detail), []byte("{"))) {
				code = upstreamFailureCode(detail)
			}
			if res.StatusCode == http.StatusBadRequest || res.StatusCode == http.StatusForbidden {
				out.channelRejected = isChannelRejection(res.StatusCode, detail)
			}
			if res.StatusCode == http.StatusTooManyRequests {
				if reset, ok := upstreamCapReset(detail); ok {
					out.resetAt = reset.Unix()
					if code == 6004 && g.deep != nil {
						logicalModel := p.LogicalModel
						if logicalModel == "" {
							logicalModel = p.Model
						}
						g.deep.recordUpstreamModelCap(u.AccountUID, p.Realm, logicalModel, p.Model, started, reset)
					}
				}
			}
			out.kind = "unexpected_status"
			if res.StatusCode >= 400 && res.StatusCode <= 599 {
				out.kind = "http_error"
				out.status = res.StatusCode
				out.errCode = code
			}
			return out
		}
		if !p.Stream {
			bodyTimer := time.AfterFunc(budget(u.BodyMS, defaultBodyTimeoutSeconds*time.Second), func() { cancel(errBody) })
			defer bodyTimer.Stop()
		}
		src := idleReader{res.Body, budget(u.IdleMS, defaultIdleTimeoutSeconds*time.Second), cancel}
		out.nativeResult, err = translateNative(p, src, emit)
		out.kind = "stream_error"
		if err == nil && ctx.Err() == nil {
			out.status = 200
			out.kind = ""
			return out
		}
	}
	switch cause := context.Cause(ctx); cause {
	case errHeader, errIdle, errBody:
		out.kind = cause.Error()
		out.status = 504
	case errLease:
		out.kind = errLease.Error()
		out.status = 503
	}
	return out
}

func (g *gateway) identity(id string, p nativePlan) map[string]any {
	return map[string]any{"epoch": g.cfg.Epoch, "request_id": id, "lease_id": p.LeaseID, "attempt_id": p.AttemptID}
}

func (g *gateway) cancelLease(id string, p nativePlan, reason string) {
	msg := g.identity(id, p)
	msg["reason"] = reason
	ctx, stop := context.WithTimeout(context.Background(), time.Second)
	defer stop()
	g.post(ctx, "cancel", msg, new(map[string]any))
}

func (g *gateway) renew(ctx context.Context, cancel context.CancelCauseFunc, id string, p nativePlan) {
	ttl := budget(p.LeaseTTLMS, 45*time.Second)
	interval := min(10*time.Second, ttl/3)
	tick := time.NewTicker(interval)
	defer tick.Stop()
	msg := g.identity(id, p)
	for seq := 1; ; seq++ {
		select {
		case <-ctx.Done():
			return
		case <-tick.C:
			msg["seq"] = seq
			var ack struct{ OK bool }
			call, stop := context.WithTimeout(ctx, interval)
			err := g.post(call, "renew", msg, &ack)
			stop()
			if ctx.Err() != nil {
				return
			}
			if err != nil || !ack.OK {
				cancel(errLease)
				return
			}
		}
	}
}

func (g *gateway) retry(ctx context.Context, id string, p nativePlan, out attemptResult, stage int) (nativePlan, bool) {
	msg := g.identity(id, p)
	msg["stage"] = stage
	msg["first_chunk_emitted"], msg["first_content_emitted"] = false, false
	msg["error_kind"], msg["detail"] = out.kind, out.kind
	msg["http_status"] = 0
	if out.kind == "http_error" {
		msg["http_status"] = out.status
	}
	if out.errCode != 0 {
		msg["error_code"] = out.errCode
	}
	if out.resetAt > 0 {
		msg["reset_at"] = out.resetAt
	}
	if out.retryAfter > 0 {
		msg["retry_after"] = out.retryAfter
	}
	if out.kind == "http_error" && out.status >= 500 {
		msg["safe_retry"] = out.safeRetry
	}
	if out.channelRejected {
		msg["channel_rejected"] = true
	}
	if out.errDetail != "" {
		msg["error_detail"] = out.errDetail
	}
	// A retry may contain only a new attempt and its complete upstream plan.
	next := p
	next.Decision = ""
	next.AttemptID = ""
	next.Upstream = upstreamPlan{}
	err := g.post(ctx, "retry_decision", msg, &next)
	return next, err == nil && next.Decision == "native" && (next.RequestID == "" || next.RequestID == id) &&
		next.AttemptID != "" && next.LeaseID == p.LeaseID &&
		next.RouteKind == p.RouteKind && next.Stream == p.Stream && ctx.Err() == nil
}

func (g *gateway) finish(msg map[string]any) (ok bool) {
	data, err := json.Marshal(msg)
	if err != nil {
		return false
	}
	g.mu.Lock()
	g.pending++
	g.mu.Unlock()
	defer func() {
		g.mu.Lock()
		g.pending--
		if !ok {
			g.unacked++
		}
		g.mu.Unlock()
	}()
	// The client may be gone. Freeze all fields, including timing, before
	// retrying a lost ACK. Never re-enter prepare or upstream from here.
	ctx, stop := context.WithTimeout(context.Background(), 4*time.Second)
	defer stop()
	for i := 0; i < 3; i++ {
		var ack struct {
			Status string
			ID     string `json:"gateway_event_id"`
		}
		call, end := context.WithTimeout(ctx, 1500*time.Millisecond)
		err = g.rpc(call, "finish", data, &ack)
		end()
		if err == nil {
			return (ack.Status == "committed" || ack.Status == "already_committed") && (ack.ID == "" || ack.ID == msg["gateway_event_id"])
		}
		if errors.Is(err, errIPCRejected) || i == 2 {
			return false
		}
		select {
		case <-ctx.Done():
			return false
		case <-time.After(time.Duration(i+1) * 25 * time.Millisecond):
		}
	}
	return false
}

// A role, message_start, response.created or empty delta opens the
// stream (and forbids replay), but does not count toward TTFT.
func contentFrame(frame []byte) bool {
	_, payload, found := bytes.Cut(frame, []byte("data:"))
	if !found {
		return false
	}
	var v struct {
		Type    string
		Delta   json.RawMessage
		Choices []struct {
			Delta struct {
				Content   string
				Reasoning string         `json:"reasoning_content"`
				Calls     []any          `json:"tool_calls"`
				Function  map[string]any `json:"function_call"`
			}
		}
		Item  struct{ Type string }
		Block struct{ Type string } `json:"content_block"`
	}
	if json.Unmarshal(payload, &v) != nil {
		return false
	}
	for _, c := range v.Choices {
		d := c.Delta
		if d.Content != "" || d.Reasoning != "" || len(d.Calls) > 0 || len(d.Function) > 0 {
			return true
		}
	}
	return v.Type == "content_block_delta" || v.Block.Type == "tool_use" ||
		(strings.HasSuffix(v.Type, ".delta") && len(v.Delta) > 2) ||
		v.Item.Type == "function_call" || v.Item.Type == "custom_tool_call"
}

func (g *gateway) runNative(w streamWriter, r *http.Request, id string, p nativePlan, start time.Time) {
	ctx, cancel := context.WithCancelCause(r.Context())
	defer cancel(nil)
	started := false
	first := time.Duration(0)
	emit := func(data []byte) error {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		if first == 0 && contentFrame(data) {
			first = time.Since(start)
		}
		if !started {
			started = true
			w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
			w.Header().Set("Cache-Control", "no-cache")
			w.Header().Set("X-Accel-Buffering", "no")
		}
		_, err := w.Write(data)
		if err == nil {
			err = w.FlushError()
		}
		if err != nil {
			cancel(errClient)
		}
		return err
	}
	seen := map[string]bool{p.AttemptID: true}
	var out attemptResult
	for stage := 1; ; stage++ {
		lease, stop := context.WithCancel(ctx)
		done := make(chan struct{})
		go func(plan nativePlan) {
			defer close(done)
			g.renew(lease, cancel, id, plan)
		}(p)
		out = g.attempt(ctx, p, emit)
		if context.Cause(ctx) == errClient {
			g.transportError("client_write")
		} else if r.Context().Err() != nil {
			g.transportError("native_cancelled")
		} else if out.kind != "" {
			g.transportError("native_" + out.kind)
		}
		stop()
		<-done
		if out.kind == "" || out.kind == "invalid_plan" || out.kind == "unexpected_status" ||
			started || ctx.Err() != nil || stage > 2 || len(out.Usage) > 0 {
			break
		}
		if out.kind == "http_error" && (out.status == 400 || out.status == 403 || (out.status >= 500 && !out.safeRetry)) {
			break
		}
		next, ok := g.retry(ctx, id, p, out, stage)
		if !ok || seen[next.AttemptID] {
			break
		}
		seen[next.AttemptID] = true
		p = next
	}

	elapsed := time.Since(start)
	outcome := "completed"
	disconnected := r.Context().Err() != nil || context.Cause(ctx) == errClient
	switch {
	case disconnected:
		outcome, out.status, out.kind = "client_aborted", 499, "client_aborted"
	case context.Cause(ctx) == errLease:
		outcome, out.status, out.kind = "unresolved", 503, "lease_expired"
	case out.kind == "http_error" || out.kind == "invalid_plan" || out.kind == "dial_error" ||
		out.kind == "header_timeout" || out.kind == "transport_error":
		outcome = "failed"
	case out.kind != "" && len(out.Usage) > 0:
		outcome = "upstream_aborted"
	case out.kind != "":
		outcome = "unresolved"
	}
	msg := g.identity(id, p)
	msg["sub_seq"], msg["gateway_event_id"] = 0, id+":0"
	msg["outcome"], msg["status"], msg["error_message"] = outcome, out.status, out.kind
	msg["auto_retry"], msg["stream"] = len(seen) > 1, p.Stream
	msg["elapsed_ms"], msg["usage"] = elapsed.Milliseconds(), out.Usage
	if out.kind != "" {
		if out.errCode != 0 {
			msg["error_code"] = out.errCode
		}
		if out.resetAt > 0 {
			msg["reset_at"] = out.resetAt
		}
		if out.retryAfter > 0 {
			msg["retry_after"] = out.retryAfter
		}
		if out.errDetail != "" {
			msg["error_detail"] = out.errDetail
		}
	}
	if first > 0 {
		msg["ttft_ms"], msg["gen_ms"] = first.Milliseconds(), (elapsed - first).Milliseconds()
	}
	committed := g.finish(msg)
	if disconnected {
		g.cancelLease(id, p, "client_aborted")
		return
	}
	if !committed {
		nativeError(w, p.RouteKind, 503, started, "gateway settlement unavailable")
		return
	}
	if out.kind != "" {
		nativeError(w, p.RouteKind, out.status, started, "upstream request failed")
		return
	}
	if !started {
		w.Header().Set("Content-Type", out.ContentType)
	}
	w.Write(out.Final)
}
