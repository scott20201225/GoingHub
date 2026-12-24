package main

import (
	"fmt"
	"strings"
	"testing"
)

// buildPayload builds a chat payload with one system message followed by n
// alternating user/assistant messages of roughly size bytes each.
func buildPayload(system string, n, size int) providerObject {
	msgs := []any{providerObject{"role": "system", "content": system}}
	for i := 0; i < n; i++ {
		role := "user"
		if i%2 == 1 {
			role = "assistant"
		}
		msgs = append(msgs, providerObject{"role": role, "content": strings.Repeat("数", size)})
	}
	return providerObject{"messages": msgs, "model": "m"}
}

func TestTrimLeavesSmallPayloadAlone(t *testing.T) {
	p := buildPayload("sys", 5, 100)
	before := payloadSize(p)
	trimmed, dropped := trimProviderPayload(p)
	if trimmed || dropped != 0 {
		t.Fatalf("small payload was trimmed: trimmed=%v dropped=%d", trimmed, dropped)
	}
	if payloadSize(p) != before {
		t.Fatalf("small payload size changed: %d -> %d", before, payloadSize(p))
	}
}

func TestTrimShrinksOversizedPayload(t *testing.T) {
	p := buildPayload("sys", 1400, 3000) // ~12.6 MB of CJK text
	before := payloadSize(p)
	if before <= maxProviderBytes {
		t.Fatalf("test payload not over budget: %d", before)
	}
	trimmed, dropped := trimProviderPayload(p)
	if !trimmed || dropped <= 0 {
		t.Fatalf("oversized payload not trimmed: trimmed=%v dropped=%d", trimmed, dropped)
	}
	after := payloadSize(p)
	if after > maxProviderBytes {
		t.Fatalf("payload still over budget after trim: %d > %d", after, maxProviderBytes)
	}
	if dropped >= 1400 {
		t.Fatalf("dropped too many messages: %d", dropped)
	}
}

func TestTrimKeepsSystemMessages(t *testing.T) {
	p := buildPayload("SYSTEM-INSTRUCTIONS", 1400, 3000)
	trimProviderPayload(p)
	msgs := p["messages"].([]any)
	first := chatMap(msgs[0])
	if chatString(first["role"]) != "system" || chatString(first["content"]) != "SYSTEM-INSTRUCTIONS" {
		t.Fatalf("system message lost or altered: %#v", first)
	}
}

func TestTrimKeepsNewestMessage(t *testing.T) {
	p := buildPayload("sys", 1400, 3000)
	// Mark the newest message so we can find it after trimming.
	msgs := p["messages"].([]any)
	last := chatMap(msgs[len(msgs)-1])
	last["content"] = "NEWEST-TURN-MARKER"
	trimProviderPayload(p)
	out := p["messages"].([]any)
	got := chatString(chatMap(out[len(out)-1])["content"])
	if got != "NEWEST-TURN-MARKER" {
		t.Fatalf("newest message lost: got %q", got)
	}
}

func TestTrimNeverSplitsAMessage(t *testing.T) {
	// One enormous message must be left whole; the function must report no
	// trim rather than emit half a message.
	huge := providerObject{
		"messages": []any{
			providerObject{"role": "system", "content": "sys"},
			providerObject{"role": "user", "content": strings.Repeat("x", maxProviderBytes+1024)},
		},
		"model": "m",
	}
	before := payloadSize(huge)
	trimmed, dropped := trimProviderPayload(huge)
	if trimmed || dropped != 0 {
		t.Fatalf("single oversized message should not be trimmed: trimmed=%v dropped=%d", trimmed, dropped)
	}
	if payloadSize(huge) != before {
		t.Fatalf("payload mutated: %d -> %d", before, payloadSize(huge))
	}
}

func TestTrimRepairsOrphanToolResults(t *testing.T) {
	// Build a long tool-call conversation that will definitely be trimmed, then
	// assert no `role:"tool"` message survives without its owning assistant
	// tool_calls entry.
	var msgs []any
	msgs = append(msgs, providerObject{"role": "system", "content": "sys"})
	for i := 0; i < 500; i++ {
		id := fmt.Sprintf("call_%d", i)
		msgs = append(msgs, providerObject{
			"role":    "assistant",
			"content": nil,
			"tool_calls": []any{providerObject{
				"id": id, "type": "function",
				"function": providerObject{"name": "f", "arguments": "{}"},
			}},
		})
		msgs = append(msgs, providerObject{
			"role": "tool", "tool_call_id": id,
			"content": strings.Repeat("结", 8000), // ~24 KB each, total ~12 MB
		})
	}
	p := providerObject{"messages": msgs, "model": "m"}
	trimmed, _ := trimProviderPayload(p)
	if !trimmed {
		t.Fatalf("expected a trim for an oversized tool conversation")
	}
	out := p["messages"].([]any)
	owned := map[string]bool{}
	for _, v := range out {
		m := chatMap(v)
		if chatString(m["role"]) != "assistant" {
			continue
		}
		for _, c := range chatList(m["tool_calls"]) {
			owned[chatString(chatMap(c)["id"])] = true
		}
	}
	for _, v := range out {
		m := chatMap(v)
		if chatString(m["role"]) != "tool" {
			continue
		}
		id := chatString(m["tool_call_id"])
		if id != "" && !owned[id] {
			t.Fatalf("orphan tool result survived: %s", id)
		}
	}
}

