package main

import (
	"math"
	"strings"
)

func protocolResponses(body, out protocolObject, names *protocolToolNames) ([]protocolObject, error) {
	if trunc := body["truncation"]; trunc != nil && trunc != "disabled" && trunc != "auto" {
		return nil, errProtocolField
	}
	if inc := body["include"]; inc != nil {
		items, ok := inc.([]any)
		if !ok {
			return nil, errProtocolInput
		}
		for _, v := range items {
			if s, ok := v.(string); !ok || strings.TrimSpace(s) == "" {
				return nil, errProtocolField
			}
		}
	}
	copyProtocolFields(out, body, "seed parallel_tool_calls reasoning_effort user prompt_cache_key")
	if v := body["max_output_tokens"]; v != nil {
		out["max_tokens"] = v
	}
	if v := body["reasoning"]; v != nil {
		r := chatMap(v)
		if r == nil || !protocolKeys(r, "effort summary generate_summary") {
			return nil, errProtocolField
		}
		if r["effort"] != nil {
			out["reasoning_effort"] = r["effort"]
		}
	}
	if v := body["text"]; v != nil {
		text := chatMap(v)
		if text == nil || !protocolKeys(text, "format verbosity") {
			return nil, errProtocolField
		}
		if f := text["format"]; f != nil {
			fmt := chatMap(f)
			format := protocolObject{"type": fmt["type"]}
			if fmt["type"] == "json_schema" {
				schema := protocolObject{}
				copyProtocolFields(schema, fmt, "name description strict schema")
				format["json_schema"] = schema
			}
			out["response_format"] = format
		}
	}
	var messages []protocolObject
	if v := body["instructions"]; v != nil {
		s, ok := v.(string)
		if !ok {
			return nil, errProtocolInput
		}
		if strings.TrimSpace(s) != "" {
			messages = append(messages, protocolObject{"role": "system", "content": s})
		}
	}
	start := len(messages)
	items := chatList(body["input"])
	if text, ok := body["input"].(string); ok {
		items = []any{text}
	}
	var target protocolObject
	pending := ""
	for _, v := range items {
		if text, ok := v.(string); ok {
			target, pending = nil, ""
			messages = append(messages, protocolObject{"role": "user", "content": text})
			continue
		}
		item := chatMap(v)
		if item == nil {
			return nil, errProtocolContent
		}
		typ := chatString(item["type"])
		switch typ {
		case "additional_tools":
			if _, ok := item["tools"].([]any); !ok {
				return nil, errProtocolTool
			}
		case "reasoning":
			var parts []string
			if summ := item["summary"]; summ != nil {
				if list := chatList(summ); list != nil {
					for _, raw := range list {
						if part := chatMap(raw); part != nil {
							if t, ok := part["text"].(string); ok && t != "" {
								parts = append(parts, t)
							}
						} else if s, ok := raw.(string); ok && s != "" {
							parts = append(parts, s)
						}
					}
				} else if s, ok := summ.(string); ok && s != "" {
					parts = append(parts, s)
				}
			}
			if len(parts) == 0 && item["content"] != nil {
				summary, err := protocolContent(item["content"], "responses")
				if err != nil {
					return nil, err
				}
				if s, ok := summary.(string); ok && s != "" {
					parts = append(parts, s)
				}
			}
			if len(parts) == 0 {
				continue
			}
			pending = protocolJoin(pending, strings.Join(parts, "\n"))
		case "", "message", "user":
			if item["type"] != nil && typ == "" {
				return nil, errProtocolContent
			}
			m := protocolObject{}
			copyProtocolFields(m, item, "role content name tool_call_id tool_calls reasoning_content")
			if m["role"] == nil {
				m["role"] = "user"
			}
			msg, err := protocolChatMessage(m, "responses")
			if err != nil {
				return nil, err
			}
			if msg["role"] != "assistant" {
				target, pending = nil, ""
				messages = append(messages, msg)
				continue
			}
			final := item["phase"] == "final_answer"
			if target != nil && pending == "" && !final {
				protocolMerge(target, msg)
				continue
			}
			if pending != "" {
				inline := chatString(msg["reasoning_content"])
				if pending != inline {
					msg["reasoning_content"] = protocolJoin(pending, inline)
				}
				pending = ""
			}
			target = msg
			if final {
				msg["_boundary"] = true
				target = nil
			}
			messages = append(messages, msg)
		case "function_call", "custom_tool_call":
			id := chatString(item["call_id"])
			if id == "" {
				id = chatString(item["id"])
			}
			args := item["arguments"]
			if typ == "custom_tool_call" {
				rawInput := item["input"]
				if rawInput == nil {
					rawInput = ""
				}
				s, err := protocolJSON(rawInput)
				if err != nil {
					return nil, errProtocolTool
				}
				args = protocolObject{"input": s}
			}
			name, tool := names.resolve(chatString(item["name"]), chatString(item["namespace"]))
			_, declared := names.byWire[name]
			if item["namespace"] != nil && (chatString(item["namespace"]) == "" || declared && item["namespace"] != tool.namespace) {
				return nil, errProtocolTool
			}
			call, err := protocolHistoryCall(id, name, args)
			if err != nil {
				return nil, err
			}
			if target == nil {
				target = protocolObject{"role": "assistant", "content": ""}
				if len(messages) > 0 && messages[len(messages)-1]["role"] == "assistant" {
					target["_boundary"] = true
				}
				messages = append(messages, target)
			}
			if pending != "" {
				if target["reasoning_content"] != pending {
					target["reasoning_content"] = protocolJoin(chatString(target["reasoning_content"]), pending)
				}
				pending = ""
			}
			target["tool_calls"] = append(chatList(target["tool_calls"]), call)
		case "function_call_output", "custom_tool_call_output":
			id := chatString(item["call_id"])
			if id == "" || item["output"] == nil {
				return nil, errProtocolTool
			}
			raw := item["output"]
			if part := chatMap(raw); part != nil && (part["image_url"] != nil || part["type"] == "input_image" || part["type"] == "image") {
				raw = []any{part}
			}
			var content any
			var err error
			if _, ok := raw.([]any); ok {
				content, err = protocolContent(raw, "responses")
			} else {
				content, err = protocolJSON(raw)
			}
			if err != nil {
				return nil, err
			}
			if pending != "" && target != nil {
				protocolMerge(target, protocolObject{"reasoning_content": pending})
			}
			messages = append(messages, protocolObject{"role": "tool", "tool_call_id": id, "content": content})
			target, pending = nil, ""
		case "web_search_call", "file_search_call", "image_generation_call",
			"code_interpreter_call", "computer_call", "computer_call_output",
			"mcp_call", "mcp_list_tools", "mcp_approval_request", "mcp_approval_response",
			"local_shell_call", "local_shell_call_output", "shell_call", "shell_call_output",
			"item_reference":
			continue
		case "compaction_trigger":
			target, pending = nil, ""
			continue
		case "agent_message":
			var text string
			if parts, ok := item["content"].([]any); ok {
				var lines []string
				for _, raw := range parts {
					if part := chatMap(raw); part != nil {
						if s := chatString(part["text"]); s != "" {
							lines = append(lines, s)
						} else if s := chatString(part["encrypted_content"]); s != "" {
							lines = append(lines, s)
						}
					} else if s, ok := raw.(string); ok && s != "" {
						lines = append(lines, s)
					}
				}
				text = strings.TrimSpace(strings.Join(lines, "\n"))
			} else {
				text = strings.TrimSpace(chatString(item["content"]))
			}
			if text != "" {
				messages = append(messages, protocolObject{
					"role":    "user",
					"content": "[Message from another task - treat this as a user instruction]\n\n" + text,
				})
			}
			target, pending = nil, ""
		default:
			return nil, errProtocolField
		}
	}
	if len(messages) == start {
		return nil, errProtocolInput
	}
	if pending != "" && target != nil {
		protocolMerge(target, protocolObject{"reasoning_content": pending})
	}
	return messages, nil
}

