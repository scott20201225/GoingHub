package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"net/http"

	"path"
	"strings"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

// serveCompat handles only deep-mode aliases and Responses compaction turns.
// Ordinary Responses still go through deepRequest, including history ownership.
func (g *gateway) serveCompat(w http.ResponseWriter, r *http.Request) bool {
	clean := path.Clean("/" + strings.ReplaceAll(r.URL.Path, "\\", "/"))
	var kind string
	switch clean {
	case "/completions", "/v1/completions":
		kind = "chat"
	case "/messages/count_tokens", "/v1/messages/count_tokens":
		kind = "messages"
	case "/responses/compact", "/v1/responses/compact", "/responses", "/v1/responses":
		kind = "responses"
	default:
		return false
	}
	d := g.deep
	if d == nil {
		return false
	}
	reject := func(status int, msg string) bool {
		g.hit("rejected", kind)
		nativeError(streamWriter{w}, kind, status, false, msg)
		return true
	}
	p := d.policy.Load()
	if !p.current() && g.panel != nil && g.panel.watcher.reload(time.Now()) {
		p = d.policy.Load()
	}
	if !p.current() {
		return reject(503, "Go policy or ledger unavailable")
	}
	if p.denied(r.RemoteAddr) {
		return reject(403, "access denied")
	}
	secret := deepSecret(r)
	if secret == "" {
		return reject(401, "missing API key")
	}
	if !p.validSecret(secret) {
		return reject(401, "invalid API key")
	}
	if r.Method != http.MethodPost {
		return reject(405, "method not supported")
	}
	if !g.cfg.enabled(kind) || kind == "messages" && !p.Features[kind] {
		return reject(403, "route disabled")
	}
	if r.Header.Get("Content-Encoding") != "" || strings.HasPrefix(strings.ToLower(r.Header.Get("Content-Type")), "multipart/") {
		return reject(415, "unsupported encoding")
	}
	limit := int64(maxChatBody)
	if p.MaxPayloadMB > 0 && p.MaxPayloadMB <= 256 {
		limit = int64(p.MaxPayloadMB) << 20
	}
	raw, err := io.ReadAll(http.MaxBytesReader(w, r.Body, limit))
	if err != nil {
		return reject(413, "body too large")
	}
	ordinary := kind == "responses" && !strings.HasSuffix(clean, "/compact")
	if ordinary && !bytes.Contains(raw, []byte("compaction")) && !bytes.Contains(raw, []byte("\\u")) {
		r.Body = io.NopCloser(bytes.NewReader(raw))
		return false
	}
	var body protocolObject
	if json.Unmarshal(raw, &body) != nil || strings.TrimSpace(chatString(body["model"])) == "" {
		return reject(400, "invalid JSON or missing model")
	}
	if d.blocked.Load() {
		reqModel := strings.TrimSpace(chatString(body["model"]))
		if !requestFreeModel(p, r, secret, reqModel, true) {
			w.Header().Set("Retry-After", "5")
			return reject(503, "Go policy or ledger unavailable")
		}
	}
	if _, ok := body["stream"].(bool); body["stream"] != nil && !ok {
		return reject(400, "invalid stream")
	}
	switch kind {
	case "chat":
		g.compatCompletions(w, r, body)
	case "messages":
		g.compatCount(w, r, p, body)
	case "responses":
		g.compatResponses(w, r, body, !ordinary)
	}
	return true
}

func compatRequest(r *http.Request, body protocolObject) *http.Request {
	raw, _ := json.Marshal(body)
	c := r.Clone(r.Context())
	c.Body = io.NopCloser(bytes.NewReader(raw))
	c.ContentLength = int64(len(raw))
	c.GetBody = nil
	return c
}

func compatJSON(w http.ResponseWriter, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	_ = json.NewEncoder(w).Encode(v)
}

