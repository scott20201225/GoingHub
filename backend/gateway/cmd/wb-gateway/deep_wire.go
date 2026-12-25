package main

import (
	"bytes"
	"compress/gzip"
	"encoding/json"
	"strings"
)

// Keep the internal ledger id separate from provider message and turn ids.
// The account snapshot is immutable, including when a retry changes accounts.
func prepareDeepWire(plan *nativePlan, base map[string]string, profile, model string, convID ...string) error {
	newConv := ""
	if len(convID) != 0 {
		newConv = convID[0]
	}
	u := &plan.Upstream
	msg, turn := newChatID("", 16), newChatID("", 16)
	if profile == "vscode" {
		msg = turn
	}
	var oldTurn, oldConv string
	for k, v := range base {
		switch strings.ToLower(k) {
		case "x-conversation-request-id":
			oldTurn = v
		case "x-conversation-id":
			oldConv = v
		}
	}
	h := make(map[string]string, len(base)+2)
	for k, v := range base {
		switch strings.ToLower(k) {
		case "x-request-id", "x-conversation-message-id":
			v = msg
		case "x-root-request-id", "x-conversation-request-id", "x-turn-request-id":
			v = turn
		case "x-model-id":
			v = model
		case "x-conversation-id":
			if newConv != "" {
				v = newConv
			}
		case "baggage":
			if oldTurn != "" {
				v = strings.ReplaceAll(v, oldTurn, turn)
			}
			if oldConv != "" && newConv != "" {
				v = strings.ReplaceAll(v, oldConv, newConv)
			}
		case "content-encoding", "content-length", "content-type", "accept":
			continue
		}
		h[k] = v
	}
	h["Content-Type"] = "application/json"
	h["Accept"] = "text/event-stream"
	applyDeepTraceHeaders(h, profile)
	u.Headers = h
	if profile == "cli" || profile == "desktop_compat" {
		var data map[string]any
		dec := json.NewDecoder(bytes.NewReader(u.Body))
		dec.UseNumber()
		if err := dec.Decode(&data); err != nil {
			return err
		}
		if profile == "cli" {
			for _, key := range []string{"metadata", "conversation_id", "previous_response_id", "store", "prompt_cache_retention"} {
				delete(data, key)
			}
			data["cache_retention"] = "long"
		} else {
			if _, ok := data["cache_retention"]; !ok {
				data["cache_retention"] = "long"
			}
			msgs := chatList(data["messages"])
			for i := len(msgs) - 1; i >= 0; i-- {
				m := chatMap(msgs[i])
				if m["role"] != "user" {
					continue
				}
				if chatString(m["conversationRequestId"]) == "" {
					m["conversationRequestId"] = turn
					m["startsNewUserRequest"] = true
					if chatString(m["agent"]) == "" {
						m["agent"] = "cli"
					}
				}
				break
			}
		}
		raw, err := json.Marshal(data)
		if err != nil {
			return err
		}
		u.Body = raw
	}
	if profile == "cli" || profile == "vscode" || profile == "desktop_compat" {
		var buf bytes.Buffer
		zw := gzip.NewWriter(&buf)
		if _, err := zw.Write(u.Body); err != nil {
			return err
		}
		if err := zw.Close(); err != nil {
			return err
		}
		u.Body = buf.Bytes()
		u.Encoding = "gzip"
	}
	return nil
}

// applyDeepTraceHeaders mirrors wb_identity.trace_headers / vscode_trace_headers
// so every Go outbound request carries a fresh, profile-accurate trace/B3 family.
func applyDeepTraceHeaders(h map[string]string, profile string) {
	trace := newChatID("", 16)
	span := newChatID("", 8)
	h["X-Trace-ID"] = trace
	h["X-B3-TraceId"] = trace
	h["X-B3-SpanId"] = span
	h["X-B3-Sampled"] = "1"
	switch profile {
	case "vscode":
		parent := newChatID("", 8)
		h["X-B3-ParentSpanId"] = parent
		h["b3"] = trace + "-" + span + "-1-" + parent
		delete(h, "traceparent")
	case "cli", "desktop_compat":
		parent := newChatID("", 8)
		h["X-B3-ParentSpanId"] = parent
		h["traceparent"] = "00-" + trace + "-" + span + "-01"
		h["b3"] = trace + "-" + span + "-1-" + parent
	default:
		h["traceparent"] = "00-" + trace + "-" + span + "-01"
		h["b3"] = trace + "-" + span + "-1"
		delete(h, "X-B3-ParentSpanId")
	}
}
