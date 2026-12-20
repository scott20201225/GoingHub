package main

import (
	"encoding/base64"
	"encoding/json"
	"io"
	"maps"
	"net/url"
	"strings"
)

func protocolImage(part protocolObject, route string) (protocolObject, error) {
	image := protocolObject{}
	var uri string
	var data, mime string
	switch route {
	case "messages":
		src := chatMap(part["source"])
		switch src["type"] {
		case "base64":
			data = chatString(src["data"])
			mime = chatString(src["media_type"])
		case "url":
			uri = chatString(src["url"])
		default:
			return nil, errProtocolContent
		}
	case "chat", "responses":
		uri = chatString(part["image_url"])
		if o := chatMap(part["image_url"]); o != nil {
			uri = chatString(o["url"])
			if route == "chat" {
				copyProtocolFields(image, o, "detail")
			}
		}
		if uri == "" {
			uri = chatString(part["url"])
		}
		if uri == "" && route == "responses" {
			data = chatString(part["data"])
			mime = chatString(part["mime_type"])
			if mime == "" {
				mime = chatString(part["mimeType"])
			}
		}
	}
	if data != "" {
		if mime == "" {
			mime = "image/png"
		}
		uri = "data:" + mime + ";base64," + data
	}
	// No image fetching here. Reject local/file references and non-image data.
	if strings.HasPrefix(uri, "data:") {
		typ, blob, ok := strings.Cut(uri, ";base64,")
		if !ok || blob == "" {
			return nil, errProtocolContent
		}
		encoding := base64.StdEncoding
		if !strings.HasSuffix(blob, "=") {
			encoding = base64.RawStdEncoding
		}
		if n, err := io.Copy(io.Discard, base64.NewDecoder(encoding, strings.NewReader(blob))); err != nil || n == 0 {
			return nil, errProtocolContent
		}
		switch typ {
		case "data:image/png", "data:image/jpeg", "data:image/jpg", "data:image/webp", "data:image/gif":
		default:
			return nil, errProtocolContent
		}
	} else {
		u, err := url.Parse(uri)
		if err != nil || u.Hostname() == "" || u.User != nil || (u.Scheme != "http" && u.Scheme != "https") {
			return nil, errProtocolContent
		}
	}
	image["url"] = uri
	return protocolObject{"type": "image_url", "image_url": image}, nil
}

// Chat retains part arrays. Responses joins text with newlines, while
// Anthropic joins consecutive text blocks verbatim. Images stay structured
// even in tool results so base64 is never counted as plain prompt text.
func protocolContent(v any, route string) (any, error) {
	if s, ok := v.(string); ok {
		return s, nil
	}
	list, ok := v.([]any)
	if !ok {
		return nil, errProtocolContent
	}
	parts := make([]any, 0, len(list))
	var texts []string
	vision := false
	for _, raw := range list {
		m := chatMap(raw)
		if text, ok := raw.(string); ok && route != "chat" {
			m = protocolObject{"type": "text", "text": text}
		}
		var text string
		switch chatString(m["type"]) {
		case "input_image", "image_url", "image":
			img, err := protocolImage(m, route)
			if err != nil {
				return nil, err
			}
			vision = true
			parts = append(parts, img)
			continue
		case "text", "input_text", "output_text", "summary_text", "reasoning_text":
			if m["text"] != nil {
				text, ok = m["text"].(string)
				if !ok {
					return nil, errProtocolContent
				}
			}
		case "refusal":
			if m["refusal"] != nil {
				text, ok = m["refusal"].(string)
				if !ok {
					return nil, errProtocolContent
				}
			} else if m["text"] != nil {
				text, ok = m["text"].(string)
				if !ok {
					return nil, errProtocolContent
				}
			}
		case "input_file", "file":
			if route == "messages" {
				return nil, errProtocolContent
			}
			file := m
			if m["type"] == "file" {
				file = chatMap(m["file"])
			}
			var err error
			text, err = protocolTextFile(file)
			if err != nil {
				return nil, err
			}
		case "document":
			src := chatMap(m["source"])
			if route == "messages" && src["type"] == "base64" {
				var err error
				text, err = protocolTextFile(protocolObject{"filename": m["title"], "file_data": "data:" + chatString(src["media_type"]) + ";base64," + chatString(src["data"])})
				if err != nil {
					return nil, err
				}
				vision = true
				break
			}
			if route != "messages" || src["type"] != "text" {
				return nil, errProtocolContent
			}
			text, ok = src["data"].(string)
			if !ok {
				return nil, errProtocolContent
			}
			if title := chatString(m["title"]); title != "" {
				text = title + "\n" + text
			}
			vision = true
		default:
			if route == "responses" {
				if m == nil {
					return nil, errProtocolContent
				}
				if s, ok := m["text"].(string); ok && s != "" {
					text = s
					break
				}
				continue
			}
			return nil, errProtocolContent
		}
		if text != "" {
			texts = append(texts, text)
		} else {
			text = " "
		}
		parts = append(parts, protocolObject{"type": "text", "text": text})
	}
	if vision || route == "chat" {
		return parts, nil
	}
	if route == "responses" {
		return strings.Join(texts, "\n"), nil
	}
	return strings.Join(texts, ""), nil
}

