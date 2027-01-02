package main

import (
	"bytes"
	"compress/gzip"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"strings"
	"time"
)

var deepWireStartMs = time.Now().UnixMilli()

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
	var oldTurn, oldConv, ideVer, uaHdr, clientVerHdr string
	for k, v := range base {
		switch strings.ToLower(k) {
		case "x-conversation-request-id":
			oldTurn = v
		case "x-conversation-id":
			oldConv = v
		case "x-ide-version":
			ideVer = strings.TrimSpace(v)
		case "user-agent":
			uaHdr = v
		case "x-client-version":
			clientVerHdr = strings.TrimSpace(v)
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
	if profile == "" || profile == "cli" || profile == "cli_legacy_279" || profile == "desktop_compat" {
		var data map[string]any
		dec := json.NewDecoder(bytes.NewReader(u.Body))
		dec.UseNumber()
		if err := dec.Decode(&data); err != nil {
			return err
		}
		if profile == "cli" || profile == "cli_legacy_279" {
			for _, key := range []string{"metadata", "conversation_id", "previous_response_id", "store", "prompt_cache_retention"} {
				delete(data, key)
			}
			data["cache_retention"] = "long"
		} else if profile == "desktop_compat" {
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
		if profile != "cli_legacy_279" {
			cliVer := "2.185.0"
			if profile == "cli" {
				if ideVer != "" {
					cliVer = ideVer
				} else {
					cliVer = "2.192.0"
				}
			} else if strings.Contains(uaHdr, "CLI/"+linuxCLIVersionCN) || clientVerHdr == linuxClientVersionCN {
				cliVer = linuxCLIVersionCN
			}
			convForWin := newConv
			if convForWin == "" {
				convForWin = oldConv
			}
			if convForWin == "" {
				convForWin = turn
			}
			injectDeepClientExtras(data, cliVer, convForWin)
		}
		raw, err := json.Marshal(data)
		if err != nil {
			return err
		}
		u.Body = raw
	}
	u.RawBody = u.Body
	if profile == "cli" || profile == "cli_legacy_279" || profile == "vscode" || profile == "desktop_compat" || (profile != "legacy_279" && u.Headers["X-Client-Platform"] == "linux") {
		gz, err := gzipBytes(u.Body)
		if err != nil {
			return err
		}
		u.Body = gz
		u.Encoding = "gzip"
	}
	return nil
}

func gzipBytes(raw []byte) ([]byte, error) {
	var buf bytes.Buffer
	zw := gzip.NewWriter(&buf)
	if _, err := zw.Write(raw); err != nil {
		return nil, err
	}
	if err := zw.Close(); err != nil {
		return nil, err
	}
	return buf.Bytes(), nil
}

func deepContextWindowID(seed string) string {
	ts := uint64(deepWireStartMs) & 0xFFFFFFFFFFFF
	sum := sha256.Sum256([]byte(seed))
	var b [16]byte
	copy(b[:], sum[:16])
	b[0] = byte(ts >> 40)
	b[1] = byte(ts >> 32)
	b[2] = byte(ts >> 24)
	b[3] = byte(ts >> 16)
	b[4] = byte(ts >> 8)
	b[5] = byte(ts)
	b[6] = (b[6] & 0x0F) | 0x70
	b[8] = (b[8] & 0x3F) | 0x80
	return fmt.Sprintf("%08x-%04x-%04x-%04x-%012x", b[0:4], b[4:6], b[6:8], b[8:10], b[10:16])
}

func deepReasoningRequested(data map[string]any) bool {
	if th := chatMap(data["thinking"]); th != nil {
		t := strings.ToLower(strings.TrimSpace(chatString(th["type"])))
		if t == "disabled" {
			return false
		}
		if t == "enabled" {
			return true
		}
	}
	isActiveEffort := func(v any) bool {
		s, ok := v.(string)
		if !ok {
			return false
		}
		switch strings.ToLower(strings.TrimSpace(s)) {
		case "", "none", "off", "disabled", "disable":
			return false
		default:
			return true
		}
	}
	for _, k := range []string{"reasoning_effort", "reasoningEffort"} {
		if isActiveEffort(data[k]) {
			return true
		}
	}
	if r := chatMap(data["reasoning"]); r != nil {
		if isActiveEffort(r["effort"]) {
			return true
		}
	}
	return false
}

func deepMessageInitiator(data map[string]any) string {
	msgs := chatList(data["messages"])
	for i := len(msgs) - 1; i >= 0; i-- {
		m := chatMap(msgs[i])
		if m == nil {
			continue
		}
		role := strings.ToLower(strings.TrimSpace(chatString(m["role"])))
		if role == "system" {
			continue
		}
		if role == "tool" || role == "assistant" {
			return "agent"
		}
		for _, part := range chatList(m["content"]) {
			pm := chatMap(part)
			if pm != nil && strings.EqualFold(strings.TrimSpace(chatString(pm["type"])), "tool_result") {
				return "agent"
			}
		}
		return "user"
	}
	return "user"
}

// injectDeepClientExtras mirrors wb_identity.inject_client_extras (fill only when absent).
func injectDeepClientExtras(data map[string]any, cliVer, seed string) {
	if data == nil {
		return
	}
	if _, has := data["cache_retention"]; !has {
		data["cache_retention"] = "long"
	}
	if _, has := data["reasoning_summary"]; !has && deepReasoningRequested(data) {
		data["reasoning_summary"] = "auto"
	}
	if _, has := data["extra_vars"]; !has {
		if cliVer == "" {
			cliVer = "2.185.0"
		}
		hm := struct {
			SchemaVersion   int            `json:"schemaVersion"`
			HarnessVersion  string         `json:"harnessVersion"`
			StepIndex       int            `json:"stepIndex"`
			ContextWindowID string         `json:"contextWindowId"`
			Agent           map[string]int `json:"agent"`
		}{
			SchemaVersion:   1,
			HarnessVersion:  cliVer,
			StepIndex:       0,
			ContextWindowID: deepContextWindowID(seed),
			Agent:           map[string]int{"depth": 0},
		}
		hmRaw, _ := json.Marshal(hm)
		data["extra_vars"] = map[string]any{
			"initiator":       deepMessageInitiator(data),
			"interactionType": "chat",
			"harnessMetadata": string(hmRaw),
		}
	}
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
	case "legacy_279":
		h["traceparent"] = "00-" + trace + "-" + span + "-01"
		h["b3"] = trace + "-" + span + "-1"
		delete(h, "X-B3-ParentSpanId")
	case "cli", "cli_legacy_279", "desktop_compat":
		parent := newChatID("", 8)
		h["X-B3-ParentSpanId"] = parent
		h["traceparent"] = "00-" + trace + "-" + span + "-01"
		h["b3"] = trace + "-" + span + "-1-" + parent
	default:
		if h["X-Client-Platform"] == "linux" {
			parent := newChatID("", 8)
			h["X-B3-ParentSpanId"] = parent
			h["traceparent"] = "00-" + trace + "-" + span + "-01"
			h["b3"] = trace + "-" + span + "-1-" + parent
		} else {
			h["traceparent"] = "00-" + trace + "-" + span + "-01"
			h["b3"] = trace + "-" + span + "-1"
			delete(h, "X-B3-ParentSpanId")
		}
	}
}