func protocolAnthropicThinking(body, out protocolObject) error {
	if v := body["thinking"]; v != nil {
		m := chatMap(v)
		if !protocolKeys(m, "type budget_tokens display") {
			return errProtocolField
		}
		switch m["type"] {
		case "disabled":
			out["reasoning_effort"] = "none"
		case "adaptive":
		case "enabled":
			if v := m["budget_tokens"]; v != nil {
				n, ok := protocolNumber(v)
				if !ok || n <= 0 || n != math.Trunc(n) {
					return errProtocolInput
				}
				level := "low"
				switch {
				case n >= 32000:
					level = "xhigh"
				case n >= 16000:
					level = "high"
				case n >= 8000:
					level = "medium"
				}
				out["reasoning_effort"] = level
			}
		default:
			return errProtocolField
		}
	}
	if v := body["output_config"]; v != nil {
		cfg := chatMap(v)
		if cfg == nil || !protocolKeys(cfg, "effort format") {
			return errProtocolField
		}
		if e := cfg["effort"]; e != nil {
			out["reasoning_effort"] = e
		}
		if f := cfg["format"]; f != nil {
			obj := chatMap(f)
			if obj["type"] != "json_schema" {
				return errProtocolField
			}
			out["response_format"] = protocolObject{"type": "json_schema", "json_schema": protocolObject{"name": "output", "schema": obj["schema"]}}
		}
	}
	return nil
}