func protocolJSON(v any) (string, error) {
	if s, ok := v.(string); ok {
		return s, nil
	}
	data, err := json.Marshal(v)
	if err != nil {
		return "", errProtocolInput
	}
	return string(data), nil
}

func protocolCall(id, name string, arguments any) (protocolObject, error) {
	if strings.TrimSpace(id) == "" || !protocolToolName.MatchString(name) {
		return nil, errProtocolTool
	}
	if arguments == nil || arguments == "" {
		arguments = "{}"
	}
	args, err := protocolJSON(arguments)
	if err != nil || !json.Valid([]byte(args)) {
		return nil, errProtocolTool
	}
	return protocolObject{"id": id, "type": "function", "function": protocolObject{"name": name, "arguments": args}}, nil
}

// Mark truncated historical JSON-object arguments so protocolHistory can drop
// the call together with its paired tool result(s), never repair it into a new
// executable call.
func protocolHistoryCall(id, name string, args any) (protocolObject, error) {
	call, err := protocolCall(id, name, args)
	if err == nil {
		return call, nil
	}
	raw, ok := args.(string)
	if !ok || !strings.HasPrefix(strings.TrimSpace(raw), "{") {
		return nil, err
	}
	var value json.RawMessage
	if e := json.NewDecoder(strings.NewReader(raw)).Decode(&value); e != io.ErrUnexpectedEOF {
		return nil, err
	}
	call, err = protocolCall(id, name, "{}")
	if err != nil {
		return nil, err
	}
	chatMap(call["function"])["arguments"] = raw
	call["_truncated"] = true
	return call, nil
}

