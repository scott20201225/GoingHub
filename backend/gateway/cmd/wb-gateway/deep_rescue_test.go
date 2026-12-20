package main

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func TestIsChannelRejection(t *testing.T) {
	cases := []struct {
		status int
		body   string
		want   bool
	}{
		{400, `{"code":"11-128","msg":"Illegal API invocation from an unapproved channel"}`, true},
		{403, `{"error":"unapproved channel detected"}`, true},
		{400, `{"code":11133,"msg":"Invalid request parameters"}`, false},
		{500, `{"code":"11-128"}`, false},
		{400, "", false},
	}
	for _, tc := range cases {
		if got := isChannelRejection(tc.status, []byte(tc.body)); got != tc.want {
			t.Fatalf("isChannelRejection(%d, %q) = %v, want %v", tc.status, tc.body, got, tc.want)
		}
	}
}

func TestApplyRescueStageSemanticsAndImmutability(t *testing.T) {
	longDesc := strings.Repeat("好", 150)
	base := map[string]any{
		"model": "glm-5.3",
		"messages": []any{
			map[string]any{"role": "system", "content": "SYS_A"},
			map[string]any{"role": "developer", "content": "DEV_B"},
			map[string]any{"role": "user", "content": "hello"},
		},
		"tools": []any{
			map[string]any{
				"type": "function",
				"function": map[string]any{
					"name":        "search",
					"description": longDesc,
				},
			},
		},
	}
	origJSON, _ := json.Marshal(base)

	// Stage 1: system/developer folded into first user message [Context] prefix, replaced with degraded prompt.
	s1 := applyRescueStage(base, 1)
	msgs1 := s1["messages"].([]any)
	if len(msgs1) != 2 {
		t.Fatalf("stage 1 expected 2 messages, got %d", len(msgs1))
	}
	if msgs1[0].(map[string]any)["content"] != rescueDegradedPrompt {
		t.Fatalf("stage 1 system prompt mismatch: %v", msgs1[0])
	}
	user1 := msgs1[1].(map[string]any)["content"].(string)
	if !strings.HasPrefix(user1, "[Context]\nSYS_A\n\nDEV_B\n\nhello") {
		t.Fatalf("stage 1 user content mismatch: %q", user1)
	}

	// Stage 2: system/developer stripped completely.
	s2 := applyRescueStage(base, 2)
	msgs2 := s2["messages"].([]any)
	if len(msgs2) != 2 || msgs2[1].(map[string]any)["content"] != "hello" {
		t.Fatalf("stage 2 unexpected messages: %#v", msgs2)
	}

	// Stage 3: strips system/developer, removes single-block [Context] wrapper, and compacts tool descriptions safely by rune count.
	singleCtx := map[string]any{
		"model": "glm-5.3",
		"messages": []any{
			map[string]any{"role": "system", "content": "SYS_A"},
			map[string]any{"role": "user", "content": "[Context]\nSYS_A\n\nhello"},
		},
		"tools": base["tools"],
	}
	s3 := applyRescueStage(singleCtx, 3)
	msgs3 := s3["messages"].([]any)
	if msgs3[1].(map[string]any)["content"] != "hello" {
		t.Fatalf("stage 3 failed to strip [Context] prefix: %#v", msgs3[1])
	}
	toolDesc := s3["tools"].([]any)[0].(map[string]any)["function"].(map[string]any)["description"].(string)
	if len([]rune(toolDesc)) != rescueToolDescMaxRunes {
		t.Fatalf("stage 3 expected compacted desc of %d runes, got %d", rescueToolDescMaxRunes, len([]rune(toolDesc)))
	}
	s3Base := applyRescueStage(base, 3)
	if len(s3Base["messages"].([]any)) != 2 || s3Base["messages"].([]any)[1].(map[string]any)["content"] != "hello" {
		t.Fatalf("stage 3 on base unexpected messages: %#v", s3Base["messages"])
	}

	// Base map must remain untouched.
	afterJSON, _ := json.Marshal(base)
	if string(origJSON) != string(afterJSON) {
		t.Fatalf("applyRescueStage mutated caller map:\norig=%s\nafter=%s", origJSON, afterJSON)
	}
}

func TestContentRescueMemoryLifecycle(t *testing.T) {
	now := time.Unix(1000, 0)
	mem := newContentRescueMemory(30*time.Minute, 2)
	if !mem.isEmpty() {
		t.Fatal("expected empty cache")
	}
	if !mem.remember("k1", 1, now) || !mem.remember("k2", 2, now) {
		t.Fatal("expected remember to succeed")
	}
	if mem.remember("k3", 99, now) {
		t.Fatal("expected invalid stage rejected")
	}
	// Touch k1 so k2 becomes LRU.
	if got := mem.get("k1", now.Add(time.Minute)); got != 1 {
		t.Fatalf("expected k1 stage 1, got %d", got)
	}
	mem.remember("k3", 3, now.Add(time.Minute))
	if got := mem.get("k2", now.Add(time.Minute)); got != 0 {
		t.Fatalf("expected k2 evicted by LRU, got %d", got)
	}
	if got := mem.get("k1", now.Add(31*time.Minute)); got != 0 {
		t.Fatalf("expected k1 expired after TTL, got %d", got)
	}
	mem.invalidate("k3")
	if !mem.isEmpty() {
		t.Fatalf("expected empty after invalidate, stats=%v", mem.stats(now.Add(2*time.Minute)))
	}
	mem.remember("k4", 2, now)
	mem.reset()
	if !mem.isEmpty() {
		t.Fatal("expected empty after reset")
	}
}

