package main

// Request-body trimming for the deep provider path (CodeArts / raccoon).
//
// PATCHED-BY-OPS (2026-12-15). Ported from the 2.2.7 Python gateway
// (`wb_codearts._trim_messages_to_budget`), which has been running in
// production since 2026-12-09.
//
// Why this exists: CodeArts has no server-side conversation state, so every
// turn resends the whole history. Once a session grows past ~10.4 MB the
// upstream answers the opaque
//
//	The request param is invalid, Please check it
//
// and the client sees `provider_code=400 reason=invalid_request
// retryable=false`. Measured on this deployment 2026-12-09, same session,
// adjacent turns:
//
//	10,370,587 bytes -> 200
//	10,551,286 bytes -> 400
//
// so the boundary sits between 10.37 and 10.55 MB. 10.2 MB keeps a safety
// margin under the smallest size proven to fail.
//
// Note this is a *byte* limit, not a token limit: the failing request carried
// only ~191k prompt tokens, far below the 1,048,576 context window. Byte
// volume and token volume are independent dimensions.

import (
	"encoding/json"
	"log"
)

const (
	// maxProviderBytes is the serialized payload size the upstream tolerates.
	// See the file comment for the measurements that produced this number.
	maxProviderBytes = 10_200_000 // 10.2 MB

	// minKeepMessages is the floor for a trimmed conversation. Below this the
	// request is not worth sending: either the budget is impossibly small or a
	// single message dominates, and truncating further would strip the live
	// turn. When even the floor does not fit the caller reports a readable
	// error instead.
	minKeepMessages = 4
)

// payloadSize returns the UTF-8 byte length of the JSON encoding that will be
// sent upstream. json.Marshal with escapeHTML disabled matches the encoder
// used at the wire boundary closely enough for a size guard (and is what the
// Python implementation measured against).
func payloadSize(payload providerObject) int {
	raw, err := marshalProvider(payload)
	if err != nil {
		return 0
	}
	return len(raw)
}

// marshalProvider encodes without HTML escaping so the byte count matches what
// the request body actually contains (Go's default would expand <, > and & in
// message text and overstate the size).
func marshalProvider(payload providerObject) ([]byte, error) {
	var buf writeBuffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(payload); err != nil {
		return nil, err
	}
	raw := buf.bytes()
	// Encode appends a newline; the wire body does not include it.
	if n := len(raw); n > 0 && raw[n-1] == '\n' {
		raw = raw[:n-1]
	}
	return raw, nil
}

// writeBuffer is a minimal io.Writer so we do not allocate a bytes.Buffer
// twice per size probe.
type writeBuffer struct{ b []byte }

func (w *writeBuffer) Write(p []byte) (int, error) {
	w.b = append(w.b, p...)
	return len(p), nil
}

func (w *writeBuffer) bytes() []byte { return w.b }

// trimProviderPayload drops the oldest whole messages until the serialized
// payload fits maxProviderBytes.
//
// Rules (kept identical to the Python original so behaviour does not drift):
//   - messages are dropped whole, never split;
//   - leading system messages are never dropped (they carry the agent
//     instructions);
//   - the newest messages are kept;
//   - at least minKeepMessages survive unless the payload already fits;
//   - tool pairing is repaired afterwards: a `role:"tool"` message whose
//     tool_call_id no longer has an owning assistant `tool_calls` entry is
//     dropped, and an assistant `tool_calls` whose results all disappeared is
//     kept (upstream tolerates an unanswered call; it does not tolerate an
//     orphan result).
//
// Returns (trimmed, droppedMessages). trimmed is false when nothing was
// removed, including the case where even the minimum keep-set does not fit -
// the caller then reports a readable error.
func trimProviderPayload(payload providerObject) (bool, int) {
	raw, ok := payload["messages"].([]any)
	if !ok || len(raw) == 0 {
		return false, 0
	}
	if payloadSize(payload) <= maxProviderBytes {
		return false, 0
	}

	dropped := trimTail(raw, func(candidate []any) bool {
		payload["messages"] = candidate
		return payloadSize(payload) <= maxProviderBytes
	})
	if dropped == 0 {
		payload["messages"] = raw
		return false, 0
	}
	payload["messages"] = repairToolPairing(payload["messages"].([]any))
	return true, dropped
}

