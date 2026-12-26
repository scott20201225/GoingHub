package main

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func TestCodeArtsCreditTrackerSettlesDelta(t *testing.T) {
	tracker := newCodeArtsCreditTracker()
	baseline := tracker.begin("acct", 100)
	usage := tracker.finish(baseline, 100.5, true, map[string]any{
		"prompt_tokens":     float64(10),
		"completion_tokens": float64(2),
	})
	if chatNumber(usage["credit"]) != 0.5 || usage["credit_source"] != "cumulative_delta" {
		t.Fatalf("credit=%v source=%v", usage["credit"], usage["credit_source"])
	}

	// An explicit upstream credit wins and is held as pending, so the next
	// cumulative sample cannot charge the same amount twice.
	baseline = tracker.begin("acct", 100.5)
	usage = tracker.finish(baseline, 0, false, map[string]any{"credit": 0.2})
	if chatNumber(usage["credit"]) != 0.2 {
		t.Fatalf("explicit credit=%v", usage["credit"])
	}
	baseline = tracker.begin("acct", 100.5)
	usage = tracker.finish(baseline, 100.7, true, map[string]any{
		"prompt_tokens": float64(1), "completion_tokens": float64(1),
	})
	if chatNumber(usage["credit"]) != 0 {
		t.Fatalf("explicit credit charged twice: %v", usage["credit"])
	}
}

func TestCodeArtsCreditTrackerConcurrentHighWater(t *testing.T) {
	tracker := newCodeArtsCreditTracker()
	first := tracker.begin("acct", 100)
	second := tracker.begin("acct", 100)
	start := make(chan struct{})
	results := make(chan map[string]any, 2)
	for _, baseline := range []*codeArtsCreditBaseline{first, second} {
		go func() {
			<-start
			results <- tracker.finish(baseline, 100.7, true, map[string]any{"completion_tokens": float64(1)})
		}()
	}
	close(start)
	total := chatNumber((<-results)["credit"]) + chatNumber((<-results)["credit"])
	if total != 0.7 {
		t.Fatalf("concurrent total=%v, want 0.7", total)
	}
}

func TestCodeArtsCreditUsedSignedGET(t *testing.T) {
	var calls atomic.Int32
	stats := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/snap-manager/v1/statistics/plugin" || r.Method != http.MethodGet {
			t.Errorf("unexpected stats request %s %s", r.Method, r.URL.Path)
		}
		if r.Header.Get("Agent-Type") != "PromptCenter" || r.Header.Get("X-Language") != "zh-cn" {
			t.Errorf("missing post-sign headers")
		}
		calls.Add(1)
		_ = json.NewEncoder(w).Encode(map[string]any{
			"metrics": []any{map[string]any{
				"name":                  "usageTotalPackageCredit",
				"package_credit_used":   41.25,
				"package_credit_remain": 958.75,
			}},
		})
	}))
	defer stats.Close()
	t.Setenv("WB_CODEARTS_SNAP_MANAGER", stats.URL+"/snap-manager")
	g := &gateway{upstream: newUpstreamTransport()}
	defer g.upstream.CloseIdleConnections()
	account := dispatch.Account{
		UID: "acct", Signing: map[string]string{
			"access_key_id": "fixture-ak", "secret_access_key": "fixture-sk", "security_token": "fixture-token",
		},
	}
	used, ok := g.codeArtsCreditUsed(context.Background(), account)
	if !ok || used != 41.25 || calls.Load() != 1 {
		t.Fatalf("used=%v ok=%v calls=%d", used, ok, calls.Load())
	}
}