func TestTrimReportsWhenFloorDoesNotFit(t *testing.T) {
	// Four huge messages: even the minimum keep-set exceeds the budget, so the
	// function must leave the payload alone and let the caller error out.
	var msgs []any
	msgs = append(msgs, providerObject{"role": "system", "content": "sys"})
	for i := 0; i < 4; i++ {
		msgs = append(msgs, providerObject{"role": "user", "content": strings.Repeat("x", 4<<20)})
	}
	p := providerObject{"messages": msgs, "model": "m"}
	trimmed, dropped := trimProviderPayload(p)
	if trimmed || dropped != 0 {
		t.Fatalf("floor case should not trim: trimmed=%v dropped=%d", trimmed, dropped)
	}
}

func TestTrimChatBodyRepairsOrphanToolPairs(t *testing.T) {
	// Chat messages: keeping 5 non-pinned messages exceeds budget, so trimTail
	// drops the first non-pinned assistant tool_call and keeps its tool result.
	msgs := []any{
		providerObject{"role": "system", "content": "sys"},
		providerObject{"role": "assistant", "content": strings.Repeat("a", 3<<20), "tool_calls": []any{
			providerObject{"id": "call_boundary", "type": "function", "function": providerObject{"name": "f", "arguments": "{}"}},
		}},
		providerObject{"role": "tool", "tool_call_id": "call_boundary", "content": strings.Repeat("t", 3<<20)},
		providerObject{"role": "user", "content": strings.Repeat("u", 2500<<10)},
		providerObject{"role": "assistant", "content": strings.Repeat("b", 2500<<10)},
		providerObject{"role": "user", "content": "tail"},
	}
	body := map[string]any{"model": "m", "messages": msgs}
	trimmed, dropped := trimChatBody(body)
	if !trimmed || dropped != 1 {
		t.Fatalf("expected boundary trim: trimmed=%v dropped=%d", trimmed, dropped)
	}
	for _, v := range body["messages"].([]any) {
		m := chatMap(v)
		if chatString(m["role"]) == "tool" {
			t.Fatalf("orphan chat tool result survived trim: %#v", m)
		}
	}

	// Responses input: same boundary drop between function_call and
	// function_call_output must remove the orphan function_call_output.
	input := []any{
		providerObject{"type": "function_call", "call_id": "call_r", "name": "f", "arguments": strings.Repeat("a", 3<<20)},
		providerObject{"type": "function_call_output", "call_id": "call_r", "output": strings.Repeat("t", 3<<20)},
		providerObject{"role": "user", "content": strings.Repeat("u", 2500<<10)},
		providerObject{"type": "message", "role": "assistant", "content": strings.Repeat("b", 2500<<10)},
		providerObject{"role": "user", "content": "tail"},
	}
	respBody := map[string]any{"model": "m", "input": input}
	trimmed, dropped = trimChatBody(respBody)
	if !trimmed || dropped != 1 {
		t.Fatalf("expected responses boundary trim: trimmed=%v dropped=%d", trimmed, dropped)
	}
	for _, v := range respBody["input"].([]any) {
		m := chatMap(v)
		if chatString(m["type"]) == "function_call_output" || chatString(m["type"]) == "function_call" {
			t.Fatalf("orphan responses tool item survived trim: %#v", m)
		}
	}
}

func TestRepairToolPairingResponsesAndAnthropic(t *testing.T) {
	// Responses: keep surviving custom_tool_call pair, drop orphan output.
	respItems := []any{
		providerObject{"type": "custom_tool_call", "call_id": "ok", "name": "f", "input": "{}"},
		providerObject{"type": "custom_tool_call_output", "call_id": "ok", "output": "kept"},
		providerObject{"type": "function_call_output", "call_id": "orphan", "output": "drop"},
	}
	gotResp := repairToolPairing(respItems)
	if len(gotResp) != 2 || chatString(chatMap(gotResp[1])["call_id"]) != "ok" {
		t.Fatalf("responses pairing repair=%#v", gotResp)
	}

	// Anthropic: keep owned tool_result, strip orphan block; drop message with
	// only orphan blocks; preserve accompanying text in mixed content.
	anthMsgs := []any{
		providerObject{"role": "assistant", "content": []any{
			providerObject{"type": "tool_use", "id": "tu_ok", "name": "f", "input": map[string]any{}},
		}},
		providerObject{"role": "user", "content": []any{
			providerObject{"type": "tool_result", "tool_use_id": "tu_ok", "content": "kept"},
			providerObject{"type": "tool_result", "tool_use_id": "tu_orphan", "content": "drop"},
			providerObject{"type": "text", "text": "keep-me"},
		}},
		providerObject{"role": "user", "content": []any{
			providerObject{"type": "tool_result", "tool_use_id": "tu_only_orphan", "content": "drop-msg"},
		}},
	}
	gotAnth := repairToolPairing(anthMsgs)
	if len(gotAnth) != 2 {
		t.Fatalf("anthropic pairing repair len=%d: %#v", len(gotAnth), gotAnth)
	}
	blocks := chatList(chatMap(gotAnth[1])["content"])
	if len(blocks) != 2 || chatString(chatMap(blocks[1])["type"]) != "text" {
		t.Fatalf("mixed anthropic content not preserved: %#v", blocks)
	}
}
