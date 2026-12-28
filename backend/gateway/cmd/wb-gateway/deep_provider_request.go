package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"slices"
	"strings"
	"unicode/utf8"
)

type providerObject = map[string]any

var errProviderInput = errors.New("invalid or unsupported provider input")

// Convert public protocol blocks without modifying the request used by accounting.
func providerContent(value any) (any, error) {
	if s, ok := value.(string); ok {
		return s, nil
	}
	parts, ok := value.([]any)
	if !ok {
		return nil, errProviderInput
	}
	var text strings.Builder
	var blocks []any
	images := false
	for _, item := range parts {
		p := chatMap(item)
		switch p["type"] {
		case "text", "input_text", "output_text":
			s, ok := p["text"].(string)
			if !ok {
				return nil, errProviderInput
			}
			text.WriteString(s)
			blocks = append(blocks, providerObject{"type": "text", "text": s})
		case "image", "image_url", "input_image":
			image := chatMap(p["image_url"])
			if image == nil {
				url := chatString(p["image_url"])
				src := chatMap(p["source"])
				if src["type"] == "base64" {
					mediaType := chatString(src["media_type"])
					if mediaType == "" {
						mediaType = "image/png"
					}
					url = "data:" + mediaType + ";base64," + chatString(src["data"])
				}
				if src["type"] == "url" {
					url = chatString(src["url"])
				}
				image = providerObject{"url": url}
				if p["detail"] != nil {
					image["detail"] = p["detail"]
				}
			}
			if chatString(image["url"]) == "" {
				return nil, errProviderInput
			}
			images = true
			blocks = append(blocks, providerObject{"type": "image_url", "image_url": image})
		case "document":
			docText := providerDocumentText(p)
			text.WriteString(docText)
			blocks = append(blocks, providerObject{"type": "text", "text": docText})
		case "web_search_tool_result":
			continue
		default:
			return nil, errProviderInput
		}
	}
	if images {
		return blocks, nil
	}
	return text.String(), nil
}

func providerMessages(route string, body providerObject) ([]any, error) {
	var out []any
	add := func(role string, content any) error {
		value, err := providerContent(content)
		if err != nil {
			return err
		}
		out = append(out, providerObject{"role": role, "content": value})
		return nil
	}
	raw := body["messages"]
	switch route {
	case "responses":
		if body["previous_response_id"] != nil {
			return nil, errProviderInput
		}
		if v := body["instructions"]; v != nil {
			if err := add("system", v); err != nil {
				return nil, err
			}
		}
		raw = body["input"]
		if text, ok := raw.(string); ok {
			raw = []any{providerObject{"role": "user", "content": text}}
		}
	case "messages":
		if v := body["system"]; v != nil {
			if err := add("system", v); err != nil {
				return nil, err
			}
		}
	case "chat":
	default:
		return nil, errProviderInput
	}
	if len(chatList(raw)) == 0 {
		return nil, errProviderInput
	}
	for _, v := range chatList(raw) {
		m := chatMap(v)
		role := chatString(m["role"])
		if route == "responses" {
			switch m["type"] {
			case "function_call":
				out = append(out, providerObject{"role": "assistant", "content": nil, "tool_calls": []any{providerObject{
					"type": "function", "id": m["call_id"], "function": providerObject{"name": m["name"], "arguments": m["arguments"]}}}})
				continue
			case "function_call_output":
				out = append(out, providerObject{"role": "tool", "tool_call_id": m["call_id"], "content": m["output"]})
				continue
			case nil, "message":
			default:
				return nil, errProviderInput
			}
		}
		if role == "developer" {
			role = "system"
		}
		switch role {
		case "system", "user", "assistant", "tool":
		default:
			return nil, errProviderInput
		}
		content := m["content"]
		calls := chatList(m["tool_calls"])
		if route == "messages" && chatList(content) != nil {
			var parts []any
			for _, part := range chatList(content) {
				block := chatMap(part)
				switch block["type"] {
				case "tool_use", "server_tool_use":
					args, err := json.Marshal(block["input"])
					if err != nil {
						return nil, errProviderInput
					}
					calls = append(calls, providerObject{"id": block["id"], "type": "function", "function": providerObject{"name": block["name"], "arguments": string(args)}})
				case "tool_result":
					var result any
					if block["content"] == nil {
						result = ""
					} else {
						var err error
						result, err = providerContent(block["content"])
						if err != nil {
							return nil, err
						}
					}
					if block["is_error"] == true {
						if s, ok := result.(string); ok {
							result = "error: " + s
						} else if list, ok := result.([]any); ok {
							result = append([]any{providerObject{"type": "text", "text": "error:"}}, list...)
						}
					}
					out = append(out, providerObject{"role": "tool", "tool_call_id": block["tool_use_id"], "content": result})
				case "thinking", "redacted_thinking", "web_search_tool_result":
					// Prior private reasoning or server search wrappers are not instructions for the next turn.
				default:
					parts = append(parts, part)
				}
			}
			if len(parts) == 0 && len(calls) == 0 {
				continue
			}
			content = parts
		}
		msg := providerObject{"role": role, "content": nil}
		if content != nil {
			normalized, err := providerContent(content)
			if err != nil {
				return nil, err
			}
			msg["content"] = normalized
		} else if len(calls) == 0 {
			if role == "assistant" {
				msg["content"] = ""
			} else {
				return nil, errProviderInput
			}
		}
		if len(calls) > 0 {
			msg["tool_calls"] = calls
		}
		for _, key := range []string{"name", "tool_call_id", "reasoning_content"} {
			if m[key] != nil {
				msg[key] = m[key]
			}
		}
		out = append(out, msg)
	}
	if len(out) == 0 {
		return nil, errProviderInput
	}
	return out, nil
}