// Use a neutral lease for the same key, realm, model, concurrency and quota
// checks as generation. Never bind a session or create a ledger reservation.
func (g *gateway) compatCount(w http.ResponseWriter, r *http.Request, p *deepPolicy, body protocolObject) {
	d := g.deep
	requested := strings.TrimSpace(chatString(body["model"]))
	realm := requestRealm(r)
	candidates := routeCandidates(p, p.Config, deepSecret(r), requested, realm)
	if d.blocked.Load() {
		filtered := candidates[:0]
		for _, cand := range candidates {
			if isFreeModelPolicyRealm(p, routeModel(p, requested, cand), cand) {
				filtered = append(filtered, cand)
			}
		}
		candidates = filtered
	}
	if len(candidates) == 0 {
		nativeError(streamWriter{w}, "messages", 403, false, "admission denied")
		return
	}
	owner, _ := r.Context().Value(pinnedAccount{}).(string)
	model := routeModel(p, requested, candidates[0])
	in := dispatch.Input{Secret: deepSecret(r), Model: model, Requested: requested, Realm: candidates[0], SkipCreditGuard: true, SkipSessionGuard: true}
	load := func() (dispatch.Config, dispatch.Input, error) {
		cfg := p.Config
		cfg.Accounts = nil
		if d.policy.Load() != p || !p.current() || (d.blocked.Load() && !isFreeModelPolicyRealm(p, model, candidates[0])) {
			return cfg, in, errors.New("policy changed")
		}
		for _, a := range p.Accounts {
			if a.Realm == "embeddings" || owner != "" && owner != a.UID {
				continue
			}
			if routes, ok := p.RouteModels[a.UID]; ok {
				a.Models = routes["chat"]
				if len(a.Models) == 0 {
					continue
				}
			}
			cfg.Accounts = append(cfg.Accounts, a)
		}
		var err error
		if p.local != nil {
			cfg = p.local.filter(p, cfg)
			cfg.Accounts, err = d.dailyAllowed(p, cfg.Accounts, model)
		}
		return cfg, in, err
	}
	quota := func(id string) (int64, float64, error) {
		tokens, _, err := d.store.Quota(id, p.dayStart(time.Now()))
		if err != nil {
			return 0, 0, err
		}
		_, credit, err := d.store.Quota(id, 0)
		return tokens, credit, err
	}
	lease, status, err := d.pool.AcquireLive(r.Context(), load, quota)
	if err != nil {
		if status < 400 || status > 599 {
			status = 503
		}
		nativeError(streamWriter{w}, "messages", status, false, "admission denied")
		return
	}
	defer lease.Release(0)
	if p.ReplacePrompt {
		removeSystem(body)
	}
	if _, err := deepProtocolPolicy("messages", body, model, p); err != nil {
		nativeError(streamWriter{w}, "messages", 400, false, "invalid messages request")
		return
	}
	// Count client content only. Exclude injected system prompts and JSON scaffolding.
	tokens := 0
	add := func(v any) {
		text, ok := v.(string)
		if !ok {
			raw, _ := json.Marshal(v)
			text = string(raw)
		}
		if text == "" {
			return
		}
		cjk, other := 0, 0
		for _, ch := range text {
			if ch >= 0x4e00 && ch <= 0x9fff || ch >= 0x3400 && ch <= 0x4dbf {
				cjk++
			} else {
				other++
			}
		}
		tokens += cjk + max(1, int(float64(other)/3.6))
	}
	if sys := body["system"]; sys != nil {
		add(sys)
	}
	for _, m := range chatList(body["messages"]) {
		add(chatMap(m)["content"])
	}
	for _, tool := range chatList(body["tools"]) {
		add(tool)
	}
	compatJSON(w, protocolObject{"input_tokens": max(1, tokens)})
}

// Capture a non-streaming deep response until settlement succeeds.
type compatCapture struct {
	header http.Header
	status int
	bytes.Buffer
}

func (c *compatCapture) Header() http.Header {
	if c.header == nil {
		c.header = make(http.Header)
	}
	return c.header
}
func (c *compatCapture) WriteHeader(code int) {
	if c.status == 0 {
		c.status = code
	}
}
func (c *compatCapture) result(w http.ResponseWriter, kind string) protocolObject {
	if c.status >= 400 {
		w.Header().Set("Content-Type", c.Header().Get("Content-Type"))
		if retryAfter := c.Header().Get("Retry-After"); retryAfter != "" {
			w.Header().Set("Retry-After", retryAfter)
		}
		w.WriteHeader(c.status)
		_, _ = w.Write(c.Bytes())
		return nil
	}
	var data protocolObject
	if json.Unmarshal(c.Bytes(), &data) != nil || data == nil {
		nativeError(streamWriter{w}, kind, 502, false, "invalid upstream response")
		return nil
	}
	return data
}
