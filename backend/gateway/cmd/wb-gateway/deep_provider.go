package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"maps"
	"net/http"
	"net/url"

	"strings"
	"time"
	"unicode/utf8"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

var errContentBlocked = errors.New("CodeArts content blocked by upstream moderation")

type providerTiming struct {
	start             time.Time
	first             time.Duration
	done              time.Time
	truncatedToolCall string
}

// Only the structured moderation code exempts a rejection from account
// cooldown. A plain 403 is still an account error.
func codeArtsBlocked(obj providerObject) bool {
	for _, fields := range []providerObject{obj, chatMap(obj["error"])} {
		for _, key := range []string{"error_code", "code"} {
			switch fields[key] {
			case "InferHub.ModelArts.81011.403", "81011", float64(81011):
				return true
			}
		}
	}
	return false
}

func isCodeArtsCreditExhausted(code, text string) bool {
	switch strings.ToUpper(strings.TrimSpace(code)) {
	case "TM.00001050", "CREDIT_EXHAUSTED":
		return true
	}
	low := strings.ToLower(text)
	for _, sig := range []string{
		"tm.00001050", "credit_exhausted",
		"积分已耗尽", "积分不足", "credit exhausted", "credits exhausted",
		"insufficient credit", "insufficient credits",
	} {
		if strings.Contains(low, sig) {
			return true
		}
	}
	return false
}

func isCodeArtsConcurrency(code, text string) bool {
	if strings.EqualFold(strings.TrimSpace(code), "TM.00001041") {
		return true
	}
	low := strings.ToLower(text)
	for _, sig := range []string{
		"tm.00001041", "并发会话", "concurrent session", "maximum number of active",
	} {
		if strings.Contains(low, sig) {
			return true
		}
	}
	return false
}

func isCloudWAFMessage(message string) bool {
	low := strings.ToLower(message)
	return strings.Contains(low, "inferhub.maas.003002002.502") &&
		(strings.Contains(low, "cloudwaf") || strings.Contains(message, "访问被拦截"))
}

func isCodeArtsParamErrorMessage(message string) bool {
	low := strings.ToLower(message)
	for _, sig := range []string{
		"inferhub.001001005", "request param is invalid",
		"inferhub.001001014", "tool type is invalid",
		"inferhub.001001017", "length over limit",
		"inferhub.001001028", "top_p cannot be zero",
	} {
		if strings.Contains(low, sig) {
			return true
		}
	}
	return false
}

func canonicalCodeArtsModel(model string, accountModels []string) string {
	mid := strings.TrimSpace(model)
	if mid == "" {
		return mid
	}
	low := strings.ToLower(mid)
	for _, candidate := range accountModels {
		c := strings.TrimSpace(candidate)
		if c != "" && strings.ToLower(c) == low {
			return c
		}
	}
	for _, c := range diskCodeArtsSeeds {
		if strings.ToLower(c) == low {
			return c
		}
	}
	for k := range knownContextWindows {
		if k == low {
			// knownContextWindows keys are lowercase; map common canonical IDs.
			switch low {
			case "glm-5.2":
				return "GLM-5.2"
			case "glm-5.1":
				return "GLM-5.1"
			case "glm-4.7":
				return "GLM-4.7"
			case "glm-5.3-flash":
				return "glm-5.3-flash"
			case "qwen3-vl-235b":
				return "Qwen3-VL-235B"
			}
		}
	}
	return mid
}

const maxCodeArtsImageBytes = 9_961_472 // 9.5 MiB

func clampCodeArtsMaxTokens(payload providerObject, meta map[string]any) {
	if payload["max_tokens"] == nil {
		return
	}
	limit := 0
	if meta != nil {
		if v := catalogInt(meta["maxOutputTokens"]); v > 0 {
			limit = v
		}
	}
	if limit <= 0 {
		limit = 65536
	}
	switch v := payload["max_tokens"].(type) {
	case float64:
		if v > float64(limit) {
			payload["max_tokens"] = float64(limit)
		}
	case int:
		if v > limit {
			payload["max_tokens"] = limit
		}
	}
}