func providerTools(body, dst providerObject, codearts bool) error {
	var tools []any
	choice := body["tool_choice"]
	named := ""
	if c := chatMap(choice); c != nil {
		switch c["type"] {
		case "any", "required":
			choice = "required"
		case "none", "auto":
			choice = c["type"]
		case "tool", "function":
			named = chatString(c["name"])
			if named == "" {
				named = chatString(chatMap(c["function"])["name"])
			}
			if named == "" {
				return errProviderInput
			}
			choice = providerObject{"type": "function", "function": providerObject{"name": named}}
			if codearts {
				choice = "required"
			}
		default:
			return errProviderInput
		}
		if c["disable_parallel_tool_use"] == true {
			dst["parallel_tool_calls"] = false
		}
	}
	for _, raw := range chatList(body["tools"]) {
		tool := chatMap(raw)
		fn := chatMap(tool["function"])
		if fn == nil {
			if tool["type"] != nil && tool["type"] != "function" {
				return errProviderInput
			}
			fn = providerObject{"name": tool["name"]}
			for _, key := range []string{"description", "parameters", "strict"} {
				if tool[key] != nil {
					fn[key] = tool[key]
				}
			}
			if tool["input_schema"] != nil {
				fn["parameters"] = tool["input_schema"]
			}
		}
		if chatString(fn["name"]) == "" {
			return errProviderInput
		}
		if codearts && named != "" && fn["name"] != named {
			continue
		}
		tools = append(tools, providerObject{"type": "function", "function": fn})
	}
	if named != "" && len(tools) == 0 {
		return errProviderInput
	}
	if len(tools) > 0 {
		dst["tools"] = tools
		if choice != nil {
			dst["tool_choice"] = choice
		}
	}
	return nil
}

func providerHash(s string) string {
	h := sha256.Sum256([]byte(s))
	return hex.EncodeToString(h[:16])
}

func providerChatBody(realm, route, model string, body providerObject) (providerObject, error) {
	return providerChatBodyPlanForDir(realm, route, model, "", body, providerObject{})
}

func providerChatBodyPlan(realm, route, model string, body, plan providerObject) (providerObject, error) {
	return providerChatBodyPlanForDir(realm, route, model, "", body, plan)
}

func providerDocumentText(block providerObject) string {
	title := chatString(block["title"])
	src := chatMap(block["source"])
	stype := strings.TrimSpace(chatString(src["type"]))
	body := ""
	switch stype {
	case "text":
		body = chatString(src["data"])
	case "content":
		if v, err := providerContent(src["content"]); err == nil {
			if s, ok := v.(string); ok {
				body = s
			} else if blocks, ok := v.([]any); ok {
				var b strings.Builder
				for _, item := range blocks {
					if m := chatMap(item); m["type"] == "text" {
						b.WriteString(chatString(m["text"]))
					}
				}
				body = b.String()
			}
		}
	case "base64":
		mediaType := chatString(src["media_type"])
		if mediaType == "" {
			mediaType = "application/octet-stream"
		}
		body = "[document " + mediaType + " omitted]"
	case "url":
		body = chatString(src["url"])
	case "file":
		body = chatString(src["file_id"])
		if body == "" {
			body = chatString(src["url"])
		}
	}
	if title != "" {
		return title + "\n" + body
	}
	return body
}

