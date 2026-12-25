package main

// Bridge-backed HTTPS transport for token refresh when WB_TLS_FINGERPRINT=node.
//
// wb-tls-bridge performs the upstream uTLS handshake inside the bridge process
// and then pipes plain HTTP bytes over the local CONNECT tunnel. Using
// http.Transport.DialTLSContext lets the standard HTTP stack send plain HTTP
// through that already-secured tunnel while the wire sees the bridge's uTLS
// ClientHello. Only loopback bridge endpoints are accepted and they live in
// memory only (never written to disk or logged).

import (
	"bufio"
	"context"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"sync/atomic"
	"time"
)

type refreshBridgeEndpoint struct {
	addr   string
	secret string
}

var refreshBridgeCurrent atomic.Pointer[refreshBridgeEndpoint]

func setRefreshBridgeEndpoint(addr, secret string) error {
	addr = strings.TrimSpace(addr)
	secret = strings.TrimSpace(secret)
	if strings.HasPrefix(strings.ToLower(addr), "http://") {
		u, err := url.Parse(addr)
		if err != nil || u.Host == "" || u.Path != "" {
			return errRefreshProxy
		}
		addr = u.Host
	}
	host, portStr, err := net.SplitHostPort(addr)
	if err != nil {
		return errRefreshProxy
	}
	ip := net.ParseIP(host)
	if ip != nil && !ip.IsLoopback() {
		return errRefreshProxy
	}
	if ip == nil && !strings.EqualFold(host, "localhost") {
		return errRefreshProxy
	}
	port, err := strconv.Atoi(portStr)
	if err != nil || port < 1 || port > 65535 {
		return errRefreshProxy
	}
	if secret == "" || len(secret) > 512 || strings.ContainsAny(secret, "\r\n") {
		return errRefreshProxy
	}
	refreshBridgeCurrent.Store(&refreshBridgeEndpoint{addr: net.JoinHostPort(host, strconv.Itoa(port)), secret: secret})
	return nil
}

// bufConn preserves bytes already buffered by the CONNECT response reader.
type bridgeTunnelConn struct {
	net.Conn
	r *bufio.Reader
}

func (c *bridgeTunnelConn) Read(p []byte) (int, error) {
	return c.r.Read(p)
}

func refreshBridgeDialContext(info *refreshBridgeEndpoint, upstreamProxy string) func(ctx context.Context, network, targetAddr string) (net.Conn, error) {
	return func(ctx context.Context, network, targetAddr string) (net.Conn, error) {
		if strings.ContainsAny(upstreamProxy, "\r\n") {
			return nil, errRefreshProxy
		}
		var d net.Dialer
		conn, err := d.DialContext(ctx, "tcp", info.addr)
		if err != nil {
			return nil, errRefreshProxy
		}
		_ = conn.SetDeadline(time.Now().Add(15 * time.Second))
		var b strings.Builder
		fmt.Fprintf(&b, "CONNECT %s HTTP/1.1\r\nHost: %s\r\nX-WB-Bridge-Auth: %s\r\n", targetAddr, targetAddr, info.secret)
		if strings.TrimSpace(upstreamProxy) != "" {
			fmt.Fprintf(&b, "X-WB-Upstream-Proxy: %s\r\n", strings.TrimSpace(upstreamProxy))
		}
		b.WriteString("\r\n")
		if _, err := io.WriteString(conn, b.String()); err != nil {
			conn.Close()
			return nil, errRefreshProxy
		}
		br := bufio.NewReader(conn)
		resp, err := http.ReadResponse(br, &http.Request{Method: http.MethodConnect})
		if err != nil {
			conn.Close()
			return nil, errRefreshProxy
		}
		if resp.StatusCode != http.StatusOK {
			io.Copy(io.Discard, io.LimitReader(resp.Body, 1024))
			resp.Body.Close()
			conn.Close()
			return nil, errRefreshProxy
		}
		_ = conn.SetDeadline(time.Time{})
		return &bridgeTunnelConn{Conn: conn, r: br}, nil
	}
}

func roundTripRefreshBridge(ctx context.Context, req *http.Request, proxy string) (*http.Response, error) {
	info := refreshBridgeCurrent.Load()
	if info == nil {
		return nil, errRefreshProxy
	}
	tr := &http.Transport{
		Proxy:                 nil,
		DisableKeepAlives:     true,
		DisableCompression:    true,
		DialTLSContext:        refreshBridgeDialContext(info, proxy),
		ResponseHeaderTimeout: 30 * time.Second,
	}
	defer tr.CloseIdleConnections()
	return tr.RoundTrip(req.WithContext(ctx))
}
