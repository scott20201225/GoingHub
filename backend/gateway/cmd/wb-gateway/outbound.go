package main

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"io"
	"net/http"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

const (
	planHeader           = "X-WB-Plan"
	transportErrorHeader = "X-WB-Transport-Error"
	maxPlanHeader        = 256 << 10
)

type outboundPlan struct {
	URL       string            `json:"url"`
	Method    string            `json:"method"`
	Headers   map[string]string `json:"headers"`
	Proxy     string            `json:"proxy"`
	TimeoutMS int               `json:"timeout_ms"`
	Kind      string            `json:"kind"`
}

// Start with a fresh request. Nothing from the authenticated admin envelope
// (including its credentials, cookies and framing) belongs on the wire.
func (g *gateway) outboundRequest(ctx context.Context, r *http.Request) (*http.Request, time.Duration) {
	values := r.Header.Values(planHeader)
	if len(values) != 1 || len(values[0]) > maxPlanHeader {
		return nil, 0
	}
	raw, err := base64.StdEncoding.Strict().DecodeString(values[0])
	var p outboundPlan
	if err != nil || !utf8.Valid(raw) || json.Unmarshal(raw, &p) != nil || p.Method == "" || p.TimeoutMS < 0 || p.TimeoutMS > 86400000 {
		return nil, 0
	}
	if strings.Contains(p.URL, g.cfg.Token) || strings.Contains(p.Proxy, g.cfg.Token) {
		return nil, 0
	}
	ctx, ok := withUpstreamProxy(ctx, p.Proxy)
	if !ok {
		return nil, 0
	}
	req, err := http.NewRequestWithContext(ctx, p.Method, p.URL, nil)
	if err != nil || req.URL.Hostname() == "" || req.URL.User != nil || (req.URL.Scheme != "http" && req.URL.Scheme != "https") || strings.EqualFold(req.Method, "CONNECT") {
		return nil, 0
	}
	for k, v := range p.Headers {
		if strings.ContainsAny(k+v, "\r\n\x00") {
			return nil, 0
		}
		req.Header.Set(k, v)
	}
	host := req.Header.Get("Host")
	cleanHeaders(req.Header)
	if host != "" {
		req.Host = host
	}
	// Do not automatically inflate compressed media or change signed bodies.
	if req.Header.Get("Accept-Encoding") == "" {
		req.Header.Set("Accept-Encoding", "identity")
	}
	if req.Header.Get("User-Agent") == "" {
		req.Header.Set("User-Agent", "")
	}
	if strings.Contains(req.Host, g.cfg.Token) {
		return nil, 0
	}
	for k, v := range req.Header {
		if strings.Contains(k, g.cfg.Token) || strings.Contains(v[0], g.cfg.Token) {
			return nil, 0
		}
	}
	// Transport can replay requests with a nil body on a stale pooled socket.
	// A non-rewindable body also protects GET/HEAD and idempotency-key requests.
	switch {
	case r.ContentLength != 0, req.Method == "GET", req.Method == "HEAD", req.Method == "OPTIONS", req.Method == "TRACE",
		req.Header.Values("Idempotency-Key") != nil, req.Header.Values("X-Idempotency-Key") != nil:
		req.Body = io.NopCloser(r.Body)
		req.ContentLength = r.ContentLength
	}
	return req, budget(p.TimeoutMS, 180*time.Second)
}

func (g *gateway) outbound(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithCancelCause(r.Context())
	defer cancel(nil)
	req, timeout := g.outboundRequest(ctx, r)
	if req == nil {
		http.Error(w, "invalid outbound plan", http.StatusBadRequest)
		return
	}

	g.mu.Lock()
	if g.draining {
		g.mu.Unlock()
		w.Header().Set(transportErrorHeader, "1")
		http.Error(w, "gateway draining", http.StatusServiceUnavailable)
		return
	}
	g.outboundActive++
	g.outboundCalls++
	g.mu.Unlock()
	success := false
	defer func() {
		g.mu.Lock()
		g.outboundActive--
		if !success {
			g.outboundErrors++
		}
		g.mu.Unlock()
	}()

	// Admin's normal five-second deadline is for small control operations.
	// Bound uploads and header waits, then use sliding body and write deadlines.
	rc := http.NewResponseController(w)
	if r.ContentLength != 0 {
		rc.SetReadDeadline(time.Now().Add(timeout))
	}
	rc.SetWriteDeadline(time.Time{})
	timer := time.AfterFunc(timeout, func() { cancel(errHeader) })
	res, err := g.upstream.RoundTrip(g.trace(req))
	timer.Stop()
	rc.SetReadDeadline(time.Time{})
	if err != nil || res.StatusCode == http.StatusSwitchingProtocols {
		if res != nil {
			res.Body.Close()
		}
		w.Header().Set(transportErrorHeader, "1")
		http.Error(w, "upstream transport failed", http.StatusBadGateway)
		return
	}
	defer res.Body.Close()
	cleanHeaders(res.Header)
	for k, v := range res.Header {
		w.Header()[k] = v
	}
	// Avoid sniffing a MIME type when the origin omitted it. HEAD is tunneled
	// through POST, so the outer HTTP response must not promise a body.
	if _, ok := w.Header()["Content-Type"]; !ok {
		w.Header()["Content-Type"] = nil
	}
	if req.Method == "HEAD" {
		w.Header().Set("Content-Length", "0")
	} else if res.ContentLength >= 0 && res.StatusCode != 204 && res.StatusCode != 304 {
		w.Header().Set("Content-Length", strconv.FormatInt(res.ContentLength, 10))
	}
	rc.SetWriteDeadline(time.Now().Add(30 * time.Second))
	w.WriteHeader(res.StatusCode)
	if rc.Flush() != nil {
		return
	}
	src := idleReader{res.Body, timeout, cancel}
	buf := make([]byte, 32<<10)
	for {
		rc.SetWriteDeadline(time.Time{})
		n, readErr := src.Read(buf)
		if n > 0 {
			rc.SetWriteDeadline(time.Now().Add(30 * time.Second))
			if _, err = w.Write(buf[:n]); err != nil || rc.Flush() != nil {
				return
			}
		}
		if readErr == io.EOF {
			success = true
			return
		}
		if readErr != nil {
			// Headers are committed. Abort framing so the caller sees truncation,
			// never a clean EOF, a fabricated payload or an automatic second send.
			panic(http.ErrAbortHandler)
		}
	}
}