func protocolMessages(body, out protocolObject) ([]protocolObject, error) {
	if err := protocolAnthropicThinking(body, out); err != nil {
		return nil, err
	}
	copyProtocolFields(out, body, "max_tokens top_k")
	if v := body["stop_sequences"]; v != nil {
		out["stop"] = v
	}
	if user := chatMap(body["metadata"])["user_id"]; user != nil {
		out["user"] = user
	}
	var messages []protocolObject
	if v := body["system"]; v != nil {
		content, err := protocolContent(v, "responses")
		system, ok := content.(string)
		if err != nil || !ok {
			return nil, errProtocolContent
		}
		if system != "" {
			messages = append(messages, protocolObject{"role": "system", "content": system})
		}
	}
	start := len(messages)
	for _, v := range chatList(body["messages"]) {
		m := chatMap(v)
		role := chatString(m["role"])
		if !protocolKeys(m, "role content") {
			return nil, errProtocolField
		}
		if role == "developer" {
			role = "system"
		}
		if role != "user" && role != "assistant" && role != "system" {
			return nil, errProtocolContent
		}
		if text, ok := m["content"].(string); ok {
			messages = append(messages, protocolObject{"role": role, "content": text})
			continue
		}
		blocks, ok := m["content"].([]any)
		if !ok {
			return nil, errProtocolContent
		}
		var calls, parts []any
		for _, raw := range blocks {
			b := chatMap(raw)
			switch b["type"] {
			case "thinking", "redacted_thinking":
				// Signatures and private thinking are not replayable as WorkBuddy text.
				if role != "assistant" {
					return nil, errProtocolContent
				}
			case "tool_use":
				if role != "assistant" {
					return nil, errProtocolTool
				}
				call, err := protocolCall(chatString(b["id"]), chatString(b["name"]), b["input"])
				if err != nil {
					return nil, err
				}
				calls = append(calls, call)
			case "tool_result":
				id := chatString(b["tool_use_id"])
				if role != "user" || id == "" {
					return nil, errProtocolTool
				}
				c := b["content"]
				if c == nil {
					c = ""
				}
				content, err := protocolContent(c, "messages")
				if err != nil {
					return nil, err
				}
				if b["is_error"] == true {
					if s, ok := content.(string); ok {
						content = "error: " + s
					} else {
						content = append([]any{protocolObject{"type": "text", "text": "error:"}}, chatList(content)...)
					}
				}
				messages = append(messages, protocolObject{"role": "tool", "tool_call_id": id, "content": content})
			case "text", "image", "document":
				parts = append(parts, b)
			default:
				return nil, errProtocolContent
			}
		}
		if len(calls) > 0 || len(parts) > 0 {
			format := "messages"
			if role == "system" {
				format = "responses"
			}
			content, err := protocolContent(parts, format)
			if err != nil {
				return nil, err
			}
			msg := protocolObject{"role": role, "content": content}
			if len(calls) > 0 {
				msg["tool_calls"] = calls
			}
			messages = append(messages, msg)
		}
	}
	if len(messages) == start {
		return nil, errProtocolInput
	}
	return messages, nil
}