func TestDeepEngine11128RescueEscalateCacheAndInvalidate(t *testing.T) {
	var calls atomic.Int32
	var seenBodies []string
	var rejectCached atomic.Bool

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		seenBodies = append(seenBodies, string(raw))
		n := calls.Add(1)
		// Call 1: raw -> 400 / 11-128
		// Call 2: stage 1 -> 200 (cached as stage 1)
		// Call 3 (req 2): cached stage 1 -> 400 / 11-128 (invalidate cache!)
		// Call 4 (req 2): fallback raw -> 200
		if n == 1 || (n == 3 && rejectCached.Load()) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(400)
			_, _ = w.Write([]byte(`{"code":"11-128","msg":"Illegal API invocation from an unapproved channel"}`))
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(200)
		_, _ = w.Write([]byte("data: {\"id\":\"1\",\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"ok\"},\"finish_reason\":\"stop\"}],\"usage\":{\"prompt_tokens\":3,\"completion_tokens\":2,\"total_tokens\":5}}\n\ndata: [DONE]\n\n"))
	}))
	defer upstream.Close()

	g := newGateway(bootstrap{Token: "local", Epoch: "test", Internal: "http://127.0.0.1:1", NativeRoutes: []string{"chat"}})
	defer g.transport.CloseIdleConnections()
	defer g.upstream.CloseIdleConnections()
	g.deep = mediaEngine(t, mediaDB(t), "test")
	g.deep.standalone = true
	file := filepath.Join(t.TempDir(), "settings.json")
	p := &deepPolicy{Settings: file, Default: "cn"}
	p.Digest = saveAuthority(t, file, map[string]int{"limit": 2, "account": 2})
	p.Limit, p.AccountLimit, p.WaitMS = 2, 2, 5000
	p.Keys = []dispatch.Key{{Enabled: true, Secret: "deep-secret", ID: "key"}}
	p.Accounts = []dispatch.Account{{Enabled: true, UID: "account", Realm: "cn", URL: upstream.URL, Headers: map[string]string{"Authorization": "Bearer mock"}}}
	if !g.deep.install(p) {
		t.Fatal("install policy failed")
	}

	send := func() *httptest.ResponseRecorder {
		body := `{"model":"glm-5.3","messages":[{"role":"system","content":"SENSITIVE_SYS"},{"role":"user","content":"ping"}]}`
		req := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer deep-secret")
		req.Header.Set("Content-Type", "application/json")
		rec := httptest.NewRecorder()
		g.deepRequest(rec, req, "chat")
		return rec
	}

	// Request 1: raw fails 11-128 -> stage 1 succeeds -> stage 1 cached.
	rec1 := send()
	if rec1.Code != 200 {
		t.Fatalf("req1 expected 200 after stage 1 rescue, got %d body=%s", rec1.Code, rec1.Body.String())
	}
	if calls.Load() != 2 {
		t.Fatalf("req1 expected 2 upstream calls, got %d", calls.Load())
	}
	if !strings.Contains(seenBodies[1], "[Context]\\nSENSITIVE_SYS") {
		t.Fatalf("call 2 expected stage 1 [Context] prefix, got %s", seenBodies[1])
	}
	if g.deep.rescueCache().isEmpty() {
		t.Fatal("expected rescue cache populated after stage 1 success")
	}

	// Request 2: starts directly with cached stage 1, hits 11-128 -> invalidates cache -> falls back to raw -> succeeds.
	rejectCached.Store(true)
	rec2 := send()
	if rec2.Code != 200 {
		t.Fatalf("req2 expected 200 after cache invalidation fallback, got %d body=%s", rec2.Code, rec2.Body.String())
	}
	if calls.Load() != 4 {
		t.Fatalf("req2 expected total 4 upstream calls, got %d", calls.Load())
	}
	if !strings.Contains(seenBodies[2], "[Context]\\nSENSITIVE_SYS") {
		t.Fatalf("call 3 expected cached stage 1 body, got %s", seenBodies[2])
	}
	if strings.Contains(seenBodies[3], "[Context]\\nSENSITIVE_SYS") || !strings.Contains(seenBodies[3], "SENSITIVE_SYS") {
		t.Fatalf("call 4 expected raw fallback body, got %s", seenBodies[3])
	}
	if !g.deep.rescueCache().isEmpty() {
		t.Fatal("expected stale rescue cache entry invalidated")
	}
}
