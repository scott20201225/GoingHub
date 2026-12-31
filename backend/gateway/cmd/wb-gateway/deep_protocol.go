package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"maps"
	"math"
	"slices"
	"strings"
)

type protocolObject = map[string]any

// Errors are safe to return to the caller. Never include messages, argument
// values or an arbitrary client-supplied field name in an error.
var (
	errProtocolField   = errors.New("unsupported request field or capability")
	errProtocolInput   = errors.New("invalid protocol request")
	errProtocolTool    = errors.New("invalid or unsupported tool definition or history")
	errProtocolContent = errors.New("invalid or unsupported message content")
)

// deepProtocol builds only the transport-independent plan. Admission, endpoint,
// account credentials, headers and timeout policy belong to the caller.
func deepProtocol(route string, body map[string]any, model string, systemPrompt string) (nativePlan, error) {
	return deepProtocolPolicy(route, body, model, &deepPolicy{Prompt: systemPrompt})
}

func deepProtocolPolicy(route string, body map[string]any, model string, policy *deepPolicy) (nativePlan, error) {
	if policy == nil {
		return nativePlan{}, errProtocolInput
	}
	if policy.ReplacePrompt {
		body = maps.Clone(body)
		removeSystem(body)
	}
	var zero nativePlan
	if strings.TrimSpace(model) == "" || body == nil {
		return zero, errProtocolInput
	}
	fields := "model stream temperature top_p tools tool_choice metadata conversation_id session_id service_tier "
	switch route {
	case "chat":
		fields += "reasoning enable_thinking safety_identifier modalities messages max_tokens max_completion_tokens stream_options stop seed n top_k min_p frequency_penalty presence_penalty repetition_penalty response_format parallel_tool_calls functions function_call user logprobs top_logprobs logit_bias reasoning_effort reasoningEffort thinking prompt_cache_key cache_retention context_length context_window store prompt_cache_retention"
	case "responses":
		fields += "background safety_identifier client_metadata max_tool_calls input instructions max_output_tokens reasoning reasoning_effort text parallel_tool_calls seed store include user prompt_cache_key prompt_cache_retention truncation stream_options presence_penalty frequency_penalty conversation top_logprobs max_tokens n stop response_format enable_thinking thinking reasoningEffort context_management"
	case "messages":
		fields += "speed cache_control context_management messages system max_tokens stop_sequences thinking output_config top_k effort"
	default:
		return zero, errProtocolField
	}
	fields, ok := protocolAcceptHints(body, fields, protocolClientHints[route])
	if !ok || !protocolKeys(body, fields) {
		return zero, errProtocolField
	}
	if v := body["store"]; v != nil {
		if _, ok := v.(bool); !ok {
			return zero, errProtocolField
		}
	}
	if v := body["prompt_cache_retention"]; v != nil {
		if s, ok := v.(string); !ok || strings.TrimSpace(s) == "" {
			return zero, errProtocolField
		}
	}
	if v := body["client_metadata"]; v != nil {
		if chatMap(v) == nil {
			return zero, errProtocolField
		}
	}
	if v := body["model"]; v != nil && strings.TrimSpace(chatString(v)) == "" {
		return zero, errProtocolInput
	}
	stream, ok := body["stream"].(bool)
	if !ok && body["stream"] != nil {
		return zero, errProtocolInput
	}
	echo := chatString(body["model"])
	if echo == "" {
		echo = model
	}
	p := nativePlan{Decision: "native", RouteKind: route, Model: model, BilledModel: model, EchoModel: echo, Stream: stream, Plan: protocolObject{"include_usage": true}}
	out := protocolObject{"model": model, "stream": true, "stream_options": protocolObject{"include_usage": true}}
	if err := protocolHints(route, body, out); err != nil {
		return zero, err
	}
	copyProtocolFields(out, body, "temperature top_p")
	var messages []protocolObject
	var err error
	if err = protocolTools(route, body, out, p.Plan); err != nil {
		return zero, err
	}
	switch route {
	case "chat":
		if n := body["n"]; n != nil && !protocolOne(n) {
			return zero, errProtocolField
		}
		copyProtocolFields(out, body, "max_tokens stop seed top_k min_p frequency_penalty presence_penalty repetition_penalty response_format parallel_tool_calls user logprobs top_logprobs logit_bias reasoning_effort reasoningEffort thinking prompt_cache_key cache_retention context_length context_window")
		if out["max_tokens"] == nil && body["max_completion_tokens"] != nil {
			out["max_tokens"] = body["max_completion_tokens"]
		}
		if opt := body["stream_options"]; opt != nil {
			m := chatMap(opt)
			if m == nil || !protocolKeys(m, "include_usage include_obfuscation") {
				return zero, errProtocolField
			}
			for _, bk := range []string{"include_usage", "include_obfuscation"} {
				if v, exists := m[bk]; exists && v != nil {
					if _, ok := v.(bool); !ok {
						return zero, errProtocolInput
					}
				}
			}
			if v, exists := m["include_usage"]; exists && v != nil {
				p.Plan["include_usage"] = v
			}
		}
		messages, err = protocolChatMessages(body["messages"])
	case "responses":
		if n := body["n"]; n != nil && !protocolOne(n) {
			return zero, errProtocolField
		}
		copyProtocolFields(out, body, "max_tokens stop top_logprobs frequency_penalty presence_penalty response_format reasoningEffort thinking")
		if options := body["stream_options"]; options != nil {
			m := chatMap(options)
			// Codex requests sequential summary delivery. The Responses
			// translator already closes the summary before emitting output.
			if m == nil || !protocolKeys(m, "reasoning_summary_delivery include_usage include_obfuscation") ||
				(m["reasoning_summary_delivery"] != nil && m["reasoning_summary_delivery"] != "sequential_cutoff") {
				return zero, errProtocolField
			}
			for _, bk := range []string{"include_usage", "include_obfuscation"} {
				if v, exists := m[bk]; exists && v != nil {
					if _, ok := v.(bool); !ok {
						return zero, errProtocolInput
					}
				}
			}
		}
		names, _ := p.Plan["tool_names"].(*protocolToolNames)
		messages, err = protocolResponses(body, out, names)
	case "messages":
		messages, err = protocolMessages(body, out)
	}
	if err != nil {
		return zero, err
	}
	if len(messages) == 0 {
		return zero, errProtocolInput
	}
	if err = protocolControls(out, model); err != nil {
		return zero, err
	}
	protocolPolicyEffort(out, model, policy, body)
	p.Effort = protocolEffort(out, model)
	messages, err = protocolHistory(messages, model, p.Effort)
	if err != nil {
		return zero, err
	}
	messages = sanitizeProtocolMessages(messages)
	if len(messages) == 0 {
		return zero, errProtocolInput
	}
	if policy.Prompt != "" && (policy.AppendPrompt || messages[0]["role"] != "system") {
		at := 0
		// Developer messages have already been normalized to system.
		for at < len(messages) && messages[at]["role"] == "system" {
			at++
		}
		messages = slices.Insert(messages, at, protocolObject{"role": "system", "content": policy.Prompt})
	}
	out["messages"] = messages
	var wire bytes.Buffer
	enc := json.NewEncoder(&wire)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(out); err != nil {
		return zero, errProtocolInput
	}
	p.Upstream.Body = bytes.TrimSuffix(wire.Bytes(), []byte("\n"))
	p.Upstream.Encoding = "identity"
	return p, nil
}