func protocolChatMessage(item protocolObject, route string) (protocolObject, error) {
	role := chatString(item["role"])
	if role == "developer" {
		role = "system"
	} else if role == "function" && route == "responses" {
		if item["tool_call_id"] != nil {
			role = "tool"
		} else {
			role = "user"
		}
	}
	switch role {
	case "system", "assistant", "user", "tool":
	default:
		return nil, errProtocolContent
	}
	msg := protocolObject{"role": role}
	if name := chatString(item["name"]); name != "" {
		msg["name"] = name
	}
	if role == "tool" {
		id := chatString(item["tool_call_id"])
		if id == "" {
			return nil, errProtocolTool
		}
		msg["tool_call_id"] = id
	} else if item["tool_call_id"] != nil {
		return nil, errProtocolTool
	}
	if role == "assistant" {
		for _, k := range []string{"reasoning", "reasoning_content"} {
			if v := item[k]; v != nil {
				if _, ok := v.(string); !ok {
					return nil, errProtocolContent
				}
				msg[k] = v
			}
		}
		if raw := item["tool_calls"]; raw != nil {
			calls, ok := raw.([]any)
			if !ok {
				return nil, errProtocolTool
			}
			var converted []any
			for _, v := range calls {
				tc := chatMap(v)
				fn := chatMap(tc["function"])
				if tc["type"] != nil && tc["type"] != "function" {
					return nil, errProtocolTool
				}
				c, err := protocolHistoryCall(chatString(tc["id"]), chatString(fn["name"]), fn["arguments"])
				if err != nil {
					return nil, err
				}
				converted = append(converted, c)
			}
			if len(converted) > 0 {
				msg["tool_calls"] = converted
			}
		}
	} else if item["tool_calls"] != nil {
		return nil, errProtocolTool
	}
	if item["content"] == nil && role == "assistant" && (msg["tool_calls"] != nil || msg["reasoning_content"] != nil) {
		msg["content"] = ""
	} else {
		content, err := protocolContent(item["content"], route)
		if err != nil {
			return nil, err
		}
		msg["content"] = content
	}
	return msg, nil
}

func protocolChatMessages(raw any) ([]protocolObject, error) {
	var out []protocolObject
	var pendingName, pendingID string
	for _, v := range chatList(raw) {
		item := chatMap(v)
		// Legacy Chat function_call has no call_id. Bind only the immediately
		// following same-name function result, without mutating the client body.
		if item["role"] == "function" {
			if pendingID == "" || item["name"] != pendingName || !protocolKeys(item, "role name content") {
				return nil, errProtocolTool
			}
			item = protocolObject{"role": "tool", "tool_call_id": pendingID, "content": item["content"]}
			pendingName, pendingID = "", ""
		} else if pendingID != "" {
			return nil, errProtocolTool
		}
		if f := item["function_call"]; f != nil {
			fn := chatMap(f)
			if item["role"] != "assistant" || item["tool_calls"] != nil || !protocolKeys(fn, "name arguments") {
				return nil, errProtocolTool
			}
			pendingName, pendingID = chatString(fn["name"]), responseID("call_")
			item = maps.Clone(item)
			delete(item, "function_call")
			item["tool_calls"] = []any{protocolObject{"type": "function", "id": pendingID, "function": fn}}
		}
		fields, ok := protocolAcceptHints(item, "role content name tool_calls tool_call_id reasoning_content reasoning refusal", protocolChatMessageHints)
		if !ok || !protocolKeys(item, fields) {
			return nil, errProtocolField
		}
		if item["refusal"] != nil && item["refusal"] != "" {
			return nil, errProtocolField
		}
		m, err := protocolChatMessage(item, "chat")
		if err != nil {
			return nil, err
		}
		out = append(out, m)
	}
	if pendingID != "" {
		return nil, errProtocolTool
	}
	return out, nil
}

func protocolJoin(a, b string) string {
	if a == "" {
		return b
	}
	if b == "" {
		return a
	}
	return a + "\n" + b
}

func protocolMerge(dst, src protocolObject) {
	a, b := dst["content"], src["content"]
	if a == nil || a == "" {
		dst["content"] = b
	} else if b != nil && b != "" {
		s, sa := a.(string)
		t, sb := b.(string)
		if sa && sb {
			dst["content"] = protocolJoin(s, t)
		} else {
			parts := func(v any) []any {
				if s, ok := v.(string); ok {
					return []any{protocolObject{"type": "text", "text": s}}
				}
				return chatList(v)
			}
			dst["content"] = append(parts(a), parts(b)...)
		}
	}
	if c := chatList(src["tool_calls"]); len(c) > 0 {
		dst["tool_calls"] = append(chatList(dst["tool_calls"]), c...)
	}
	for _, k := range []string{"reasoning_content", "reasoning"} {
		if b := chatString(src[k]); b != "" && dst[k] != b {
			dst[k] = protocolJoin(chatString(dst[k]), b)
		}
	}
}