// repairToolPairing removes orphan tool results whose owning tool call was
// dropped by trimming:
//   - chat: `role:"tool"` messages whose `tool_call_id` has no assistant
//     `tool_calls` entry;
//   - responses: `function_call_output` / `custom_tool_call_output` items whose
//     `call_id` has no `function_call` / `custom_tool_call` item;
//   - anthropic messages: `tool_result` blocks whose `tool_use_id` has no
//     surviving `tool_use` block (the message is dropped only when nothing
//     else remains in its content list).
//
// CodeArts rejects the whole request when a tool result arrives without its
// call. The Go gateway has no equivalent of Python's
// `cleanup_orphan_tool_calls` (it only normalizes shapes inside
// providerMessages), so trimming introduces the orphan risk and this function
// closes it.
func repairToolPairing(messages []any) []any {
	// Collect tool call ids that are still owned in the surviving window.
	owned := make(map[string]struct{}, 16)
	for _, v := range messages {
		m := chatMap(v)
		if m == nil {
			continue
		}
		typ := chatString(m["type"])
		if typ == "function_call" || typ == "custom_tool_call" {
			if id := chatString(m["call_id"]); id != "" {
				owned[id] = struct{}{}
			}
		}
		if chatString(m["role"]) != "assistant" {
			continue
		}
		for _, call := range chatList(m["tool_calls"]) {
			if id := chatString(chatMap(call)["id"]); id != "" {
				owned[id] = struct{}{}
			}
		}
		for _, block := range chatList(m["content"]) {
			if chatString(chatMap(block)["type"]) == "tool_use" {
				if id := chatString(chatMap(block)["id"]); id != "" {
					owned[id] = struct{}{}
				}
			}
		}
	}
	out := make([]any, 0, len(messages))
	for _, v := range messages {
		m := chatMap(v)
		if m == nil {
			out = append(out, v)
			continue
		}
		typ := chatString(m["type"])
		if typ == "function_call_output" || typ == "custom_tool_call_output" {
			id := chatString(m["call_id"])
			if _, ok := owned[id]; !ok && id != "" {
				continue // orphan response tool output - drop it
			}
			out = append(out, v)
			continue
		}
		if chatString(m["role"]) == "tool" {
			id := chatString(m["tool_call_id"])
			if _, ok := owned[id]; !ok && id != "" {
				continue // orphan result - drop it
			}
		}
		if blocks := chatList(m["content"]); blocks != nil {
			cleaned := false
			kept := make([]any, 0, len(blocks))
			for _, block := range blocks {
				b := chatMap(block)
				if chatString(b["type"]) == "tool_result" {
					id := chatString(b["tool_use_id"])
					if _, ok := owned[id]; !ok && id != "" {
						cleaned = true
						continue
					}
				}
				kept = append(kept, block)
			}
			if cleaned {
				if len(kept) == 0 {
					continue
				}
				clone := make(map[string]any, len(m))
				for k, val := range m {
					clone[k] = val
				}
				clone["content"] = kept
				out = append(out, clone)
				continue
			}
		}
		out = append(out, v)
	}
	return out
}

// logTrim reports a trim to the operator. Kept tiny because it runs inside the
// request path; only fires when something was actually dropped.
func logTrim(route, model string, dropped int) {
	log.Printf("[wb-gateway] request body over budget: trimmed %d oldest message(s) route=%s model=%s",
		dropped, route, model)
}

// trimChatBody is the ingress-level trimmer. It works on the client request
// body (before protocol conversion), which is the only place that sees both
// the cn/intl path and the codearts/raccoon path.
//
// It reuses the same algorithm and budget as trimProviderPayload but operates
// on body["messages"] / body["input"] (responses API) rather than the
// provider-shaped payload.
func trimChatBody(body map[string]any) (bool, int) {
	key := ""
	var list []any
	if v, ok := body["messages"].([]any); ok && len(v) > 0 {
		key = "messages"
		list = v
	} else if v, ok := body["input"].([]any); ok && len(v) > 0 {
		key = "input"
		list = v
	}
	if key == "" || len(list) == 0 {
		return false, 0
	}
	if jsonSizeOf(body) <= maxProviderBytes {
		return false, 0
	}

	dropped := trimTail(list, func(candidate []any) bool {
		body[key] = candidate
		return jsonSizeOf(body) <= maxProviderBytes
	})
	if dropped == 0 {
		body[key] = list
		return false, 0
	}
	body[key] = repairToolPairing(body[key].([]any))
	return true, dropped
}

// Serialized size decreases monotonically when we remove whole messages.
// Keep the leading instructions and find the smallest drop in O(log n) encodes.
func trimTail(list []any, fits func([]any) bool) int {
	pinned := 0
	for _, v := range list {
		role := chatString(chatMap(v)["role"])
		if role != "system" && role != "developer" {
			break
		}
		pinned++
	}
	lo, hi := 1, len(list)-pinned-minKeepMessages
	if hi < lo {
		return 0
	}
	candidate := func(n int) []any { return append(list[:pinned:pinned], list[pinned+n:]...) }
	for lo < hi {
		mid := lo + (hi-lo)/2
		if fits(candidate(mid)) {
			hi = mid
		} else {
			lo = mid + 1
		}
	}
	if fits(candidate(lo)) {
		return lo
	}
	return 0
}

// jsonSizeOf is the UTF-8 byte length of a map's JSON encoding, without HTML
// escaping (Go's default would inflate <, > and & and overstate the size).
func jsonSizeOf(v map[string]any) int {
	var buf writeBuffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(v); err != nil {
		return 0
	}
	n := len(buf.b)
	if n > 0 && buf.b[n-1] == '\n' {
		n--
	}
	return n
}