var errProviderReply = errors.New("invalid upstream provider response")

type providerHTTPError struct {
	status  int
	code    string
	message string
	waf     bool
}

func (e *providerHTTPError) Error() string {
	if e.message != "" {
		return e.message
	}
	return "provider rejected request"
}

func parseProviderError(raw []byte) (code, msg string) {
	clean := func(s string) string {
		s = strings.TrimSpace(strings.NewReplacer("\r", " ", "\n", " ").Replace(s))
		if len(s) > 220 {
			return s[:220] + "..."
		}
		return s
	}
	var obj providerObject
	if json.Unmarshal(raw, &obj) != nil {
		return "", ""
	}
	for _, fields := range []providerObject{chatMap(obj["error"]), obj} {
		if code == "" {
			for _, key := range []string{"code", "error_code"} {
				switch v := fields[key].(type) {
				case string:
					code = clean(v)
				case float64:
					code = fmt.Sprintf("%.0f", v)
				}
				if code != "" {
					break
				}
			}
		}
		if msg == "" {
			for _, key := range []string{"message", "msg", "error_msg", "detail", "error"} {
				if s, ok := fields[key].(string); ok && strings.TrimSpace(s) != "" {
					msg = clean(s)
					break
				}
			}
		}
	}
	return code, msg
}

