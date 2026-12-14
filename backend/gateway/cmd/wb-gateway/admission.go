package main

import (
	"bytes"
	"context"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptrace"
	"time"
)

// Python serves a thread per connection with a listen backlog of 128.
// Bound compatibility streams independently of lease/settlement RPCs.
const (
	delegateLimit      = 64
	delegateQueueLimit = 128
	delegateWait       = 2 * time.Second
	maxQueuedBody      = 64 << 10
)

type gatewayMetrics struct {
	fresh, reused       uint64
	calls, failures     uint64
	total, max          time.Duration
	fallback, transport map[string]uint64
}

func (g *gateway) trace(r *http.Request) *http.Request {
	trace := &httptrace.ClientTrace{GotConn: func(c httptrace.GotConnInfo) {
		g.mu.Lock()
		if c.Reused {
			g.metrics.reused++
		} else {
			g.metrics.fresh++
		}
		g.mu.Unlock()
	}}
	return r.WithContext(httptrace.WithClientTrace(r.Context(), trace))
}

func (g *gateway) observeRPC(start time.Time, err error) {
	elapsed := time.Since(start)
	g.mu.Lock()
	defer g.mu.Unlock()
	m := &g.metrics
	m.calls++
	m.total += elapsed
	m.max = max(m.max, elapsed)
	if err != nil {
		m.failures++
	}
}

func (g *gateway) transportError(reason string) {
	g.mu.Lock()
	g.metrics.transport[reason]++
	g.mu.Unlock()
}

// Never use the error text, URL, header values or Python-provided free text
// as metric labels. A Python HTTP error response is forwarded unchanged.
func (g *gateway) proxyError(w http.ResponseWriter, r *http.Request, err error) {
	var op *net.OpError
	var timeout net.Error
	status, reason := http.StatusBadGateway, "delegate_io"
	switch {
	case r.Context().Err() != nil || errors.Is(err, context.Canceled):
		g.transportError("delegate_cancelled")
		return
	case errors.As(err, &op) && op.Op == "dial":
		status, reason = http.StatusServiceUnavailable, "delegate_dial"
	case errors.As(err, &timeout) && timeout.Timeout():
		status, reason = http.StatusGatewayTimeout, "delegate_timeout"
	case errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF):
		reason = "delegate_eof"
	}
	g.transportError(reason)
	http.Error(w, "gateway unavailable", status)
}

// When a small POST is waiting, consume its bounded body so net/http can
// watch the socket for disconnect. Never queue an unbounded upload.
func (g *gateway) admit(w http.ResponseWriter, r *http.Request) string {
	select {
	case g.slots <- struct{}{}:
		return ""
	default:
	}
	g.mu.Lock()
	if g.queued >= g.queueLimit || r.ContentLength < 0 || r.ContentLength > maxQueuedBody {
		g.mu.Unlock()
		return "queue_full"
	}
	g.queued++
	g.inflight--
	g.mu.Unlock()
	defer func() { g.mu.Lock(); g.queued--; g.inflight++; g.mu.Unlock() }()
	deadline := time.Now().Add(g.wait)
	if r.ContentLength > 0 {
		rc := http.NewResponseController(w)
		rc.SetReadDeadline(deadline)
		body, err := io.ReadAll(io.LimitReader(r.Body, r.ContentLength))
		rc.SetReadDeadline(time.Time{})
		if err != nil || int64(len(body)) != r.ContentLength {
			return "queue_read"
		}
		r.Body = io.NopCloser(bytes.NewReader(body))
	}
	if !time.Now().Before(deadline) {
		return "queue_timeout"
	}
	timer := time.NewTimer(time.Until(deadline))
	defer timer.Stop()
	select {
	case <-g.stop:
		return "queue_drain"
	case <-r.Context().Done():
		return "queue_cancelled"
	case <-timer.C:
		return "queue_timeout"
	case g.slots <- struct{}{}:
		if r.Context().Err() != nil {
			<-g.slots
			return "queue_cancelled"
		}
		select {
		case <-g.stop:
			<-g.slots
			return "queue_drain"
		default:
			return ""
		}
	}
}

func (g *gateway) delegate(w http.ResponseWriter, r *http.Request, key, reason string) {
	if failure := g.admit(w, r); failure != "" {
		g.hit("rejected", key)
		g.transportError(failure)
		if r.Context().Err() != nil {
			return
		}
		w.Header().Set("Connection", "close")
		w.Header().Set("Retry-After", "1")
		nativeError(streamWriter{w}, key, 503, false, "gateway busy")
		return
	}
	defer func() { <-g.slots }()
	if r.Context().Err() != nil {
		return
	}
	g.mu.Lock()
	g.hits["delegate"][key]++
	g.metrics.fallback[reason]++
	g.mu.Unlock()
	// ReverseProxy ignores FlushError. Interrupt its upstream read even if
	// the peer stops reading immediately after a single small SSE frame.
	ctx, cancel := context.WithCancelCause(r.Context())
	defer func() {
		if context.Cause(ctx) == errClient {
			g.transportError("client_write")
		}
		cancel(nil)
	}()
	g.proxy.ServeHTTP(proxyWriter{streamWriter{w}, cancel}, g.trace(r.WithContext(ctx)))
}

type proxyWriter struct {
	streamWriter
	cancel context.CancelCauseFunc
}

func (w proxyWriter) FlushError() error {
	err := w.streamWriter.FlushError()
	if err != nil {
		w.cancel(errClient)
	}
	return err
}

func (w proxyWriter) Write(data []byte) (int, error) {
	n, err := w.streamWriter.Write(data)
	if err != nil {
		w.cancel(errClient)
	}
	return n, err
}

// After headers, ReverseProxy aborts the downstream response on read failure
// without calling ErrorHandler. Count the failure; never append a new response.
type delegateBody struct {
	io.ReadCloser
	gateway *gateway
	ctx     context.Context
}

func (b delegateBody) Read(data []byte) (int, error) {
	n, err := b.ReadCloser.Read(data)
	if err != nil && err != io.EOF {
		var timeout net.Error
		switch {
		case context.Cause(b.ctx) == errClient: // counted by proxyWriter
		case b.ctx.Err() != nil:
			b.gateway.transportError("delegate_cancelled")
		case errors.Is(err, io.ErrUnexpectedEOF):
			b.gateway.transportError("delegate_eof")
		case errors.As(err, &timeout) && timeout.Timeout():
			b.gateway.transportError("delegate_timeout")
		default:
			b.gateway.transportError("delegate_io")
		}
	}
	return n, err
}