func providerAnthropicEffort(body providerObject) string {
	if outCfg := chatMap(body["output_config"]); outCfg != nil {
		if effort := strings.TrimSpace(chatString(outCfg["effort"])); effort != "" {
			return effort
		}
	}
	thinking := chatMap(body["thinking"])
	if thinking == nil {
		return ""
	}
	switch strings.ToLower(strings.TrimSpace(chatString(thinking["type"]))) {
	case "disabled":
		return "none"
	case "enabled":
		if rawBudget, ok := thinking["budget_tokens"]; ok && rawBudget != nil {
			if n, ok := protocolNumber(rawBudget); ok && n > 0 {
				switch {
				case n >= 32000:
					return "xhigh"
				case n >= 16000:
					return "high"
				case n >= 8000:
					return "medium"
				default:
					return "low"
				}
			}
		}
		return "medium"
	default:
		return ""
	}
}

func providerChatBodyPlanForDir(realm, route, model, accountsDir string, body, plan providerObject) (providerObject, error) {
	if route == "responses" && body["previous_response_id"] != nil {
		return nil, errProviderInput
	}
	var messages []any
	toolBody := body
	if route == "responses" {
		if body["tools"] != nil || body["tool_choice"] != nil {
			// Use the same tool identities for history and outgoing SSE events.
			toolBody = providerObject{}
			if err := protocolTools(route, body, toolBody, plan); err != nil {
				return nil, err
			}
		}
		names, _ := plan["tool_names"].(*protocolToolNames)
		rows, err := protocolResponses(body, providerObject{}, names)
		if err != nil || len(rows) == 0 {
			return nil, errProviderInput
		}
		for _, row := range rows {
			messages = append(messages, row)
		}
	} else {
		var err error
		messages, err = providerMessages(route, body)
		if err != nil {
			return nil, err
		}
	}
	dst := providerObject{"messages": messages, "model": model, "stream": true}
	for _, key := range []string{"temperature", "top_p", "top_k", "stop", "seed", "reasoning_effort", "frequency_penalty", "presence_penalty", "parallel_tool_calls", "response_format"} {
		if body[key] != nil {
			dst[key] = body[key]
		}
	}
	if dst["reasoning_effort"] == nil {
		if v := body["reasoningEffort"]; v != nil {
			dst["reasoning_effort"] = v
		}
	}
	if v := chatMap(body["reasoning"])["effort"]; v != nil {
		dst["reasoning_effort"] = v
	}
	if dst["reasoning_effort"] == nil {
		if effort := providerAnthropicEffort(body); effort != "" {
			dst["reasoning_effort"] = effort
		}
	}
	if v := body["stop_sequences"]; v != nil {
		dst["stop"] = v
	}
	if stop, ok := dst["stop"].(string); ok {
		dst["stop"] = []string{stop}
	}
	for _, k := range []string{"max_tokens", "max_completion_tokens", "max_output_tokens"} {
		if body[k] != nil {
			dst["max_tokens"] = body[k]
			break
		}
	}
	if err := providerTools(toolBody, dst, realm == "codearts"); err != nil {
		return nil, err
	}
	switch realm {
	case "codearts":
		id := chatString(body["conversation_id"])
		if _, err := hex.DecodeString(id); err != nil || len(id) != 32 {
			id = newChatID("", 16)
			for _, raw := range messages {
				m := chatMap(raw)
				if text := chatString(m["content"]); m["role"] == "user" && text != "" {
					id = providerHash("codearts:" + text)
					break
				}
			}
		}
		dst["chat_id"], dst["prompt_cache_key"], dst["tool_stream"] = id, id, true
	case "raccoon":
		delete(dst, "temperature")
		canDisable, rawLevels := raccoonThinkingSpec(accountsDir, model)
		if lvl := strings.TrimSpace(chatString(body["raccoon_thinking_level"])); lvl != "" {
			if isRaccoonOffLevel(lvl) && !canDisable {
				dst["raccoon_thinking_level"] = lowestRaccoonLevel(rawLevels)
			} else {
				dst["raccoon_thinking_level"] = lvl
			}
		} else {
			effortRaw := dst["reasoning_effort"]
			if effortRaw == nil {
				if tType := strings.ToLower(strings.TrimSpace(chatString(chatMap(body["thinking"])["type"]))); tType == "disabled" {
					effortRaw = "off"
				} else if tType == "enabled" {
					effortRaw = "medium"
				}
			}
			if mapped := raccoonThinkingLevelForModel(effortRaw, canDisable, rawLevels); mapped != "" {
				dst["raccoon_thinking_level"] = mapped
			}
		}
		delete(dst, "reasoning_effort")
		if n := msgInt(dst["max_tokens"]); n > 0 && n < 2048 {
			dst["max_tokens"] = 2048
		}
		applyRaccoonSamplingConstraints(dst, model)
		opts := currentSanitizeOptions()
		if !opts.preserveContract {
			protoMsgs := make([]protocolObject, 0, len(messages))
			for _, raw := range messages {
				if m, ok := raw.(map[string]any); ok {
					protoMsgs = append(protoMsgs, m)
				} else if m, ok := raw.(providerObject); ok {
					protoMsgs = append(protoMsgs, m)
				}
			}
			if len(protoMsgs) > 0 {
				cleaned := sanitizeProtocolMessagesWith(protoMsgs, opts)
				out := make([]any, len(cleaned))
				for i, m := range cleaned {
					out[i] = m
				}
				dst["messages"] = out
			}
			if tools, ok := dst["tools"].([]any); ok && len(tools) > 0 {
				for _, raw := range tools {
					tm := chatMap(raw)
					fn := chatMap(tm["function"])
					if desc, ok := fn["description"].(string); ok && desc != "" {
						fn["description"] = sanitizeToolDescription(desc, opts)
					}
				}
			}
		}
	default:
		dst["stream_options"] = providerObject{"include_usage": true}
	}
	return dst, nil
}