// Client-local hints are validated and accepted for client compatibility, but
// never forwarded: the upstream body and messages are rebuilt from explicitly
// copied fields only. Add a hint only when dropping it cannot change the
// requested capability, output or billing.
var (
	protocolClientHints = map[string]map[string]func(any) bool{
		"chat": {
			"verbosity":         protocolEnum("low medium high"),
			"reasoning_summary": protocolEnum("auto concise detailed none"),
			"extra_vars":        protocolIsMap,
		},
	}
	// CodeBuddy CLI / WorkBuddy Code tags chat history with local tracing metadata.
	protocolChatMessageHints = map[string]func(any) bool{
		"agent":                     protocolIsString,
		"conversationRequestId":     protocolIsString,
		"messageId":                 protocolIsString,
		"traceId":                   protocolIsString,
		"model":                     protocolIsString,
		"requestModelId":            protocolIsString,
		"requestModelName":          protocolIsString,
		"stepSeq":                   protocolIsNumber,
		"extra_fields":              protocolIsMap,
		"rootRequestId":             protocolIsString,
		"acpCanonicalPromptContent": protocolIsPromptContent,
		"rawUsage":                  protocolIsMap,
		"agentMessageCount":         protocolIsNumber,
		"lastStepInputTokens":       protocolIsNumber,
		"lastStepOutputTokens":      protocolIsNumber,
		"token_count":               protocolIsNumber,
		"lastStepCachedInputTokens": protocolIsNumber,
		"startsNewUserRequest":      protocolIsBool,
	}
)

// protocolAcceptHints validates the hints present in m and returns fields
// extended with every hint name.
func protocolAcceptHints(m protocolObject, fields string, hints map[string]func(any) bool) (string, bool) {
	for k, valid := range hints {
		if v := m[k]; v != nil && !valid(v) {
			return fields, false
		}
		fields += " " + k
	}
	return fields, true
}

func protocolEnum(values string) func(any) bool {
	return func(v any) bool {
		s, ok := v.(string)
		return ok && s != "" && slices.Contains(strings.Fields(values), s)
	}
}

