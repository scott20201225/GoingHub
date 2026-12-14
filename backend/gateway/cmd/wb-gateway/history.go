package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"maps"
	"sync"
	"time"
)

const (
	historyTTL        = 30 * time.Minute
	historyMaxEntries = 512
	historyPerKey     = 64
	historyMaxBytes   = 32 << 20
	historyMaxEntry   = 2 << 20
)

var errPreviousResponse = errors.New("previous_response_id not found or expired")

// Store immutable JSON snapshots of input + output only. Request-level
// instructions, credentials and tool definitions are not inherited.
type historyEntry struct {
	owner   [32]byte
	id      string
	expires time.Time
	data    []byte
}

type responseHistory struct {
	mu      sync.Mutex
	entries []historyEntry // oldest first, bounded FIFO
	size    int
	timer   *time.Timer
}

func (h *responseHistory) remove(i int) {
	h.size -= len(h.entries[i].data)
	copy(h.entries[i:], h.entries[i+1:])
	last := len(h.entries) - 1
	h.entries[last] = historyEntry{}
	h.entries = h.entries[:last]
}

func (h *responseHistory) prune(now time.Time) {
	for len(h.entries) > 0 && !h.entries[0].expires.After(now) {
		h.remove(0)
	}
}

// A single timer also releases expired snapshots when the gateway is idle.
func (h *responseHistory) expire() {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.prune(time.Now())
	if len(h.entries) == 0 {
		h.timer = nil
		return
	}
	h.timer.Reset(time.Until(h.entries[0].expires))
}

func (h *responseHistory) put(owner [32]byte, id string, data []byte) {
	if len(data) > historyMaxEntry {
		return
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	now := time.Now()
	h.prune(now)
	count, oldest := 0, -1
	for i, e := range h.entries {
		if e.owner != owner {
			continue
		}
		if e.id == id {
			return
		}
		if oldest < 0 {
			oldest = i
		}
		count++
	}
	if count >= historyPerKey {
		h.remove(oldest)
	}
	for len(h.entries) >= historyMaxEntries || h.size+len(data) > historyMaxBytes {
		h.remove(0)
	}
	h.entries = append(h.entries, historyEntry{owner, id, now.Add(historyTTL), data})
	h.size += len(data)
	if h.timer == nil {
		h.timer = time.AfterFunc(historyTTL, h.expire)
	}
}

func (h *responseHistory) get(owner [32]byte, id string) []byte {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.prune(time.Now())
	for i := len(h.entries) - 1; i >= 0; i-- {
		e := h.entries[i]
		if e.owner == owner && e.id == id {
			return e.data
		}
	}
	return nil
}

func historyInput(v any) []any {
	if s, ok := v.(string); ok {
		return []any{protocolObject{"role": "user", "content": s}}
	}
	return chatList(v)
}

func (g *gateway) resumeHistory(secret string, body map[string]any) (map[string]any, error) {
	if body["previous_response_id"] == nil {
		return body, nil
	}
	id := chatString(body["previous_response_id"])
	if secret == "" || id == "" || len(id) > 256 {
		return nil, errPreviousResponse
	}
	data := g.history.get(sha256.Sum256([]byte(secret)), id)
	var past []any
	if len(data) == 0 || json.Unmarshal(data, &past) != nil {
		return nil, errPreviousResponse
	}
	current := historyInput(body["input"])
	if len(current) == 0 {
		return nil, errProtocolInput
	}
	expanded := maps.Clone(body)
	delete(expanded, "previous_response_id")
	expanded["input"] = append(past, current...)
	return expanded, nil
}

func (g *gateway) rememberHistory(secret string, body map[string]any, final []byte) {
	if secret == "" || (body["store"] != nil && body["store"] != true) || len(final) > historyMaxEntry {
		return
	}
	var resp struct {
		ID     string
		Status string
		Object string
		Output []json.RawMessage
	}
	if json.Unmarshal(final, &resp) != nil || resp.Status != "completed" || resp.ID == "" || len(resp.ID) > 256 || (resp.Object != "" && resp.Object != "response") || len(resp.Output) == 0 {
		return
	}
	var items []any
	for _, item := range historyInput(body["input"]) {
		if chatMap(item)["type"] != "additional_tools" {
			items = append(items, item)
		}
	}
	if len(items) == 0 {
		return
	}
	for _, item := range resp.Output {
		items = append(items, item)
	}
	data, err := json.Marshal(items)
	if err == nil {
		g.history.put(sha256.Sum256([]byte(secret)), resp.ID, data)
	}
}

// The native Responses translator emits complete SSE frames. Never accumulate
// deltas or publish a partially translated, failed or incomplete response.
func (g *gateway) observeHistory(secret string, body map[string]any, frame []byte) {
	if secret == "" || body["store"] == false || len(frame) > historyMaxEntry {
		return
	}
	if !bytes.Contains(frame, []byte("response.completed")) {
		return
	}
	for _, line := range bytes.Split(frame, []byte("\n")) {
		payload, ok := bytes.CutPrefix(line, []byte("data:"))
		if !ok {
			continue
		}
		var event struct {
			Type     string
			Response json.RawMessage
		}
		if json.Unmarshal(payload, &event) == nil && event.Type == "response.completed" {
			g.rememberHistory(secret, body, event.Response)
		}
	}
}
