package main

import (
	"bytes"
	"compress/gzip"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
	"workbuddy2api-hub/wb-gateway/internal/ledger"
)

func TestParityFixesPhaseAD(t *testing.T) {
	// 1. Numeric JSON 11128 channel rejection detected.
	if !isChannelRejection(400, []byte(`{"code":11128,"msg":"blocked"}`)) {
		t.Fatal("expected numeric code 11128 to trigger channel rejection")
	}
	if isChannelRejection(400, []byte(`{"code":111280,"msg":"unrelated"}`)) {
		t.Fatal("111280 must not match 11128")
	}

	// 2. prepareDeepWire keeps uncompressed RawBody for gzipped profiles & uses 2.185.0 harnessVersion for desktop.
	plan := &nativePlan{Upstream: upstreamPlan{Body: []byte(`{"model":"deepseek-v4.1-flash","messages":[{"role":"user","content":"hi"}]}`)}}
	if err := prepareDeepWire(plan, map[string]string{"X-IDE-Version": "5.13.2"}, "desktop_compat", "deepseek-v4.1-flash"); err != nil {
		t.Fatalf("prepareDeepWire failed: %v", err)
	}
	if plan.Upstream.Encoding != "gzip" || len(plan.Upstream.RawBody) == 0 {
		t.Fatalf("expected gzipped Body with uncompressed RawBody, enc=%q raw=%d", plan.Upstream.Encoding, len(plan.Upstream.RawBody))
	}
	if !bytes.Contains(plan.Upstream.RawBody, []byte(`\"harnessVersion\":\"2.185.0\"`)) {
		t.Fatalf("expected desktop harnessVersion 2.185.0, got %s", plan.Upstream.RawBody)
	}
	zr, err := gzip.NewReader(bytes.NewReader(plan.Upstream.Body))
	if err != nil {
		t.Fatalf("expected valid gzip body: %v", err)
	}
	plain, _ := io.ReadAll(zr)
	_ = zr.Close()
	if !bytes.Equal(plain, plan.Upstream.RawBody) {
		t.Fatal("gzipped body does not match RawBody")
	}

	// 3. refreshHeader accepts 38KB Windows 5.13.2 v3 tokens.
	bigTok := "v3:" + string(bytes.Repeat([]byte("A"), 38319))
	if !refreshHeader(bigTok) {
		t.Fatal("refreshHeader must accept 38KB v3 token")
	}

	// 4. redactSession redacts Anthropic tool_use.input and Responses custom_tool_call.input.
	rs := newRedactSession(promptRedactConfig{Enabled: true, Words: []string{"TopSecretWord"}})
	msgBody := map[string]any{
		"messages": []any{
			map[string]any{
				"role": "assistant",
				"content": []any{
					map[string]any{"type": "tool_use", "id": "t1", "name": "run", "input": map[string]any{"cmd": "echo TopSecretWord"}},
				},
			},
		},
	}
	redMsg := rs.redactBody("messages", msgBody)
	rawMsg := string(mustJSON(redMsg))
	if bytes.Contains([]byte(rawMsg), []byte("TopSecretWord")) {
		t.Fatalf("tool_use.input leaked secret: %s", rawMsg)
	}
	respBody := map[string]any{
		"input": []any{
			map[string]any{"type": "custom_tool_call", "name": "patch", "input": "TopSecretWord"},
		},
	}
	redResp := rs.redactBody("responses", respBody)
	if bytes.Contains(mustJSON(redResp), []byte("TopSecretWord")) {
		t.Fatalf("custom_tool_call.input leaked secret: %s", mustJSON(redResp))
	}

	// 5. ip_blacklist checks X-Real-IP / X-Forwarded-For behind trusted loopback proxy.
	p := &deepPolicy{Deny: []string{"203.0.113.9"}}
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
	r.RemoteAddr = "127.0.0.1:43210"
	r.Header.Set("X-Real-IP", "203.0.113.9")
	if !p.deniedRequest(r) {
		t.Fatal("expected blacklisted X-Real-IP behind loopback proxy to be denied")
	}
	r2 := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
	r2.RemoteAddr = "127.0.0.1:43210"
	r2.Header.Set("X-Forwarded-For", "203.0.113.9, 127.0.0.1")
	if !p.deniedRequest(r2) {
		t.Fatal("expected blacklisted X-Forwarded-For behind loopback proxy to be denied")
	}
	r3 := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
	r3.RemoteAddr = "198.51.100.1:43210"
	r3.Header.Set("X-Real-IP", "203.0.113.9")
	if p.deniedRequest(r3) {
		t.Fatal("untrusted peer must not spoof X-Real-IP")
	}

	// 6. auxBalance reads CachedRemain when credit_guard is disabled (Guard == nil).
	rem := 42.5
	bal := auxBalance([]dispatch.Account{{UID: "u1", Realm: "cn", CachedRemain: &rem, CachedUpdated: 1700000000}}, "cn")
	if bal["balance"] != 42.5 || bal["accounts_with_credit_data"] != 1 {
		t.Fatalf("unexpected balance without credit_guard: %#v", bal)
	}

	// 7. Auto-route does not force hy4flash-free to cn on intl-only pool.
	pIntl := &deepPolicy{
		Default:       "intl",
		routingPolicy: routingPolicy{AutoRoute: true},
		Config: dispatch.Config{
			Keys:     []dispatch.Key{{ID: "k", Secret: "s", Enabled: true}},
			Accounts: []dispatch.Account{{UID: "i1", Realm: "intl", Enabled: true, Models: []string{"hy4flash-free"}}},
		},
	}
	if got := routeCandidates(pIntl, pIntl.Config, "s", "hy4flash-free", ""); len(got) != 1 || got[0] != "intl" {
		t.Fatalf("expected intl-only pool to route hy4flash-free to intl, got %v", got)
	}

	// 8. CodeArts defaults max_concurrent to 1.
	caCfg, err := diskThirdPartySettings("codearts", diskFields{})
	if err != nil || caCfg.maxConcurrent != 1 {
		t.Fatalf("expected CodeArts default max_concurrent=1, got %d err=%v", caCfg.maxConcurrent, err)
	}

	// 9. effort_aliases_enabled seeds built-in xhigh/ultra -> max defaults.
	optPolicy := &deepPolicy{}
	if !loadGoOptions(diskFields{"effort_aliases_enabled": []byte("true")}, optPolicy) {
		t.Fatal("loadGoOptions failed")
	}
	if optPolicy.EffortAliases["xhigh"] != "max" || optPolicy.EffortAliases["ultra"] != "max" {
		t.Fatalf("expected default effort aliases, got %#v", optPolicy.EffortAliases)
	}

	// 10. WB_WATERMARK_ENABLED env overrides settings.json for MCP tools/list.
	t.Setenv("WB_WATERMARK_ENABLED", "1")
	if !mcpWatermarkEnabled(nil) {
		t.Fatal("expected WB_WATERMARK_ENABLED=1 to enable MCP watermark tool")
	}

	// 11. Model 6004 fallback chain resolution (max 3 hops, deduped).
	pMF := &deepPolicy{
		routingPolicy: routingPolicy{
			ModelFallback: modelFallbackConfig{
				Enabled: true,
				Chains:  map[string][]string{"m1": {"m2", "m3", "m4", "m5"}},
			},
		},
	}
	fb := resolveModelFallbackCandidates(pMF, "cn", "m1", nil)
	if len(fb) != 3 || fb[0] != "m2" || fb[2] != "m4" {
		t.Fatalf("unexpected fallback candidates: %#v", fb)
	}

	// 12. Restriction wave hold triggers after 2 distinct accounts in 15m.
	eng := &deepEngine{}
	now := time.Now()
	if eng.noteRestrictionWave("cn", "a1", 30*time.Minute, now) {
		t.Fatal("first account must not trigger wave hold")
	}
	if !eng.noteRestrictionWave("cn", "a2", 30*time.Minute, now.Add(time.Minute)) {
		t.Fatal("second distinct account must trigger wave hold")
	}
	if eng.restrictionHoldRemaining("cn", now.Add(2*time.Minute)) <= 0 {
		t.Fatal("expected active CN restriction hold")
	}

	// 13. realm_fallback_chain for intl suppresses legacy intl->cn append.
	rp := routingPolicy{RealmFallbackChain: "intl>codearts", RealmFallbackEnabled: true}
	if got := rp.fallbacks()["intl"]; len(got) != 1 || got[0] != "codearts" {
		t.Fatalf("expected intl->[codearts] without implicit cn append, got %#v", got)
	}

	// 14. deepRow marks media rows with credit as usage_missing=false and tags cost_policy.
	lease := &dispatch.Lease{
		Key:     dispatch.Key{ID: "k1"},
		Account: dispatch.Account{UID: "rc1", Realm: "raccoon"},
	}
	row := deepRow("req_1", lease, "m", "", "chat", "completed", 200, map[string]any{"total_tokens": 10}, now, 0, false, false, "")
	if row["cost_policy"] != "raccoon:unpriced" {
		t.Fatalf("expected raccoon:unpriced cost_policy, got %#v", row["cost_policy"])
	}
	imgRow := deepRow("req_2", lease, "img", "", "image", "completed", 200, map[string]any{"credit": 5}, now, 0, false, false, "")
	if imgRow["usage_missing"] == true || imgRow["cost_policy"] != "raccoon:unpriced" {
		t.Fatalf("expected image row with credit to have usage_missing!=true, got %#v", imgRow)
	}
}