func protocolIsString(v any) bool { _, ok := v.(string); return ok }
func protocolIsMap(v any) bool    { return chatMap(v) != nil }
func protocolIsNumber(v any) bool { _, ok := protocolNumber(v); return ok }
func protocolIsBool(v any) bool   { _, ok := v.(bool); return ok }
func protocolIsPromptContent(v any) bool {
	if _, ok := v.(string); ok {
		return true
	}
	if _, ok := v.([]any); ok {
		return true
	}
	return chatMap(v) != nil
}

func protocolKeys(m protocolObject, fields string) bool {
	allowed := " " + fields + " "
	for k, v := range m {
		if v != nil && (k == "" || strings.Contains(k, " ") || !strings.Contains(allowed, " "+k+" ")) {
			return false
		}
	}
	return true
}

func copyProtocolFields(dst, src protocolObject, fields string) {
	for _, k := range strings.Fields(fields) {
		if v := src[k]; v != nil {
			dst[k] = v
		}
	}
}

func protocolNumber(v any) (float64, bool) {
	switch n := v.(type) {
	case int:
		return float64(n), true
	case int64:
		return float64(n), true
	case float64:
		return n, !math.IsNaN(n) && !math.IsInf(n, 0)
	case json.Number:
		f, e := n.Float64()
		return f, e == nil
	}
	return 0, false
}
func protocolOne(v any) bool { n, ok := protocolNumber(v); return ok && n == 1 }

func protocolControls(out protocolObject, model string) error {
	for _, k := range []string{"max_tokens", "seed", "top_k", "top_logprobs", "context_length", "context_window", "temperature", "top_p", "min_p", "presence_penalty", "frequency_penalty", "repetition_penalty"} {
		if v := out[k]; v != nil {
			n, ok := protocolNumber(v)
			if !ok {
				return errProtocolInput
			}
			switch k {
			case "max_tokens", "context_length", "context_window", "top_k", "top_logprobs":
				if k == "max_tokens" && n == 0 {
					delete(out, "max_tokens")
					continue
				}
				if n != math.Trunc(n) || n < 0 || n > math.MaxInt32 || (n == 0 && k != "top_logprobs" && k != "top_k") {
					return errProtocolInput
				}
			case "seed":
				if n != math.Trunc(n) {
					return errProtocolInput
				}
			case "temperature", "repetition_penalty":
				if n < 0 {
					return errProtocolInput
				}
			case "top_p":
				if n <= 0 || n > 1 {
					return errProtocolInput
				}
			case "min_p":
				if n < 0 || n > 1 {
					return errProtocolInput
				}
			}
		}
	}
	if n, ok := protocolNumber(out["max_tokens"]); ok && n < 16 && strings.HasPrefix(strings.ToLower(model), "gpt-") {
		out["max_tokens"] = 16
	}
	for _, k := range []string{"parallel_tool_calls", "logprobs"} {
		if _, ok := out[k].(bool); !ok && out[k] != nil {
			return errProtocolInput
		}
	}
	if stop := out["stop"]; stop != nil {
		raw := chatList(stop)
		if s, ok := stop.(string); ok {
			raw = []any{s}
		} else if raw == nil {
			return errProtocolInput
		}
		var stops []string
		for _, v := range raw {
			s, ok := v.(string)
			if !ok {
				return errProtocolInput
			}
			if s != "" {
				stops = append(stops, s)
			}
		}
		if len(stops) > 0 {
			out["stop"] = stops
		} else {
			delete(out, "stop")
		}
	}
	for _, key := range []string{"reasoning_effort", "reasoningEffort"} {
		if out[key] != nil && strings.TrimSpace(chatString(out[key])) == "" {
			delete(out, key)
		}
	}
	if out["reasoning_effort"] != nil && out["reasoningEffort"] != nil {
		delete(out, "reasoningEffort")
	}
	if v := out["thinking"]; v != nil {
		m := chatMap(v)
		if !protocolKeys(m, "type budget_tokens clear_thinking display") || (m["type"] != "enabled" && m["type"] != "disabled" && m["type"] != "adaptive") {
			return errProtocolField
		}
		clean := protocolObject{"type": m["type"]}
		if b := m["budget_tokens"]; b != nil && m["type"] != "disabled" {
			n, ok := protocolNumber(b)
			if !ok || n < 0 || n != math.Trunc(n) {
				return errProtocolInput
			}
			if n > 0 {
				clean["budget_tokens"] = b
			}
		}
		out["thinking"] = clean
	}
	if v := out["response_format"]; v != nil {
		m := chatMap(v)
		switch m["type"] {
		case "text", "json_object":
		case "json_schema":
			schema := chatMap(chatMap(m["json_schema"])["schema"])
			if schema == nil || !protocolLocalRefs(schema, 0) {
				return errProtocolInput
			}
		default:
			return errProtocolField
		}
	}
	return nil
}