func TestDeepProviderRecordsFirstContent(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(map[bool]string{false: "nonstream", true: "stream"}[stream], func(t *testing.T) {
			g, account := providerFixture(t, "codearts", func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				io.WriteString(w, "data: {\"text\":\"hello\",\"prompt_tokens\":3,\"completion_tokens\":2}\n")
				io.WriteString(w, "data: {\"text\":\"[DONE]\",\"error_code\":\"0\"}\n")
			})
			timing := &providerTiming{start: time.Now().Add(-time.Millisecond)}
			body := providerInput(t, providerChatFixture)
			body["stream"] = stream
			req := httptest.NewRequest(http.MethodPost, "/", strings.NewReader("{}"))
			w := httptest.NewRecorder()
			usage, status, err := g.deepProvider(w, req, account, "chat", body, "glm", timing)
			if err != nil || status != http.StatusOK || timing.first <= 0 || timing.done.IsZero() {
				t.Fatalf("status=%d first=%v done=%v err=%v usage=%v", status, timing.first, timing.done, err, usage)
			}
		})
	}
}

func TestDeepProviderTimingOnlyCodeArts(t *testing.T) {
	g, account := providerFixture(t, "raccoon", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: {\"choices\":[{\"delta\":{\"content\":\"hello\"}}],\"usage\":{\"prompt_tokens\":3,\"completion_tokens\":2}}\n\n")
		io.WriteString(w, "data: [DONE]\n\n")
	})
	timing := &providerTiming{start: time.Now()}
	usage, status, err := g.deepProvider(httptest.NewRecorder(),
		httptest.NewRequest(http.MethodPost, "/", strings.NewReader("{}")),
		account, "chat", providerInput(t, providerChatFixture), "sn-model", timing)
	if err != nil || status != http.StatusOK || chatNumber(usage["completion_tokens"]) != 2 {
		t.Fatalf("status=%d err=%v usage=%v", status, err, usage)
	}
	if timing.first != 0 || !timing.done.IsZero() {
		t.Fatalf("raccoon timing changed by CodeArts patch: first=%v done=%v", timing.first, timing.done)
	}
}

func TestDeepProviderCodeArtsCumulativeCredit(t *testing.T) {
	var statsCalls atomic.Int32
	var afterSampleNanos atomic.Int64
	stats := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := statsCalls.Add(1)
		used := 100.0
		if n > 1 {
			afterSampleNanos.Store(time.Now().UnixNano())
			used = 100.25
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"metrics": []any{map[string]any{
				"name": "usageTotalPackageCredit", "package_credit_used": used,
			}},
		})
	}))
	defer stats.Close()
	t.Setenv("WB_CODEARTS_SNAP_MANAGER", stats.URL+"/snap-manager")

	g, account := providerFixture(t, "codearts", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: {\"text\":\"hello\",\"prompt_tokens\":3,\"completion_tokens\":2}\n")
		io.WriteString(w, "data: {\"text\":\"[DONE]\",\"error_code\":\"0\"}\n")
	})
	g.deep = &deepEngine{codeArtsCredit: newCodeArtsCreditTracker()}
	timing := &providerTiming{start: time.Now()}
	usage, status, err := g.deepProvider(httptest.NewRecorder(),
		httptest.NewRequest(http.MethodPost, "/", strings.NewReader("{}")),
		account, "chat", providerInput(t, providerChatFixture), "glm", timing)
	if err != nil || status != http.StatusOK || chatNumber(usage["credit"]) != 0.25 {
		t.Fatalf("status=%d err=%v usage=%v calls=%d", status, err, usage, statsCalls.Load())
	}
	if timing.done.IsZero() || timing.done.UnixNano() > afterSampleNanos.Load() {
		t.Fatalf("generation deadline includes post-request sample: done=%v sample=%v", timing.done, time.Unix(0, afterSampleNanos.Load()))
	}
}

