package main

import (
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"strings"
	"testing"
	"time"
)

func historyGateway(t *testing.T) *gateway {
	t.Helper()
	g := new(gateway)
	t.Cleanup(func() {
		h := &g.history
		h.mu.Lock()
		defer h.mu.Unlock()
		if h.timer != nil {
			h.timer.Stop()
		}
		h.entries = nil
	})
	return g
}

func TestHistoryRoundTrip(t *testing.T) {
	const src = `data: {"choices":[{"delta":{"content":"answer"},"finish_reason":"stop"}]}

data: [DONE]

`
	for _, stream := range []bool{true, false} {
		t.Run(fmt.Sprint(stream), func(t *testing.T) {
			g := historyGateway(t)
			body := protocolObject{"store": true, "input": "first", "stream": stream, "instructions": "private instructions"}
			p, err := deepProtocol("responses", body, "mock", "")
			if err != nil {
				t.Fatal(err)
			}
			out, err := translateNative(p, strings.NewReader(src), func(frame []byte) error {
				g.observeHistory("A", body, frame)
				return nil
			})
			if err != nil || len(g.history.entries) != 0 {
				t.Fatal("premature storage", err)
			}
			if stream {
				g.observeHistory("A", body, out.Final)
			} else {
				g.rememberHistory("A", body, out.Final)
			}
			if len(g.history.entries) != 1 {
				t.Fatal("missing snapshot", string(out.Final))
			}
			id := g.history.entries[0].id
			req := protocolObject{"previous_response_id": id, "input": "next", "store": false}
			if _, err := g.resumeHistory("B", req); err != errPreviousResponse {
				t.Fatal("key crossed")
			}
			expanded, err := g.resumeHistory("A", req)
			if err != nil || expanded["previous_response_id"] != nil || req["input"] != "next" {
				t.Fatal(expanded, err)
			}
			plan, err := deepProtocol("responses", expanded, "mock", "new instructions")
			if err != nil {
				t.Fatal(err)
			}
			msgs := chatList(protocolTestBody(t, string(plan.Upstream.Body))["messages"])
			if len(msgs) != 4 || chatMap(msgs[0])["content"] != "new instructions" || chatMap(msgs[1])["content"] != "first" || chatMap(msgs[2])["content"] != "answer" || chatMap(msgs[3])["content"] != "next" {
				t.Fatal(msgs)
			}
			chatMap(chatList(expanded["input"])[0])["content"] = "tampered"
			again, _ := g.resumeHistory("A", req)
			if chatMap(chatList(again["input"])[0])["content"] != "first" {
				t.Fatal("mutable snapshot")
			}
			g.rememberHistory("A", again, []byte(`{"id":"hidden","output":[{}],"status":"completed"}`))
			g.observeHistory("A", again, []byte(`data: {"type":"response.completed","response":{"id":"hidden","output":[{}],"status":"completed"}}`))
			if len(g.history.entries) != 1 {
				t.Fatal("store false retained")
			}
		})
	}
}

func TestHistoryToolsAndBranching(t *testing.T) {
	g := historyGateway(t)
	body := protocolObject{"input": "first"}
	g.rememberHistory("key", body, []byte(`{"id":"one","status":"completed","output":[{"type":"function_call","call_id":"a","name":"read","arguments":"{}"}]}`))
	next, err := g.resumeHistory("key", protocolTestBody(t, `{"previous_response_id":"one","input":[{"type":"function_call_output","call_id":"a","output":"ok"}]}`))
	if err != nil {
		t.Fatal(err)
	}
	p, err := deepProtocol("responses", next, "mock", "")
	if err != nil {
		t.Fatal(err)
	}
	msgs := chatList(protocolTestBody(t, string(p.Upstream.Body))["messages"])
	if len(msgs) != 3 || chatMap(msgs[2])["tool_call_id"] != "a" {
		t.Fatal(msgs)
	}
	g.rememberHistory("key", next, []byte(`{"id":"two","status":"completed","output":[{"type":"message","role":"assistant","content":"done"}]}`))
	for id, want := range map[string]int{"one": 3, "two": 5} {
		branch, err := g.resumeHistory("key", protocolObject{"previous_response_id": id, "input": "more"})
		if err != nil || len(chatList(branch["input"])) != want {
			t.Fatal(branch, err)
		}
	}
}

func TestHistoryBoundaries(t *testing.T) {
	g := historyGateway(t)
	body := protocolObject{"input": "q"}
	for _, status := range []string{"failed", "incomplete", "in_progress"} {
		g.rememberHistory("A", body, []byte(fmt.Sprintf(`{"id":"bad","status":%q,"output":[{}]}`, status)))
	}
	g.observeHistory("A", body, []byte(`data: {"type":"response.failed","response":{"id":"bad","status":"completed","output":[{}]}}`))
	if len(g.history.entries) != 0 {
		t.Fatal("saved non-completed response")
	}
	h := &g.history
	key := sha256.Sum256([]byte("A"))
	h.put(key, "oversized", make([]byte, historyMaxEntry+1))
	if h.size != 0 {
		t.Fatal("oversized entry retained")
	}
	snapshot, _ := json.Marshal([]any{"first"})
	h.put(sha256.Sum256([]byte("B")), "0", snapshot)
	for i := 0; i <= historyPerKey; i++ {
		h.put(key, fmt.Sprint(i), snapshot)
	}
	if h.get(key, "0") != nil || h.get(key, "1") == nil || len(h.entries) != historyPerKey+1 {
		t.Fatal("wrong key evicted")
	}
	h.mu.Lock()
	h.entries[0].expires = time.Now().Add(-time.Second)
	h.mu.Unlock()
	if _, err := g.resumeHistory("B", protocolObject{"previous_response_id": "0", "input": "more"}); err != errPreviousResponse {
		t.Fatal("expired snapshot readable")
	}
	if h.size != historyPerKey*len(snapshot) {
		t.Fatal("retained expired bytes")
	}
}
