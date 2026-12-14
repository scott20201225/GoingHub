package main

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"net/http"
	"net/url"
	"sort"
	"strings"
)

var errCodeArtsSigning = errors.New("invalid CodeArts signing configuration")

func providerQuote(s string) string {
	return strings.ReplaceAll(url.QueryEscape(s), "+", "%20")
}

// Match wb_codearts_crypto.sign_request, including its second escaping of
// percent escapes in the raw path, sorted decoded query pairs and final slash.
func providerSign(req *http.Request, raw []byte, signing map[string]string, date string) error {
	ak, sk, token := signing["access_key_id"], signing["secret_access_key"], signing["security_token"]
	if strings.TrimSpace(ak) == "" || strings.TrimSpace(sk) == "" || strings.TrimSpace(token) == "" || strings.ContainsAny(ak+token, "\r\n") {
		return errCodeArtsSigning
	}
	h := req.Header
	h.Del("Authorization")
	h.Del("Host")
	h.Set("X-Auth-Token", token)
	h.Set("X-Sdk-Date", date)
	h.Set("X-Security-Token", token)
	digest := sha256.Sum256(raw)
	hash := hex.EncodeToString(digest[:])
	h.Set("X-Sdk-Content-Sha256", hash)
	headers := map[string]string{"host": req.URL.Host}
	for k, v := range h {
		if len(v) != 1 {
			return errCodeArtsSigning
		}
		headers[strings.ToLower(k)] = strings.TrimSpace(v[0])
	}
	names := make([]string, 0, len(headers))
	for k := range headers {
		names = append(names, k)
	}
	sort.Strings(names)
	var canonical strings.Builder
	for _, k := range names {
		canonical.WriteString(k + ":" + headers[k] + "\n")
	}
	signed := strings.Join(names, ";")

	path := req.URL.EscapedPath()
	if req.URL.RawPath != "" {
		path = req.URL.RawPath
	}
	parts := strings.Split(path, "/")
	for i, v := range parts {
		parts[i] = providerQuote(v)
	}
	path = strings.Join(parts, "/")
	if !strings.HasSuffix(path, "/") {
		path += "/"
	}
	query, err := url.ParseQuery(req.URL.RawQuery)
	if err != nil {
		return errCodeArtsSigning
	}
	for _, values := range query {
		sort.Strings(values)
	}
	qs := strings.ReplaceAll(query.Encode(), "+", "%20")
	request := strings.Join([]string{req.Method, path, qs, canonical.String(), signed, hash}, "\n")
	const algo = "SDK-HMAC-SHA256"
	fingerprint := sha256.Sum256([]byte(request))
	mac := hmac.New(sha256.New, []byte(sk))
	mac.Write([]byte(algo + "\n" + date + "\n" + hex.EncodeToString(fingerprint[:])))
	h.Set("Authorization", algo+" Access="+ak+", SignedHeaders="+signed+", Signature="+hex.EncodeToString(mac.Sum(nil)))
	return nil
}
