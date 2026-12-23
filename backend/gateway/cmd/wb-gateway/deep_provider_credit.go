package main

import (
	"context"
	"encoding/json"
	"io"
	"math"
	"net/http"
	"os"
	"strings"
	"sync"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

// CodeArts reports token usage but not a per-request credit value. The account
// API exposes a cumulative used-credit counter; settle the delta after each
// request, using an account-wide high-water mark so overlapping requests never
// count the same charge twice. This mirrors wb_codearts.finish_credit_sample.
const defaultCodeArtsSnapHost = "https://snap-access.cn-north-4.myhuaweicloud.com"

// A variable keeps the timeout short in regression tests. Production always
// uses five seconds, matching Python's fetch_account_info(timeout=5.0).
var codeArtsCreditSampleTimeout = 5 * time.Second

type codeArtsMetric struct {
	Name string  `json:"name"`
	Used float64 `json:"package_credit_used"`
}

func codeArtsSnapManager() string {
	if value := strings.TrimSpace(os.Getenv("WB_CODEARTS_SNAP_MANAGER")); value != "" {
		return strings.TrimRight(value, "/")
	}
	host := strings.TrimSpace(os.Getenv("WB_CODEARTS_SNAP_HOST"))
	if host == "" {
		host = defaultCodeArtsSnapHost
	}
	return strings.TrimRight(host, "/") + "/snap-manager"
}

func (g *gateway) codeArtsCreditUsed(ctx context.Context, account dispatch.Account) (float64, bool) {
	if strings.TrimSpace(account.Signing["access_key_id"]) == "" ||
		strings.TrimSpace(account.Signing["secret_access_key"]) == "" ||
		strings.TrimSpace(account.Signing["security_token"]) == "" {
		return 0, false
	}
	ctx, ok := withUpstreamProxy(ctx, account.Proxy)
	if !ok {
		return 0, false
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet,
		codeArtsSnapManager()+"/v1/statistics/plugin", nil)
	if err != nil {
		return 0, false
	}
	req.Header.Set("Content-Type", "application/json")
	if err := providerSign(req, nil, account.Signing,
		time.Now().UTC().Format("20060102T150405Z")); err != nil {
		return 0, false
	}
	// These headers are intentionally added after signing. Huawei rejects
	// them when they enter SignedHeaders.
	req.Header.Set("Agent-Type", "PromptCenter")
	req.Header.Set("X-Language", "zh-cn")
	req.Header.Set("Accept", "application/json")

	transport := g.upstream
	temporary := false
	if transport == nil {
		transport = newUpstreamTransport()
		temporary = true
	}
	if temporary {
		defer transport.CloseIdleConnections()
	}
	res, err := transport.RoundTrip(req)
	if err != nil {
		return 0, false
	}
	defer res.Body.Close()
	if res.StatusCode != http.StatusOK {
		return 0, false
	}
	raw, err := io.ReadAll(io.LimitReader(res.Body, 1<<20))
	if err != nil {
		return 0, false
	}
	var doc struct {
		Metrics []codeArtsMetric `json:"metrics"`
	}
	if json.Unmarshal(raw, &doc) != nil {
		return 0, false
	}
	for _, metric := range doc.Metrics {
		if metric.Name == "usageTotalPackageCredit" {
			return metric.Used, true
		}
	}
	return 0, false
}

type codeArtsCreditBaseline struct {
	uid       string
	ready     bool
	finalized bool
}

type codeArtsCreditState struct {
	settled  float64
	pending  float64
	ready    bool
	inflight int
}

type codeArtsCreditTracker struct {
	mu       sync.Mutex
	accounts map[string]*codeArtsCreditState
}

func newCodeArtsCreditTracker() *codeArtsCreditTracker {
	return &codeArtsCreditTracker{accounts: make(map[string]*codeArtsCreditState)}
}

func (t *codeArtsCreditTracker) begin(uid string, used float64) *codeArtsCreditBaseline {
	if t == nil {
		return nil
	}
	t.mu.Lock()
	defer t.mu.Unlock()
	state := t.accounts[uid]
	if state == nil {
		state = &codeArtsCreditState{}
		t.accounts[uid] = state
	}
	state.inflight++
	// A package renewal can reset the cumulative counter. Only adopt the lower
	// value when this is the only request in flight, so a stale sample cannot
	// erase charges from an overlapping request.
	if !state.ready || (used < state.settled && state.inflight == 1) {
		state.settled = used
		state.pending = 0
		state.ready = true
	}
	return &codeArtsCreditBaseline{uid: uid, ready: true}
}

// finish is idempotent per call. It receives the post-request cumulative used
// value; when the upstream returned an explicit credit, that value wins and is
// recorded as pending so a later cumulative sample does not charge it twice.
func (t *codeArtsCreditTracker) finish(baseline *codeArtsCreditBaseline, after float64, afterOK bool, usage map[string]any) map[string]any {
	if t == nil || baseline == nil || !baseline.ready {
		return usage
	}
	if baseline.finalized {
		return usage
	}
	baseline.finalized = true
	t.mu.Lock()
	defer t.mu.Unlock()
	state := t.accounts[baseline.uid]
	if state == nil {
		return usage
	}
	if state.inflight > 0 {
		state.inflight--
	}
	if usage == nil {
		return usage
	}
	explicit := chatNumber(usage["credit"])
	if explicit > 0 {
		state.pending += explicit
		return usage
	}
	if !afterOK || !state.ready || after < state.settled {
		return usage
	}
	unaccounted := after - state.settled
	pending := state.pending
	delta := unaccounted
	if unaccounted >= pending {
		delta = unaccounted - pending
		state.pending = 0
	}
	state.settled = after
	if delta <= 0 {
		return usage
	}
	out := make(map[string]any, len(usage)+2)
	for key, value := range usage {
		out[key] = value
	}
	out["credit"] = math.Round(delta*10000) / 10000
	out["credit_source"] = "cumulative_delta"
	return out
}