func TestDeepProviderCreditBaselineTimeoutDoesNotBlockChat(t *testing.T) {
	previous := codeArtsCreditSampleTimeout
	codeArtsCreditSampleTimeout = 25 * time.Millisecond
	t.Cleanup(func() { codeArtsCreditSampleTimeout = previous })

	stats := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		<-r.Context().Done()
	}))
	defer stats.Close()
	t.Setenv("WB_CODEARTS_SNAP_MANAGER", stats.URL+"/snap-manager")
	g, account := providerFixture(t, "codearts", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: {\"text\":\"hello\",\"prompt_tokens\":3,\"completion_tokens\":2}\n")
		io.WriteString(w, "data: {\"text\":\"[DONE]\",\"error_code\":\"0\"}\n")
	})
	g.deep = &deepEngine{codeArtsCredit: newCodeArtsCreditTracker()}
	started := time.Now()
	usage, status, err := g.deepProvider(httptest.NewRecorder(),
		httptest.NewRequest(http.MethodPost, "/", strings.NewReader("{}")),
		account, "chat", providerInput(t, providerChatFixture), "glm")
	if err != nil || status != http.StatusOK || chatNumber(usage["completion_tokens"]) != 2 {
		t.Fatalf("status=%d err=%v usage=%v", status, err, usage)
	}
	if elapsed := time.Since(started); elapsed > time.Second {
		t.Fatalf("credit baseline blocked chat for %v", elapsed)
	}
}

func TestDeepProviderExplicitCreditSkipsPostSample(t *testing.T) {
	var statsCalls atomic.Int32
	stats := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		statsCalls.Add(1)
		_ = json.NewEncoder(w).Encode(map[string]any{
			"metrics": []any{map[string]any{
				"name": "usageTotalPackageCredit", "package_credit_used": 100.0,
			}},
		})
	}))
	defer stats.Close()
	t.Setenv("WB_CODEARTS_SNAP_MANAGER", stats.URL+"/snap-manager")
	g, account := providerFixture(t, "codearts", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: {\"text\":\"hello\",\"prompt_tokens\":3,\"completion_tokens\":2,\"credit\":0.2}\n")
		io.WriteString(w, "data: {\"text\":\"[DONE]\",\"error_code\":\"0\"}\n")
	})
	g.deep = &deepEngine{codeArtsCredit: newCodeArtsCreditTracker()}
	usage, status, err := g.deepProvider(httptest.NewRecorder(),
		httptest.NewRequest(http.MethodPost, "/", strings.NewReader("{}")),
		account, "chat", providerInput(t, providerChatFixture), "glm")
	if err != nil || status != http.StatusOK || chatNumber(usage["credit"]) != 0.2 || statsCalls.Load() != 1 {
		t.Fatalf("status=%d err=%v usage=%v calls=%d", status, err, usage, statsCalls.Load())
	}
}

func TestClientAbortOverridesCompletedUsage(t *testing.T) {
	usage := map[string]any{"prompt_tokens": float64(10), "completion_tokens": float64(2)}
	if clientAbortOverrides("completed", usage, true) {
		t.Fatal("completed response with usage was reclassified as client_aborted")
	}
	if !clientAbortOverrides("completed", nil, true) {
		t.Fatal("completed response without usage must still be abortable")
	}
	if !clientAbortOverrides("failed", usage, true) {
		t.Fatal("failed response must still be abortable")
	}
	if clientAbortOverrides("completed", usage, false) {
		t.Fatal("live context changed outcome")
	}
}

func TestDeepRowProviderDoneAndCreditSource(t *testing.T) {
	lease := &dispatch.Lease{Key: dispatch.Key{ID: "key"}, Account: dispatch.Account{UID: "account", Realm: "codearts"}}
	start := time.Now().Add(-3 * time.Second)
	done := start.Add(2 * time.Second)
	row := deepRow("req", lease, "model", "model", "chat", "completed", 200,
		map[string]any{"completion_tokens": float64(100), "credit": 0.25, "credit_source": "cumulative_delta"},
		start, 500*time.Millisecond, false, false, "", done)
	if row["elapsed_ms"] != int64(2000) || row["gen_ms"] != int64(1500) || row["tokens_per_sec"] != 66.67 {
		t.Fatalf("provider timing=%v", row)
	}
	if row["credit"] != 0.25 || row["credit_source"] != "cumulative_delta" {
		t.Fatalf("provider credit=%v", row)
	}
}
