package main

import (
	"math"
	"strings"
)

// Accept protobuf JSON spellings and SDK snake_case. Do not rewrite arbitrary
// function argument names, schema properties or response payload keys.
func geminiFields(raw any, fields string) (protocolObject, bool) {
	src := chatMap(raw)
	if src == nil {
		return nil, false
	}
	out := protocolObject{}
	for k, v := range src {
		words := strings.Split(k, "_")
		key := words[0]
		for _, word := range words[1:] {
			if len(word) == 0 || word[0] < 'a' || word[0] > 'z' {
				return nil, false
			}
			key += strings.ToUpper(word[:1]) + word[1:]
		}
		if _, exists := out[key]; exists {
			return nil, false
		}
		out[key] = v
	}
	return out, protocolKeys(out, fields)
}

func geminiGeneration(raw any, chat protocolObject) (bool, bool) {
	if raw == nil {
		return false, true
	}
	cfg, ok := geminiFields(raw, "temperature topP topK maxOutputTokens stopSequences seed presencePenalty frequencyPenalty candidateCount responseMimeType responseSchema responseJsonSchema responseModalities thinkingConfig")
	if !ok || cfg["candidateCount"] != nil && !protocolOne(cfg["candidateCount"]) {
		return false, false
	}
	if v := cfg["responseModalities"]; v != nil {
		modes := chatList(v)
		if len(modes) != 1 || modes[0] != "TEXT" {
			return false, false
		}
	}
	for src, dst := range map[string]string{"temperature": "temperature", "topP": "top_p", "topK": "top_k", "maxOutputTokens": "max_tokens", "seed": "seed", "presencePenalty": "presence_penalty", "frequencyPenalty": "frequency_penalty"} {
		if v := cfg[src]; v != nil {
			chat[dst] = v
		}
	}
	if v := cfg["stopSequences"]; v != nil {
		stops, ok := v.([]any)
		if !ok {
			return false, false
		}
		if len(stops) > 0 {
			chat["stop"] = stops
		}
	}
	schema := cfg["responseSchema"]
	if v := cfg["responseJsonSchema"]; v != nil {
		if schema != nil {
			return false, false
		}
		schema = v
	}
	switch cfg["responseMimeType"] {
	case nil, "text/plain":
		if schema != nil {
			return false, false
		}
	case "application/json":
		format := protocolObject{"type": "json_object"}
		if schema != nil {
			normalized, err := protocolSchema(chatMap(schema), 1)
			if err != nil || !protocolLocalRefs(normalized, 0) {
				return false, false
			}
			format = protocolObject{"type": "json_schema", "json_schema": protocolObject{"name": "gemini_response", "schema": normalized}}
		}
		chat["response_format"] = format
	default:
		return false, false
	}
	include := false
	if v := cfg["thinkingConfig"]; v != nil {
		thought, ok := geminiFields(v, "thinkingBudget thinkingLevel includeThoughts")
		if !ok || thought["thinkingBudget"] != nil && thought["thinkingLevel"] != nil {
			return false, false
		}
		if v := thought["includeThoughts"]; v != nil {
			include, ok = v.(bool)
			if !ok {
				return false, false
			}
		}
		if v := thought["thinkingLevel"]; v != nil {
			level := strings.ToLower(chatString(v))
			switch level {
			case "minimal", "low", "medium", "high":
			default:
				return false, false
			}
			chat["reasoning_effort"] = level
		}
		if v := thought["thinkingBudget"]; v != nil {
			n, ok := protocolNumber(v)
			if !ok || n != math.Trunc(n) || n < -1 || n > math.MaxInt32 {
				return false, false
			}
			if n == 0 {
				chat["thinking"] = protocolObject{"type": "disabled"}
			} else if n > 0 {
				chat["thinking"] = protocolObject{"type": "enabled", "budget_tokens": n}
			}
		}
	}
	return include, protocolControls(chat, "") == nil
}

func geminiFunctions(body, chat protocolObject) bool {
	raw := body["tools"]
	if raw == nil && body["toolConfig"] == nil {
		return true
	}
	groups := chatList(raw)
	if chatMap(raw) != nil {
		groups = []any{raw}
	}
	if groups == nil {
		return false
	}
	var tools []any
	names := map[string]bool{}
	for _, v := range groups {
		group, ok := geminiFields(v, "functionDeclarations")
		if !ok || len(chatList(group["functionDeclarations"])) == 0 {
			return false
		}
		for _, d := range chatList(group["functionDeclarations"]) {
			fn, ok := geminiFields(d, "name description parameters parametersJsonSchema")
			name := chatString(fn["name"])
			if !ok || !protocolToolName.MatchString(name) || names[name] {
				return false
			}
			names[name] = true
			if schema := fn["parametersJsonSchema"]; schema != nil {
				if fn["parameters"] != nil {
					return false
				}
				fn["parameters"] = schema
				delete(fn, "parametersJsonSchema")
			}
			tools = append(tools, protocolObject{"type": "function", "function": fn})
		}
	}
	if v := body["toolConfig"]; v != nil {
		cfg, ok := geminiFields(v, "functionCallingConfig")
		fc, valid := geminiFields(cfg["functionCallingConfig"], "mode allowedFunctionNames")
		if !ok || !valid {
			return false
		}
		switch fc["mode"] {
		case nil, "AUTO":
			chat["tool_choice"] = "auto"
		case "NONE":
			chat["tool_choice"] = "none"
		case "ANY":
			if len(tools) == 0 {
				return false
			}
			chat["tool_choice"] = "required"
		default:
			return false
		}
		if rawNames := fc["allowedFunctionNames"]; rawNames != nil {
			list := chatList(rawNames)
			if len(list) == 0 || fc["mode"] != "ANY" {
				return false
			}
			var filtered []any
			allowed := map[string]bool{}
			for _, v := range list {
				name := chatString(v)
				if !names[name] || allowed[name] {
					return false
				}
				allowed[name] = true
			}
			for _, v := range tools {
				if allowed[chatString(chatMap(chatMap(v)["function"])["name"])] {
					filtered = append(filtered, v)
				}
			}
			tools = filtered
			if len(list) == 1 {
				chat["tool_choice"] = protocolObject{"type": "function", "function": protocolObject{"name": list[0]}}
			}
		}
	}
	if len(tools) > 0 {
		normalized := protocolObject{}
		if protocolTools("chat", protocolObject{"tools": tools}, normalized, nil) != nil {
			return false
		}
		chat["tools"] = normalized["tools"]
	}
	return true
}