// Send one request to the configured endpoint. Only the caller handles
// pre-header errors. After the first byte, errors must not start another reply.
func (g *gateway) deepProvider(w http.ResponseWriter, r *http.Request, account dispatch.Account, route string, body map[string]any, model string, timing ...*providerTiming) (usage map[string]any, status int, err error) {
	realm := strings.ToLower(account.Realm)
	var pt *providerTiming
	if len(timing) > 0 && realm == "codearts" && route != "embeddings" {
		pt = timing[0]
	}
	if route == "embeddings" && model == "embeddings" && body["model"] == nil {
		model = "bge-m3"
	}
	stream, ok := body["stream"].(bool)
	if (!ok && body["stream"] != nil) || strings.TrimSpace(model) == "" {
		return nil, 400, errProviderInput
	}
	var creditBaseline *codeArtsCreditBaseline
	if realm == "codearts" && route != "embeddings" && g.deep != nil && g.deep.codeArtsCredit != nil {
		sampleCtx, cancel := context.WithTimeout(r.Context(), codeArtsCreditSampleTimeout)
		used, ok := g.codeArtsCreditUsed(sampleCtx, account)
		cancel()
		if ok {
			creditBaseline = g.deep.codeArtsCredit.begin(account.UID, used)
		}
	}
	if creditBaseline != nil {
		defer func() {
			// Python skips the post-request sample when there is no usage to
			// settle, or when the upstream already supplied an explicit credit.
			if usage == nil || chatNumber(usage["credit"]) > 0 {
				usage = g.deep.codeArtsCredit.finish(creditBaseline, 0, false, usage)
				return
			}
			sampleCtx, cancel := context.WithTimeout(context.Background(), codeArtsCreditSampleTimeout)
			defer cancel()
			after, ok := g.codeArtsCreditUsed(sampleCtx, account)
			usage = g.deep.codeArtsCredit.finish(creditBaseline, after, ok, usage)
		}()
	}
	if pt != nil {
		// Registered after credit settlement so it runs first. Successful chat
		// responses set done earlier, as soon as the upstream body is consumed.
		defer func() {
			if pt.done.IsZero() {
				pt.done = time.Now()
			}
		}()
	}
	var policy *deepPolicy
	if g.deep != nil {
		policy = g.deep.policy.Load()
	}
	if (realm == "raccoon" || realm == "codearts") && policy != nil && body["raccoon_thinking_level"] == nil {
		if rule, force := strings.CutPrefix(strings.ToLower(strings.TrimSpace(policy.ModelEfforts[strings.ToLower(strings.TrimSpace(model))])), "!"); rule != "" {
			if force || (body["reasoning_effort"] == nil && body["reasoningEffort"] == nil && body["thinking"] == nil && chatMap(body["reasoning"])["effort"] == nil && chatMap(body["output_config"])["effort"] == nil) {
				body = maps.Clone(body)
				body["reasoning_effort"] = rule
			}
		}
	}
	var payload providerObject
	responsePlan := providerObject{"response_meta": body, "include_usage": chatMap(body["stream_options"])["include_usage"]}
	if realm == "codearts" && route != "embeddings" {
		model = canonicalCodeArtsModel(model, account.Models)
		if body["model"] != nil {
			body = maps.Clone(body)
			body["model"] = model
		}
	}
	if route == "embeddings" {
		payload, err = providerEmbeddingBody(model, body)
	} else {
		accountsDir := ""
		if policy != nil {
			accountsDir = policy.AccountsDir
		}
		payload, err = providerChatBodyPlanForDir(realm, route, model, accountsDir, body, responsePlan)
		if err == nil && realm == "codearts" {
			var modelMeta map[string]any
			if meta, _ := readProviderCatalogMetadata(accountsDir, "codearts"); meta != nil {
				modelMeta = meta[strings.ToLower(strings.TrimSpace(model))]
			}
			clampCodeArtsMaxTokens(payload, modelMeta)
		}
	}
	if err != nil {
		return nil, 400, err
	}
	if route != "embeddings" {
		if realm == "codearts" {
			if imgBytes, _ := imagePayload(payload); imgBytes > maxCodeArtsImageBytes {
				return nil, 400, errors.New("image_payload_too_large: encoded image payload exceeds 9.5 MiB upstream limit")
			}
		}
		if goOption("AUTO_TRIM", policy != nil && policy.AutoTrim) {
			if trimmed, dropped := trimProviderPayload(payload); trimmed {
				logTrim(route, model, dropped)
			}
		}
		if (realm == "codearts" || realm == "raccoon") && goOption("CONTEXT_GUARD", policy != nil && policy.ContextGuard) {
			if msg := fitContextWindow(payload, model, nil); msg != "" {
				return nil, 400, contextWindowError(msg)
			}
		}
	}
	raw, err := json.Marshal(payload)
	if err != nil {
		return nil, 400, errProviderInput
	}
	ctx, cancel := context.WithCancelCause(r.Context())
	defer cancel(nil)
	proxy := account.Proxy
	if policy != nil && policy.Upstream.InferenceDirect {
		proxy = ""
	}
	ctx, ok = withUpstreamProxy(ctx, proxy)
	if !ok {
		return nil, 502, errors.New("invalid provider proxy")
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, account.URL, bytes.NewReader(raw))
	if err != nil || req.URL.Hostname() == "" || req.URL.User != nil || (req.URL.Scheme != "https" && req.URL.Scheme != "http") {
		return nil, 502, errors.New("invalid provider endpoint")
	}
	// A non-rewindable body prevents transport retries on stale connections.
	req.GetBody = nil
	for k, v := range account.Headers {
		req.Header.Set(k, v)
	}
	cleanHeaders(req.Header)
	for _, k := range []string{"Idempotency-Key", "X-Idempotency-Key", "X-WB-Plan", "Content-Encoding"} {
		req.Header.Del(k)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Del("Accept-Encoding")
	if route == "embeddings" {
		req.Header.Set("Accept", "application/json")
	} else {
		req.Header.Set("Accept", "text/event-stream")
		if realm == "codearts" {
			req.Header.Set("X-Snap-Traceid", newChatID("", 16))
			req.Header.Set("App-Id", "CodeAgent3.0")
			req.Header.Set("X-Language", "zh-cn")
			req.Header.Set("is_confidential", "false")
			if err := providerSign(req, raw, account.Signing, time.Now().UTC().Format("20060102T150405Z")); err != nil {
				return nil, 502, err
			}
		}
		// CodeArts session headers are explicitly outside SignedHeaders.
		providerHeaders(req.Header, realm, account.UID, payload, body)
	}
	req.Header.Set("Accept-Encoding", "identity")
	if realm == "raccoon" {
		// Raccoon ingress closes idle keep-alive connections after ~10s; reusing a
		// half-open connection stalls POST requests until the header timeout (504).
		req.Close = true
	}
	headerTimeout := time.Duration(defaultHeaderTimeoutSeconds) * time.Second
	idleTimeout := time.Duration(defaultIdleTimeoutSeconds) * time.Second
	bodyTimeout := time.Duration(defaultBodyTimeoutSeconds) * time.Second
	if policy != nil {
		if policy.Upstream.HeaderSeconds > 0 {
			headerTimeout = time.Duration(policy.Upstream.HeaderSeconds * float64(time.Second))
		}
		if ms := policy.Upstream.idleMS(model, ""); ms > 0 {
			idleTimeout = time.Duration(ms) * time.Millisecond
		} else if policy.Upstream.IdleSeconds > 0 {
			idleTimeout = time.Duration(policy.Upstream.IdleSeconds * float64(time.Second))
		}
		if ms := policy.Upstream.bodyMS(model, ""); ms > 0 {
			bodyTimeout = time.Duration(ms) * time.Millisecond
		} else if policy.Upstream.BodySeconds > 0 {
			bodyTimeout = time.Duration(policy.Upstream.BodySeconds * float64(time.Second))
		}
	}
	timer := time.AfterFunc(headerTimeout, func() { cancel(errHeader) })
	headerStarted := time.Now()
	res, err := g.upstreamForRealm(account.UID, account.Realm).RoundTrip(g.trace(req))
	timer.Stop()
	if err != nil && account.UID != "" {
		g.dropAccountIdle(account.UID)
	}
	if err == nil && g.deep != nil && g.deep.pool != nil && account.UID != "" {
		switch res.StatusCode {
		case http.StatusOK:
			g.deep.pool.ObserveHeaders(account.UID, time.Since(headerStarted))
		case http.StatusTooManyRequests:
			if delay := upstreamRetryAfter(res.Header.Get("Retry-After"), time.Now()); delay > 0 {
				g.deep.pool.RetryAfter(account.UID, model, delay)
			}
		}
	}
	if err != nil {
		if ctx.Err() != nil {
			return nil, providerTimeoutStatus(ctx), errors.New("provider request interrupted")
		}
		return nil, 502, errors.New("provider transport failed")
	}
	defer res.Body.Close()
	if res.StatusCode != 200 {
		status = res.StatusCode
		deadline := time.AfterFunc(3*time.Second, func() { cancel(errBody) })
		rawErrBody, _ := io.ReadAll(io.LimitReader(res.Body, 64<<10))
		deadline.Stop()
		if realm == "codearts" && route != "embeddings" && (status == 400 || status == 403) {
			var obj providerObject
			if json.Unmarshal(rawErrBody, &obj) == nil && codeArtsBlocked(obj) {
				return nil, http.StatusForbidden, errContentBlocked
			}
		}
		errCode, errMsg := parseProviderError(rawErrBody)
		rawErrText := string(rawErrBody)
		if realm == "codearts" && (isCloudWAFMessage(rawErrText) || isCloudWAFMessage(errMsg)) {
			// Explicit CloudWAF block: never penalize the account or rotate.
			return nil, 400, &providerHTTPError{status: 400, waf: true, code: errCode, message: errMsg}
		}
		if realm == "codearts" && (status == http.StatusBadRequest || status == http.StatusPaymentRequired || status == http.StatusTooManyRequests) && isCodeArtsCreditExhausted(errCode, rawErrText+" "+errMsg) {
			status = http.StatusTooManyRequests
			if g.deep != nil && g.deep.pool != nil && account.UID != "" {
				g.deep.pool.CooldownAccount(account.UID, 10*time.Minute)
			}
		} else if realm == "codearts" && (status == http.StatusBadRequest || status == http.StatusTooManyRequests) && isCodeArtsConcurrency(errCode, rawErrText+" "+errMsg) {
			// Concurrent session limit (TM.00001041) is transient; rotate on 429
			// without parking the whole account for 10 minutes.
			status = http.StatusTooManyRequests
		}
		logSnippet := errMsg
		if logSnippet == "" {
			logSnippet = strings.TrimSpace(strings.NewReplacer("\r", " ", "\n", " ").Replace(string(rawErrBody)))
			if len(logSnippet) > 220 {
				logSnippet = logSnippet[:220] + "..."
			}
		}
		if logSnippet != "" {
			log.Printf("Go provider %s HTTP %d (uid=%s model=%s): %s", realm, status, account.UID, model, logSnippet)
		}
		if realm == "raccoon" && g.deep != nil && g.deep.pool != nil {
			combined := errCode + " " + string(rawErrBody) + " " + errMsg
			rcCode := ""
			switch {
			case errCode == "200108" || strings.Contains(combined, "200108"):
				rcCode = "200108"
			case errCode == "200109" || strings.Contains(combined, "200109") ||
				strings.Contains(combined, "存在异常调用") || strings.Contains(combined, "检测到异常调用") || strings.Contains(combined, "非官方客户端"):
				rcCode = "200109"
			}
			if rcCode != "" {
				delay := 4 * time.Hour
				if rcCode == "200108" {
					delay = 12 * time.Hour
				}
				g.deep.pool.CooldownAccount(account.UID, delay)
			}
		}
		if status < 400 || status > 599 {
			status = 502
		}
		if errCode == "" && errMsg == "" {
			return nil, status, errors.New("provider rejected request")
		}
		return nil, status, &providerHTTPError{status: status, code: errCode, message: errMsg}
	}
	var src io.Reader = idleReader{res.Body, idleTimeout, cancel}
	if !stream {
		deadline := time.AfterFunc(bodyTimeout, func() { cancel(errBody) })
		defer deadline.Stop()
		src = io.LimitReader(src, 32<<20)
	}
	started := false
	sw := streamWriter{w}
	contentType := "application/json; charset=utf-8"
	if stream {
		contentType = "text/event-stream; charset=utf-8"
	}
	send := func(data []byte) error {
		if !started {
			if stream {
				w.Header().Set("Cache-Control", "no-cache")
				w.Header().Set("X-Accel-Buffering", "no")
			}
			w.Header().Set("Content-Type", contentType)
			started = true
			sw.WriteHeader(http.StatusOK)
		}
		n, writeErr := sw.Write(data)
		if writeErr != nil {
			return errClient
		}
		if n != len(data) {
			return io.ErrShortWrite
		}
		if stream {
			if flushErr := sw.FlushError(); flushErr != nil && !errors.Is(flushErr, http.ErrNotSupported) {
				return errClient
			}
		}
		return nil
	}
	var final []byte
	if route == "embeddings" {
		final, usage, status, err = providerEmbeddings(src, model, len(payload["input"].([]string)))
	} else {
		redact, _ := r.Context().Value(redactCtxKey{}).(*redactSession)
		plan := nativePlan{RouteKind: route, Model: model, EchoModel: model, Stream: stream, Plan: responsePlan, Redact: redact}
		input := newProviderStream(src, realm, res.Header.Get("Content-Type"))
		if pt != nil {
			input.onContent = func() {
				if pt.first == 0 {
					pt.first = time.Since(pt.start)
				}
			}
		}
		result, translateErr := translateNative(plan, input, send)
		if pt != nil {
			// Do not charge the final downstream JSON write or the credit sample
			// to model generation time.
			pt.done = time.Now()
		}
		if len(timing) > 0 && timing[0] != nil && result.TruncatedToolCall != "" {
			timing[0].truncatedToolCall = result.TruncatedToolCall
		}
		final, usage, err = result.Final, input.usage, translateErr
		if input.blocked {
			// If SSE headers are committed, only the error event and ledger
			// can express the rejection. Never replay to another account.
			return usage, http.StatusForbidden, errContentBlocked
		}
		if realm == "codearts" && input.creditExhausted && g.deep != nil && g.deep.pool != nil && account.UID != "" {
			g.deep.pool.CooldownAccount(account.UID, 10*time.Minute)
		}
		status = input.status
	}
	if err == nil && ctx.Err() == nil {
		// A settlement-aware writer can hold the final JSON or SSE terminal
		// frame until the ledger commits. Direct HTTP writers send it here.
		if holder, ok := w.(interface{ ProviderFinal([]byte, string) }); ok {
			holder.ProviderFinal(final, contentType)
			return usage, http.StatusOK, nil
		}
		err = send(final)
	} else if err == nil {
		err = errors.New("provider request interrupted")
	}
	if started {
		return usage, http.StatusOK, err
	}
	if ctx.Err() != nil {
		return usage, providerTimeoutStatus(ctx), errors.New("provider read interrupted")
	}
	return usage, status, err
}

func providerTimeoutStatus(ctx context.Context) int {
	if errors.Is(ctx.Err(), context.DeadlineExceeded) || context.Cause(ctx) == errHeader || context.Cause(ctx) == errIdle || context.Cause(ctx) == errBody {
		return http.StatusGatewayTimeout
	}
	return 499
}

func providerHeaders(h http.Header, realm, uid string, payload, body providerObject) {
	switch realm {
	case "codearts":
		id := chatString(payload["chat_id"])
		h.Set("Chat-Id", id)
		h.Set("Session-Id", providerHash("codearts-session:"+id))
		session := providerHash("codearts-ot-session:" + uid)
		for key, value := range map[string]string{"X-Ot-Session-Id": session, "User-Session-Id": session,
			"X-Ot-Trace-Id": newChatID("", 16)} {
			if h.Get(key) == "" {
				h.Set(key, value)
			}
		}
	case "raccoon":
		h.Set("Cache-Control", "no-cache")
		h.Set("Accept", "application/json")
		raccoonRequestHeaders(h, uid, payload, body)
		if title := strings.TrimSpace(strings.NewReplacer("\r", " ", "\n", " ").Replace(chatString(body["title"]))); title != "" {
			h.Set("X-Raccoon-Title", strings.ReplaceAll(url.QueryEscape(title), "+", "%20"))
		}
	}
}

func providerJSON(src io.Reader) (providerObject, error) {
	const limit = 16 << 20
	data, err := io.ReadAll(io.LimitReader(src, limit+1))
	if err != nil || len(data) > limit || !utf8.Valid(data) {
		return nil, errProviderReply
	}
	var obj providerObject
	if json.Unmarshal(data, &obj) != nil || obj == nil {
		return nil, errProviderReply
	}
	return obj, nil
}

// Validate the entire batch before exposing any vectors. An incorrect order or
// duplicate index would silently associate embeddings with the wrong inputs.
func providerEmbeddings(src io.Reader, model string, count int) ([]byte, providerObject, int, error) {
	obj, err := providerJSON(src)
	if err != nil {
		return nil, nil, 502, err
	}
	usage := providerUsage(obj)
	if status := providerFailure(obj); status != 0 {
		return nil, usage, status, errProviderReply
	}
	data := chatList(obj["data"])
	if len(data) != count {
		return nil, usage, 502, errProviderReply
	}
	items := make([]providerObject, count)
	dimensions := 0
	for i, raw := range data {
		idx := i
		vector := chatList(raw)
		if item := chatMap(raw); item != nil {
			vector = chatList(item["embedding"])
			if v, exists := item["index"]; exists {
				n, ok := v.(float64)
				if !ok || n < 0 || n >= float64(count) || float64(int(n)) != n {
					return nil, usage, 502, errProviderReply
				}
				idx = int(n)
			}
		}
		if items[idx] != nil || len(vector) == 0 || (dimensions > 0 && len(vector) != dimensions) {
			return nil, usage, 502, errProviderReply
		}
		dimensions = len(vector)
		for _, v := range vector {
			if _, ok := v.(float64); !ok {
				return nil, usage, 502, errProviderReply
			}
		}
		items[idx] = providerObject{"object": "embedding", "embedding": vector, "index": idx}
	}
	out := providerObject{"model": model, "object": "list", "data": items}
	if usage != nil {
		out["usage"] = usage
	}
	encoded, err := json.Marshal(out)
	return encoded, usage, 200, err
}