func mustJSON(v any) []byte {
	b, _ := json.Marshal(v)
	return b
}

func TestParityFixesRound2(t *testing.T) {
	// 1. model_fallback end-to-end switches from 429 model A to model B and respects key allowlist.
	var seenModels []string
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body map[string]any
		_ = json.NewDecoder(r.Body).Decode(&body)
		m := chatString(body["model"])
		seenModels = append(seenModels, m)
		if m == "model-a" {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(429)
			io.WriteString(w, `{"code":6004,"msg":"rate limited"}`)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprintf(w, "data: {\"id\":\"c1\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"ok-%s\"},\"finish_reason\":\"stop\"}],\"usage\":{\"prompt_tokens\":1,\"completion_tokens\":1,\"total_tokens\":2}}\n\ndata: [DONE]\n\n", m)
	}))
	defer up.Close()
	eng, err := openDeep(mediaDB(t), "epoch-fb")
	if err != nil {
		t.Fatal(err)
	}
	defer eng.store.Close()
	p := &deepPolicy{
		Default:    "cn",
		ValidUntil: time.Now().Add(time.Hour).Unix(),
		routingPolicy: routingPolicy{
			ModelFallback: modelFallbackConfig{
				Enabled: true,
				Chains:  map[string][]string{"model-a": {"model-forbidden", "model-b"}},
			},
		},
		Config: dispatch.Config{
			Keys: []dispatch.Key{{ID: "k1", Secret: "sk-fb", Enabled: true, Models: []string{"model-a", "model-b"}}},
			Accounts: []dispatch.Account{{
				UID: "u1", Realm: "cn", Enabled: true, URL: up.URL + "/v2/chat/completions",
				Models: []string{"model-a", "model-b", "model-forbidden"}, Headers: map[string]string{"Authorization": "Bearer mock"},
			}},
			Limit: 4, WaitMS: 1000,
		},
		Features: map[string]bool{"messages": true},
	}
	eng.policy.Store(p)
	g := newGateway(bootstrap{Epoch: "epoch-fb", NativeRoutes: []string{"chat", "responses", "messages"}})
	g.deep = eng
	defer g.upstream.CloseIdleConnections()
	defer g.transport.CloseIdleConnections()

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"model-a","messages":[{"role":"user","content":"hi"}]}`))
	req.Header.Set("Authorization", "Bearer sk-fb")
	req.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	g.deepRequest(rec, req, "chat")
	if rec.Code != 200 || !strings.Contains(rec.Body.String(), "ok-model-b") {
		t.Fatalf("model_fallback failed: code=%d seen=%v body=%s", rec.Code, seenModels, rec.Body.String())
	}
	if len(seenModels) != 2 || seenModels[0] != "model-a" || seenModels[1] != "model-b" {
		t.Fatalf("expected [model-a model-b], got %v", seenModels)
	}

	// 2. CodeArts max_tokens fallback clamps to 65536 even when catalog meta is nil.
	var caMax atomic.Int64
	caSrv, caAcct := providerFixture(t, "codearts", func(w http.ResponseWriter, r *http.Request) {
		var in providerObject
		_ = json.NewDecoder(r.Body).Decode(&in)
		caMax.Store(int64(chatNumber(in["max_tokens"])))
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: {\"text\":\"hi\",\"prompt_tokens\":1,\"completion_tokens\":1}\n\ndata: {\"text\":\"[DONE]\",\"error_code\":\"0\"}\n")
	})
	caReq := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
	_, caStatus, caErr := caSrv.deepProvider(httptest.NewRecorder(), caReq, caAcct, "chat", map[string]any{
		"messages":   []any{map[string]any{"role": "user", "content": "hi"}},
		"max_tokens": float64(200000),
	}, "GLM-5.2")
	if caErr != nil || caStatus != 200 || caMax.Load() != 65536 {
		t.Fatalf("expected CodeArts max_tokens clamped to 65536 with nil meta, got max=%d status=%d err=%v", caMax.Load(), caStatus, caErr)
	}

	// 3. Provider /v1/responses (no tools) handles reasoning/custom_tool_call; /v1/messages handles null/is_error tool_result, document, output_config.effort, thinking.budget_tokens.
	respNoTools, err := providerChatBodyPlan("codearts", "responses", "GLM-5.2", providerObject{
		"input": []any{
			providerObject{"type": "reasoning", "summary": []any{providerObject{"text": "think"}}},
			providerObject{"type": "custom_tool_call", "call_id": "c1", "name": "patch", "input": "diff"},
			providerObject{"type": "custom_tool_call_output", "call_id": "c1", "output": "ok"},
			providerObject{"type": "message", "role": "user", "content": "next"},
		},
	}, providerObject{})
	if err != nil || len(chatList(respNoTools["messages"])) == 0 {
		t.Fatalf("provider responses without tools failed: err=%v body=%v", err, respNoTools)
	}
	msgProv, err := providerChatBodyPlan("raccoon", "messages", "sn-deepseek-v4-1-flash-1017", providerObject{
		"output_config": providerObject{"effort": "high"},
		"messages": []any{
			providerObject{"role": "user", "content": []any{
				providerObject{"type": "document", "title": "Spec", "source": providerObject{"type": "text", "data": "body"}},
				providerObject{"type": "tool_result", "tool_use_id": "t1", "content": nil, "is_error": true},
			}},
			providerObject{"role": "assistant", "content": nil},
		},
	}, providerObject{})
	if err != nil || msgProv["raccoon_thinking_level"] != "level_5" {
		t.Fatalf("provider messages failed: err=%v body=%v", err, msgProv)
	}
	rawMsgProv := string(mustJSON(msgProv["messages"]))
	if !strings.Contains(rawMsgProv, "error: ") || !strings.Contains(rawMsgProv, "Spec\\nbody") {
		t.Fatalf("expected error: prefix and document text, got %s", rawMsgProv)
	}
	msgBudget, err := providerChatBodyPlan("codearts", "messages", "GLM-5.2", providerObject{
		"thinking": providerObject{"type": "enabled", "budget_tokens": float64(20000)},
		"messages": []any{providerObject{"role": "user", "content": "hi"}},
	}, providerObject{})
	if err != nil || msgBudget["reasoning_effort"] != "high" {
		t.Fatalf("expected thinking.budget_tokens=20000 -> high, got %v err=%v", msgBudget["reasoning_effort"], err)
	}

	// 4. Gemini tryGemini accepts chunked body (ContentLength == -1) and preserves 400/429.
	gemRec := httptest.NewRecorder()
	gw := &geminiWriter{ResponseWriter: gemRec, model: "gemini-test"}
	gw.WriteHeader(429)
	if gemRec.Code != 429 {
		t.Fatalf("geminiWriter must preserve 429, got %d", gemRec.Code)
	}
	gemReq := httptest.NewRequest(http.MethodPost, "/v1beta/models/model-b:generateContent", io.NopCloser(strings.NewReader(`{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`)))
	gemReq.ContentLength = -1
	gemReq.Header.Set("Authorization", "Bearer sk-fb")
	gemOut := httptest.NewRecorder()
	if !g.tryGemini(gemOut, gemReq) || gemOut.Code != 200 {
		t.Fatalf("chunked tryGemini failed: code=%d body=%s", gemOut.Code, gemOut.Body.String())
	}

	// 5. translateMessages streaming forces stop_reason=tool_use, supports legacy function_call, and recovers DSML calls.
	sseStopTool := strings.Join([]string{
		`data: {"id":"c1","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"t1","function":{"name":"read","arguments":"{}"}}]}}]}`,
		`data: {"id":"c1","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}`,
		`data: [DONE]`,
		``,
	}, "\n\n")
	var chunks strings.Builder
	res, err := translateMessages(nativePlan{Model: "m", Stream: true}, strings.NewReader(sseStopTool), func(b []byte) error { chunks.Write(b); return nil })
	if err != nil || !strings.Contains(string(res.Final), `"stop_reason":"tool_use"`) {
		t.Fatalf("expected stop_reason=tool_use on stream, err=%v final=%s", err, res.Final)
	}
	sseLegacy := strings.Join([]string{
		`data: {"id":"c2","choices":[{"index":0,"delta":{"function_call":{"name":"legacy","arguments":"{\"a\":1}"}},"finish_reason":"stop"}]}`,
		`data: [DONE]`,
		``,
	}, "\n\n")
	chunks.Reset()
	res, err = translateMessages(nativePlan{Model: "m", Stream: true}, strings.NewReader(sseLegacy), func(b []byte) error { chunks.Write(b); return nil })
	if err != nil || !strings.Contains(chunks.String(), `"name":"legacy"`) || !strings.Contains(string(res.Final), `"stop_reason":"tool_use"`) {
		t.Fatalf("expected legacy function_call in message stream, err=%v chunks=%s final=%s", err, chunks.String(), res.Final)
	}
	sseDSML := strings.Join([]string{
		`data: {"id":"c3","choices":[{"index":0,"delta":{"content":"<｜DSML｜calls><｜DSML｜invoke name=\"ping\"><｜DSML｜parameter name=\"x\">1</｜DSML｜parameter></｜DSML｜invoke></｜DSML｜calls>"},"finish_reason":"stop"}]}`,
		`data: [DONE]`,
		``,
	}, "\n\n")
	chunks.Reset()
	res, err = translateMessages(nativePlan{Model: "m", Stream: true}, strings.NewReader(sseDSML), func(b []byte) error { chunks.Write(b); return nil })
	if err != nil || !strings.Contains(chunks.String(), `"name":"ping"`) || !strings.Contains(string(res.Final), `"stop_reason":"tool_use"`) {
		t.Fatalf("expected DSML recovery in message stream, err=%v chunks=%s final=%s", err, chunks.String(), res.Final)
	}

	// 6. auxBalanceWithStore deducts AccountSpend since snapshot updated timestamp.
	st, err := ledger.Open(mediaDB(t), "epoch-bal")
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	snapAt := float64(time.Now().Add(-time.Minute).Unix())
	if err := st.Begin("r-bal"); err != nil {
		t.Fatal(err)
	}
	if err := st.Commit("r-bal", map[string]any{"at": snapAt + 10, "account": "u1", "realm": "cn", "model": "m", "key": "k1", "outcome": "completed", "status": 200, "credit": 7.5, "prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}); err != nil {
		t.Fatal(err)
	}
	remBal := 50.0
	balOut := auxBalanceWithStore([]dispatch.Account{{UID: "u1", Realm: "cn", CachedRemain: &remBal, CachedUpdated: snapAt}}, "all", st)
	if balOut["balance"] != 42.5 {
		t.Fatalf("expected deducted balance 42.5, got %#v", balOut)
	}

	// 7. deepSecret supports Api-Key, X-Auth-Token, bare Authorization, quoted token, rejects Basic & conflicts.
	mkAuthReq := func(k, v string) *http.Request {
		r := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
		r.Header.Set(k, v)
		return r
	}
	if got := deepSecret(mkAuthReq("Api-Key", "k-api")); got != "k-api" {
		t.Fatalf("Api-Key=%q", got)
	}
	if got := deepSecret(mkAuthReq("X-Auth-Token", "k-tok")); got != "k-tok" {
		t.Fatalf("X-Auth-Token=%q", got)
	}
	if got := deepSecret(mkAuthReq("Authorization", "k-raw")); got != "k-raw" {
		t.Fatalf("bare Authorization=%q", got)
	}
	if got := deepSecret(mkAuthReq("Authorization", `Bearer "k-quoted"`)); got != "k-quoted" {
		t.Fatalf("quoted Bearer=%q", got)
	}
	if got := deepSecret(mkAuthReq("Authorization", "Basic dXNlcjpwYXNz")); got != "" {
		t.Fatalf("Basic auth must be rejected, got %q", got)
	}
	conflictReq := mkAuthReq("Authorization", "Bearer k1")
	conflictReq.Header.Set("Api-Key", "k2")
	if got := deepSecret(conflictReq); got != "" {
		t.Fatalf("conflicting headers must be rejected, got %q", got)
	}

	// 8. /v1/models honors models_only_available, filter_models_by_key=false, exposed_models, and realm="all".
	filterOff := false
	catPool := dispatch.New()
	catPool.CooldownAccount("u-cool", time.Hour)
	catEng := &deepEngine{pool: catPool}
	catPolicy := &deepPolicy{
		Default:             "cn",
		ValidUntil:          time.Now().Add(time.Hour).Unix(),
		ModelsOnlyAvailable: true,
		FilterModelsByKey:   &filterOff,
		ExposedModels:       map[string][]string{"cn": {"m-ok", "m-cool"}},
		Config: dispatch.Config{
			Keys: []dispatch.Key{{ID: "k", Secret: "sk-cat", Enabled: true, Models: []string{"m-ok"}}},
			Accounts: []dispatch.Account{
				{UID: "u-ok", Realm: "cn", Enabled: true, Models: []string{"m-ok", "m-hidden"}},
				{UID: "u-cool", Realm: "cn", Enabled: true, Models: []string{"m-cool"}},
			},
		},
	}
	catEng.policy.Store(catPolicy)
	catReq := httptest.NewRequest(http.MethodGet, "/v1/models?realm=all", nil)
	catReq.Header.Set("Authorization", "Bearer sk-cat")
	catRec := httptest.NewRecorder()
	catEng.catalog(catRec, catReq)
	if catRec.Code != 200 || !strings.Contains(catRec.Body.String(), `"realm":"all"`) || !strings.Contains(catRec.Body.String(), `"id":"m-ok"`) || strings.Contains(catRec.Body.String(), `"id":"m-hidden"`) || strings.Contains(catRec.Body.String(), `"id":"m-cool"`) {
		t.Fatalf("catalog filter mismatch: code=%d body=%s", catRec.Code, catRec.Body.String())
	}

	// 9. TTS rejects stream_format=sse with 400.
	mc := mediaCall{}
	if _, err := mc.speech(map[string]any{"input": "hi", "stream_format": "sse"}); err == nil {
		t.Fatal("expected TTS stream_format=sse to be rejected")
	}

	// 10. Resident mode handles CORS OPTIONS /v1/chat/completions with 204.
	eng.resident = true
	optReq := httptest.NewRequest(http.MethodOptions, "/v1/chat/completions", nil)
	optRec := httptest.NewRecorder()
	g.ServeHTTP(optRec, optReq)
	if optRec.Code != http.StatusNoContent || optRec.Header().Get("Access-Control-Allow-Origin") != "*" {
		t.Fatalf("resident OPTIONS failed: code=%d headers=%v", optRec.Code, optRec.Header())
	}

	// 11. Image forwards quality and video honors explicit watermark=true.
	var gotQuality any
	var gotWatermark any
	mediaG, mediaA := mediaFixture(t, func(w http.ResponseWriter, r *http.Request) {
		var body map[string]any
		_ = json.NewDecoder(r.Body).Decode(&body)
		switch r.URL.Path {
		case "/v2/images/generations":
			gotQuality = body["quality"]
			fmt.Fprint(w, `{"data":{"data":[{"b64_json":"YWJj"}]}}`)
		case "/v2/videos/generations":
			gotWatermark = body["watermark"]
			fmt.Fprint(w, `{"data":{"id":"wm-task"}}`)
		}
	})
	mediaTestCall(t, mediaG, mediaA, "/images/generations", "img", []byte(`{"prompt":"cat","quality":"hd"}`), "application/json", 200)
	if gotQuality != "hd" {
		t.Fatalf("expected image quality=hd forwarded, got %#v", gotQuality)
	}
	mediaTestCall(t, mediaG, mediaA, "/videos", "vid", []byte(`{"prompt":"wave","watermark":true}`), "application/json", 202)
	if gotWatermark != true {
		t.Fatalf("expected video watermark=true forwarded, got %#v", gotWatermark)
	}
}