func geminiMessages(body protocolObject) ([]any, bool) {
	var messages []any
	if system := body["systemInstruction"]; system != nil {
		text, ok := system.(string)
		if !ok {
			var lines []string
			for _, v := range chatList(chatMap(system)["parts"]) {
				p := chatMap(v)
				s, valid := p["text"].(string)
				if !valid || len(p) != 1 {
					return nil, false
				}
				if s != "" {
					lines = append(lines, s)
				}
			}
			if len(lines) == 0 {
				return nil, false
			}
			text = strings.TrimSpace(strings.Join(lines, "\n"))
		}
		if text != "" {
			messages = append(messages, protocolObject{"role": "system", "content": text})
		}
	}
	items := chatList(body["contents"])
	if chatMap(body["contents"]) != nil {
		items = []any{body["contents"]}
	}
	if len(items) == 0 {
		return nil, false
	}
	type invocation struct{ id, name string }
	var pending []invocation
	seen := map[string]bool{}
	for _, raw := range items {
		item := chatMap(raw)
		role := "user"
		switch item["role"] {
		case "model":
			role = "assistant"
		case "user", "function", nil:
		default:
			return nil, false
		}
		var text, thought []string
		var parts, calls []any
		images, responded := false, false
		for _, v := range chatList(item["parts"]) {
			part, ok := geminiFields(v, "text thought thoughtSignature inlineData functionCall functionResponse")
			if !ok {
				return nil, false
			}
			count := 0
			for _, key := range []string{"text", "inlineData", "functionCall", "functionResponse"} {
				if part[key] != nil {
					count++
				}
			}
			if count != 1 {
				return nil, false
			}
			switch {
			case part["text"] != nil:
				s, ok := part["text"].(string)
				if !ok {
					return nil, false
				}
				if part["thought"] == true {
					if role != "assistant" {
						return nil, false
					}
					thought = append(thought, s)
				} else if s != "" {
					text = append(text, s)
					parts = append(parts, protocolObject{"type": "text", "text": s})
				}
			case part["inlineData"] != nil:
				data, ok := geminiFields(part["inlineData"], "mimeType data")
				if !ok || role != "user" || chatString(data["mimeType"]) == "" {
					return nil, false
				}
				img, err := protocolImage(data, "responses")
				if err != nil {
					return nil, false
				}
				images = true
				parts = append(parts, img)
			case part["functionCall"] != nil:
				fn := chatMap(part["functionCall"])
				if role != "assistant" || !protocolKeys(fn, "id name args") || fn["args"] != nil && chatMap(fn["args"]) == nil {
					return nil, false
				}
				name, id := chatString(fn["name"]), chatString(fn["id"])
				if id == "" {
					id = responseID("call_")
				}
				call, err := protocolCall(id, name, fn["args"])
				if err != nil || seen[id] {
					return nil, false
				}
				seen[id] = true
				pending = append(pending, invocation{id, name})
				calls = append(calls, call)
			case part["functionResponse"] != nil:
				fn := chatMap(part["functionResponse"])
				if role != "user" || !protocolKeys(fn, "name id response") || chatMap(fn["response"]) == nil {
					return nil, false
				}
				id := chatString(fn["id"])
				found := -1
				for i, c := range pending {
					if c.name == fn["name"] && (id == "" || c.id == id) {
						found = i
						break
					}
				}
				if found < 0 {
					return nil, false
				}
				value, err := protocolJSON(fn["response"])
				if err != nil {
					return nil, false
				}
				messages = append(messages, protocolObject{"role": "tool", "tool_call_id": pending[found].id, "content": value})
				pending = append(pending[:found], pending[found+1:]...)
				responded = true
			}
		}
		s := strings.TrimSpace(strings.Join(text, "\n"))
		if s == "" && !images && len(calls) == 0 {
			if responded {
				continue
			}
			return nil, false
		}
		m := protocolObject{"role": role, "content": s}
		if images {
			m["content"] = parts
		}
		if len(calls) > 0 {
			m["tool_calls"] = calls
		}
		if len(thought) > 0 {
			m["reasoning_content"] = strings.Join(thought, "\n")
		}
		messages = append(messages, m)
	}
	return messages, len(pending) == 0
}