func applyRaccoonSamplingConstraints(dst providerObject, model string) {
	m := strings.ToLower(strings.TrimSpace(model))
	if !strings.Contains(m, "kimi-k3") && !strings.Contains(m, "kimi_k3") {
		return
	}
	for key, want := range map[string]float64{"top_p": 0.95, "presence_penalty": 0, "frequency_penalty": 0} {
		raw, exists := dst[key]
		if !exists || raw == nil {
			continue
		}
		n, ok := protocolNumber(raw)
		if !ok {
			continue
		}
		if n != want {
			dst[key] = want
		}
	}
}

func isRaccoonOffLevel(raw string) bool {
	switch strings.ToLower(strings.TrimSpace(raw)) {
	case "off", "none", "disabled", "false":
		return true
	}
	return false
}

func raccoonNoDisableModel(model string) bool {
	switch strings.ToLower(strings.TrimSpace(model)) {
	case "raccoon-090dd3", "raccoon-19b265", "raccoon-405a1c",
		"sn-minimax-m4", "sn-glm-5-4", "sn-kimi-k3-1-pro", "sn-glm-5-3-flash":
		return true
	}
	return false
}

func raccoonThinkingSpec(accountsDir, model string) (canDisable bool, rawLevels []string) {
	canDisable = !raccoonNoDisableModel(model)
	mid := strings.ToLower(strings.TrimSpace(model))
	if accountsDir == "" || mid == "" {
		return canDisable, nil
	}
	meta, _ := readProviderCatalogMetadata(accountsDir, "raccoon")
	reasoning := chatMap(meta[mid]["reasoning"])
	if reasoning == nil {
		return canDisable, nil
	}
	if value, ok := reasoning["canDisableThinking"]; ok && value != nil {
		canDisable = catalogBool(value)
	}
	for _, item := range catalogStrings(reasoning["rawLevels"]) {
		if v := strings.ToLower(strings.TrimSpace(item)); v != "" {
			rawLevels = append(rawLevels, v)
		}
	}
	return canDisable, rawLevels
}

func lowestRaccoonLevel(rawLevels []string) string {
	for _, lvl := range rawLevels {
		if lvl != "" && !isRaccoonOffLevel(lvl) {
			return lvl
		}
	}
	return "level_1"
}

func raccoonThinkingLevelForModel(raw any, canDisable bool, rawLevels []string) string {
	key := strings.ToLower(strings.TrimSpace(chatString(raw)))
	if key == "high" && slices.Contains(rawLevels, "level_4") && slices.Contains(rawLevels, "level_5") {
		return "level_4"
	}
	mapped := raccoonThinkingLevel(raw)
	if mapped == "off" && !canDisable {
		return lowestRaccoonLevel(rawLevels)
	}
	return mapped
}

func raccoonThinkingLevel(raw any) string {
	switch strings.ToLower(strings.TrimSpace(chatString(raw))) {
	case "off", "none", "disabled", "false":
		return "off"
	case "minimal", "low", "level_1":
		return "level_1"
	case "level_2":
		return "level_2"
	case "medium", "med", "normal", "auto", "level_3":
		return "level_3"
	case "level_4":
		return "level_4"
	case "high", "max", "xhigh", "very_high", "level_5":
		return "level_5"
	default:
		return ""
	}
}

func providerEmbeddingBody(model string, body providerObject) (providerObject, error) {
	if body["stream"] == true {
		return nil, errProviderInput
	}
	raw := chatList(body["input"])
	if text, ok := body["input"].(string); ok {
		raw = []any{text}
	}
	if len(raw) == 0 || len(raw) > 256 {
		return nil, errProviderInput
	}
	inputs := make([]string, len(raw))
	for i, value := range raw {
		s := strings.TrimSpace(chatString(value))
		if s == "" || utf8.RuneCountInString(s) > 8192 {
			return nil, errProviderInput
		}
		inputs[i] = s
	}
	return providerObject{"model": model, "input": inputs}, nil
}
