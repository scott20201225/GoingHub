package main

import (
	"context"
	"crypto/rand"
	"encoding/base64"
	"encoding/hex"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"strings"
	"time"
)

func mediaPublic(ip netip.Addr) bool {
	ip = ip.Unmap()
	if !ip.IsGlobalUnicast() || ip.IsPrivate() || ip.Zone() != "" {
		return false
	}
	for _, prefix := range []string{"0.0.0.0/8", "100.64.0.0/10", "192.0.0.0/24", "192.0.2.0/24", "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "240.0.0.0/4", "2001:db8::/32", "2001::/32", "2002::/16", "64:ff9b::/96", "64:ff9b:1::/48"} {
		if netip.MustParsePrefix(prefix).Contains(ip) {
			return false
		}
	}
	return !ip.Is6() || netip.MustParsePrefix("2000::/3").Contains(ip)
}

func mediaURL(raw string) (*url.URL, error) {
	u, err := url.Parse(raw)
	if err != nil || u.Hostname() == "" || u.User != nil || u.Fragment != "" || (u.Scheme != "https" && u.Scheme != "http") {
		return nil, mediaFail(400, "invalid media URL")
	}
	return u, nil
}

func mediaResolve(ctx context.Context, u *url.URL) (netip.Addr, error) {
	ips, err := net.DefaultResolver.LookupNetIP(ctx, "ip", u.Hostname())
	if err != nil || len(ips) == 0 {
		return netip.Addr{}, mediaFail(400, "media host not resolvable")
	}
	for _, ip := range ips {
		if !mediaPublic(ip) {
			return netip.Addr{}, mediaFail(400, "public media URL required")
		}
	}
	return ips[0].Unmap(), nil
}

// Caller-supplied image URLs never inherit credentials, a proxy or redirects.
// Pin DNS at dial time while retaining the original Host and TLS server name.
// Only provider-issued artifact URLs may refer to the configured origin.
func (m mediaCall) asset(target string, input bool, put []byte, limit int64) ([]byte, error) {
	u, err := mediaURL(target)
	if err != nil {
		return nil, err
	}
	timeout := 120 * time.Second
	if input {
		timeout = 30 * time.Second
	}
	ctx, cancel := context.WithTimeout(m.ctx, timeout)
	defer cancel()
	transport := m.g.upstreamForRealm(m.account.UID, m.account.Realm)
	if !input {
		var ok bool
		ctx, ok = withUpstreamProxy(ctx, m.account.Proxy)
		if !ok {
			return nil, mediaFail(502, "invalid media proxy")
		}
	}
	if input || u.Scheme+"://"+u.Host != m.origin {
		ip, err := mediaResolve(ctx, u)
		if err != nil {
			return nil, err
		}
		if input || m.account.Proxy == "" {
			transport = transport.Clone()
			defer transport.CloseIdleConnections()
			transport.Proxy = nil
			transport.DialTLSContext = nil
			transport.DialTLS = nil
			transport.DialContext = func(ctx context.Context, network, addr string) (net.Conn, error) {
				_, port, err := net.SplitHostPort(addr)
				if err != nil {
					return nil, err
				}
				d := net.Dialer{Timeout: 30 * time.Second}
				return d.DialContext(ctx, network, net.JoinHostPort(ip.String(), port))
			}
		}
	}
	method, ct := "GET", ""
	if put != nil {
		method, ct = "PUT", "application/octet-stream"
	}
	resp, err := m.send(ctx, transport, method, target, ct, "*/*", put, false)
	if err != nil {
		if input && ctx.Err() == nil {
			return nil, mediaFail(400, "input image download rejected")
		}
		return nil, err
	}
	defer resp.Body.Close()
	if put != nil {
		if resp.StatusCode != 200 && resp.StatusCode != 201 && resp.StatusCode != 204 {
			return nil, mediaFail(502, "media upload failed")
		}
		return nil, nil
	}
	code := 502
	if input {
		code = 400
	}
	if resp.ContentLength > limit {
		return nil, mediaFail(code, "media file too large")
	}
	b, err := mediaRead(resp.Body, limit, code)
	if err != nil {
		return nil, err
	}
	if len(b) == 0 {
		return nil, mediaFail(code, "empty media file")
	}
	return b, nil
}

func mediaDecodeData(value, prefix string) ([]byte, string, error) {
	head, b64, ok := strings.Cut(value, ",")
	head = strings.ToLower(head)
	if !ok || !strings.HasPrefix(head, "data:"+prefix+"/") || !strings.HasSuffix(head, ";base64") || len(b64) > base64.StdEncoding.EncodedLen(mediaInputLimit) {
		return nil, "", mediaFail(400, "invalid media data URL")
	}
	data, err := base64.StdEncoding.DecodeString(b64)
	if err != nil || len(data) == 0 || len(data) > mediaInputLimit {
		return nil, "", mediaFail(400, "invalid or oversized media data")
	}
	return data, strings.TrimSuffix(strings.TrimPrefix(head, "data:"), ";base64"), nil
}

func mediaImageData(b []byte, mime string) (string, error) {
	if len(b) == 0 || len(b) > mediaInputLimit {
		return "", mediaFail(400, "invalid image length")
	}
	if detected := http.DetectContentType(b); strings.HasPrefix(detected, "image/") {
		mime = detected
	}
	switch mime {
	case "image/jpeg", "image/png", "image/webp", "image/gif", "image/bmp", "image/jpg":
	default:
		return "", mediaFail(400, "unsupported image data")
	}
	return "data:" + mime + ";base64," + base64.StdEncoding.EncodeToString(b), nil
}

func (m mediaCall) inputImage(value string) (string, error) {
	if strings.HasPrefix(value, "data:") {
		data, mime, err := mediaDecodeData(value, "image")
		if err != nil {
			return "", err
		}
		return mediaImageData(data, mime)
	}
	data, err := m.asset(value, true, nil, mediaInputLimit)
	if err != nil {
		return "", err
	}
	return mediaImageData(data, "")
}

// Upload only after all client-controlled references have passed validation.
func (m mediaCall) upload(data []byte, mime string) (string, error) {
	ext := map[string]string{"video/mp4": "mp4", "video/webm": "webm", "video/quicktime": "mov",
		"audio/wav": "wav", "audio/x-wav": "wav", "audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/mp4": "m4a", "audio/aac": "aac", "audio/ogg": "ogg", "audio/flac": "flac"}[mime]
	if ext == "" {
		return "", mediaFail(400, "unsupported reference type")
	}
	var nonce [16]byte
	if _, err := rand.Read(nonce[:]); err != nil {
		return "", err
	}
	key := "uploads/" + hex.EncodeToString(nonce[:]) + "-reference." + ext
	signed, err := m.post("/console/as/support/presigned_url", map[string]any{"object_keys": []string{key}}, 120*time.Second)
	if err != nil {
		return "", err
	}
	items := chatList(signed["items"])
	if len(items) == 0 {
		return "", mediaFail(502, "missing signed upload URL")
	}
	item := chatMap(items[0])
	link := mediaText(item["download_url"])
	if _, err = mediaURL(link); err != nil {
		return "", mediaFail(502, "invalid reference download URL")
	}
	if _, err = m.asset(mediaText(item["upload_url"]), false, data, 0); err != nil {
		return "", err
	}
	return link, nil
}