func protocolHasContent(content any) bool {
	switch v := content.(type) {
	case string:
		return strings.TrimSpace(v) != ""
	case []any:
		for _, raw := range v {
			part := chatMap(raw)
			if part == nil {
				continue
			}
			if part["type"] != "text" {
				return true
			}
			if text, ok := part["text"].(string); ok && strings.TrimSpace(text) != "" {
				return true
			}
		}
	}
	return false
}

// Pair calls by ID, preserving the arrival order of results even when a
// client interleaves parallel calls and replies or sends a result early.
func protocolHistory(messages []protocolObject, model, effort string) ([]protocolObject, error) {
	var merged []protocolObject
	trace := false
	for _, m := range messages {
		if m["role"] == "assistant" {
			if m["reasoning_content"] != nil || chatString(m["reasoning"]) != "" {
				trace = true
			}
			if len(merged) > 0 {
				prev := merged[len(merged)-1]
				if prev["role"] == "assistant" && prev["_boundary"] == nil && m["_boundary"] == nil && prev["tool_calls"] != nil && (m["tool_calls"] != nil || prev["content"] == "") {
					protocolMerge(prev, m)
					continue
				}
			}
		}
		merged = append(merged, m)
	}
	owners := map[string]int{}
	dropped := map[string]bool{}
	results := map[int][]protocolObject{}
	for i, m := range merged {
		for _, v := range chatList(m["tool_calls"]) {
			c := chatMap(v)
			id := chatString(c["id"])
			if _, ok := owners[id]; ok {
				return nil, errProtocolTool
			}
			owners[id] = i
			if c["_truncated"] == true {
				dropped[id] = true
			}
		}
	}
	seen := map[string]bool{}
	for _, m := range merged {
		if m["role"] == "tool" {
			id := chatString(m["tool_call_id"])
			if dropped[id] {
				continue
			}
			if owner, ok := owners[id]; ok && !seen[id] {
				seen[id] = true
				results[owner] = append(results[owner], m)
			}
		}
	}
	lower := strings.ToLower(model)
	family, _, _ := strings.Cut(lower, "-")
	out := make([]protocolObject, 0, len(merged))
	for i, m := range merged {
		if m["role"] == "tool" {
			continue
		}
		delete(m, "_boundary")
		if m["role"] == "assistant" {
			hadTruncated := false
			if calls := chatList(m["tool_calls"]); len(calls) > 0 {
				var kept []any
				for _, v := range calls {
					c := chatMap(v)
					id := chatString(c["id"])
					if c["_truncated"] == true || dropped[id] {
						hadTruncated = true
						continue
					}
					if seen[id] {
						kept = append(kept, v)
					}
				}
				if len(kept) == 0 {
					delete(m, "tool_calls")
					if hadTruncated && !protocolHasContent(m["content"]) {
						continue
					}
				} else {
					m["tool_calls"] = kept
				}
			}
			rc, legacy := chatString(m["reasoning_content"]), chatString(m["reasoning"])
			if strings.HasPrefix(lower, "deepseek") && (effort != "none" || trace) {
				if m["reasoning_content"] == nil {
					rc = legacy
					m["reasoning_content"] = rc
				}
				if legacy == "" {
					if rc == "" {
						rc = " "
					}
					m["reasoning"] = rc
				}
			}
			switch family {
			case "kimi", "glm", "minimax", "mimo", "step", "space":
				if (family != "space" || strings.HasPrefix(lower, "space-bunny")) && strings.TrimSpace(rc) != "" && strings.TrimSpace(legacy) == "" {
					m["reasoning"] = rc
				}
			}
		}
		out = append(out, m)
		out = append(out, results[i]...)
	}
	return out, nil
}
