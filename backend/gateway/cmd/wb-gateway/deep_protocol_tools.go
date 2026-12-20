package main

import (
	"maps"
	"regexp"
	"strconv"
	"strings"
	"unicode/utf8"
)

var protocolToolName = regexp.MustCompile("^[A-Za-z0-9_-]{1,64}$")

const protocolCustomHint = "This is a freeform tool. Put the COMPLETE raw payload into the single 'input' string parameter, verbatim. Do not wrap it in JSON, do not wrap it in markdown code fences, do not add commentary."

func isResponsesServerWebSearch(typ any) bool {
	switch chatString(typ) {
	case "web_search", "web_search_preview", "web_search_preview_2025_03_11":
		return true
	}
	return false
}

func protocolTools(route string, body, out, plan protocolObject) error {
	var raw []any
	if v := body["tools"]; v != nil {
		items, ok := v.([]any)
		if !ok {
			return errProtocolTool
		}
		raw = append(raw, items...)
	}
	if v := body["functions"]; v != nil {
		items, ok := v.([]any)
		if !ok || body["tools"] != nil {
			return errProtocolTool
		}
		for _, item := range items {
			raw = append(raw, protocolObject{"type": "function", "function": item})
		}
	}
	if route == "responses" {
		for _, v := range chatList(body["input"]) {
			m := chatMap(v)
			if m["type"] == "additional_tools" {
				raw = append(raw, chatList(m["tools"])...)
			}
		}
	}
	seen := map[string]bool{}
	custom := protocolObject{}
	sanitizeOpts := currentSanitizeOptions()
	var tools []any
	var flat []protocolToolDefinition
	var names *protocolToolNames
	if route == "responses" {
		var err error
		flat, err = protocolExpandTools(raw)
		if err != nil {
			return err
		}
		names, err = protocolResponseToolNames(flat)
		if err != nil {
			return err
		}
		plan["tool_names"] = names
	} else {
		for _, item := range raw {
			flat = append(flat, protocolToolDefinition{body: chatMap(item)})
		}
	}
	for _, def := range flat {
		tool := def.body
		typ := tool["type"]
		if route == "responses" && tool != nil && isResponsesServerWebSearch(typ) {
			continue
		}
		if typ != nil && typ != "function" && !(typ == "custom" && route == "responses") && !(typ == "custom" && route == "messages" && tool["input_schema"] != nil) {
			return errProtocolTool
		}
		src := chatMap(tool["function"])
		nested := src != nil
		if !nested {
			src = tool
		}
		name := strings.TrimSpace(chatString(src["name"]))
		if names != nil {
			name = names.byIdentity[protocolToolIdentity{name, def.namespace}]
		}
		if !protocolToolName.MatchString(name) || seen[name] {
			return errProtocolTool
		}
		seen[name] = true
		fn := protocolObject{"name": name}
		copyProtocolFields(fn, src, "description strict")
		if src["description"] != nil {
			if _, ok := src["description"].(string); !ok {
				return errProtocolTool
			}
		}
		if !nested && route != "messages" && fn["description"] == nil {
			fn["description"] = ""
		}
		if src["strict"] != nil {
			if _, ok := src["strict"].(bool); !ok {
				return errProtocolTool
			}
		}
		params := src["parameters"]
		switch {
		case route == "messages" && !nested:
			if src["input_schema"] != nil {
				params = src["input_schema"]
			}
			if params == nil {
				return errProtocolTool
			}
		case typ == "custom":
			custom[name] = true
			hint := protocolCustomHint
			if def := chatString(chatMap(src["format"])["definition"]); def != "" {
				hint += "\n\nGrammar:\n" + def
			}
			fn["description"] = strings.TrimSpace(chatString(src["description"]) + "\n\n" + hint)
			params = protocolObject{"type": "object", "properties": protocolObject{"input": protocolObject{"type": "string", "description": "Complete raw payload for this tool, verbatim."}}, "required": []any{"input"}}
		}
		if desc, ok := fn["description"].(string); ok {
			fn["description"] = sanitizeToolDescription(desc, sanitizeOpts)
		}
		schema := chatMap(params)
		if schema == nil && params != nil {
			return errProtocolTool
		}
		if schema == nil {
			schema = protocolObject{}
		}
		if !protocolLocalRefs(schema, 0) {
			return errProtocolTool
		}
		schema = protocolDerefLocal(schema)
		normalized, err := protocolSchema(schema, 0)
		if err != nil {
			return err
		}
		fn["parameters"] = normalized
		tools = append(tools, protocolObject{"type": "function", "function": fn})
	}
	if len(tools) > 0 {
		out["tools"] = tools
	}
	if route == "responses" {
		if raw == nil {
			raw = []any{}
		}
		meta := protocolObject{"tools": raw, "parallel_tool_calls": true, "tool_choice": "auto"}
		copyProtocolFields(meta, body, "parallel_tool_calls tool_choice input")
		plan["response_meta"] = meta
		plan["custom_names"] = custom
	}
	choice := body["tool_choice"]
	if legacy := body["function_call"]; legacy != nil {
		if choice != nil || body["functions"] == nil {
			return errProtocolTool
		}
		choice = legacy
		if named := chatMap(legacy); named != nil {
			if !protocolKeys(named, "name") || !seen[chatString(named["name"])] {
				return errProtocolTool
			}
			choice = named["name"]
		}
	}
	if m := chatMap(choice); m["type"] == "allowed_tools" {
		// Restrict the actual upstream definitions, not just the selection hint.
		spec := m
		if m["allowed_tools"] != nil {
			if !protocolKeys(m, "type allowed_tools") {
				return errProtocolTool
			}
			spec = chatMap(m["allowed_tools"])
		}
		if !protocolKeys(spec, "type mode tools") || (spec["mode"] != "auto" && spec["mode"] != "required") {
			return errProtocolTool
		}
		allowed := map[string]bool{}
		for _, entry := range chatList(spec["tools"]) {
			ref := chatMap(entry)
			name := chatString(ref["name"])
			if fn := chatMap(ref["function"]); fn != nil {
				name = chatString(fn["name"])
			}
			name, id := names.resolve(name, chatString(ref["namespace"]))
			if ref["namespace"] != nil && (id.namespace == "" || ref["namespace"] != id.namespace) {
				return errProtocolTool
			}
			if !seen[name] || allowed[name] || (ref["type"] != "function" && ref["type"] != "custom") || (ref["type"] == "custom") != (custom[name] == true) {
				return errProtocolTool
			}
			allowed[name] = true
		}
		if len(allowed) == 0 {
			return errProtocolTool
		}
		var filtered []any
		for _, t := range tools {
			if allowed[chatString(chatMap(chatMap(t)["function"])["name"])] {
				filtered = append(filtered, t)
			}
		}
		out["tools"] = filtered
		choice = spec["mode"]
	}
	if choice == nil {
		return nil
	}
	value := chatString(choice)
	if m := chatMap(choice); m != nil {
		if !protocolKeys(m, "type name function namespace disable_parallel_tool_use") {
			return errProtocolTool
		}
		if route == "messages" && m["disable_parallel_tool_use"] == true {
			out["parallel_tool_calls"] = false
		}
		switch m["type"] {
		case "auto", "required", "none", "any":
			value = chatString(m["type"])
		case "function", "tool", "custom":
			value = chatString(m["name"])
			if fn := chatMap(m["function"]); fn != nil {
				value = chatString(fn["name"])
			}
			wire, id := names.resolve(value, chatString(m["namespace"]))
			value = wire
			if m["namespace"] != nil && (id.namespace == "" || m["namespace"] != id.namespace) {
				return errProtocolTool
			}
			if !seen[value] {
				return errProtocolTool
			}
		default:
			return errProtocolTool
		}
	}
	if route == "messages" && value == "any" {
		value = "required"
	}
	if value != "auto" && value != "none" && value != "required" && !seen[value] {
		return errProtocolTool
	}
	out["tool_choice"] = value
	return nil
}

var protocolSchemaTypes = map[string]string{"str": "string", "text": "string", "int": "integer", "bool": "boolean", "dict": "object", "list": "array", "float": "number"}

func protocolType(v any) (string, error) {
	kind := strings.ToLower(strings.TrimSpace(chatString(v)))
	if replacement := protocolSchemaTypes[kind]; replacement != "" {
		kind = replacement
	}
	switch kind {
	case "object", "array", "string", "number", "integer", "boolean", "null":
		return kind, nil
	}
	return "", errProtocolTool
}

func protocolHexDigit(b byte) bool {
	return (b >= '0' && b <= '9') || (b >= 'a' && b <= 'f') || (b >= 'A' && b <= 'F')
}

func protocolParseHex4(s string) (uint64, bool) {
	if len(s) < 4 {
		return 0, false
	}
	for i := 0; i < 4; i++ {
		if !protocolHexDigit(s[i]) {
			return 0, false
		}
	}
	v, err := strconv.ParseUint(s[:4], 16, 32)
	return v, err == nil
}

// Translate JSON Schema ECMA-262 \uXXXX escapes into Go RE2 \x{XXXX} syntax,
// preserving escaped backslashes and \Q...\E literals. Drop patterns that RE2
// still cannot compile (such as lookarounds or backreferences).
func protocolNormalizePattern(pattern string) (string, bool) {
	var b strings.Builder
	b.Grow(len(pattern))
	for i := 0; i < len(pattern); {
		if pattern[i] == '\\' && i+1 < len(pattern) {
			if pattern[i+1] == '\\' {
				b.WriteString(`\\`)
				i += 2
				continue
			}
			if pattern[i+1] == 'Q' {
				end := strings.Index(pattern[i+2:], `\E`)
				if end < 0 {
					b.WriteString(pattern[i:])
					break
				}
				b.WriteString(pattern[i : i+2+end+2])
				i += 2 + end + 2
				continue
			}
			if pattern[i+1] == 'u' {
				if hi, ok := protocolParseHex4(pattern[i+2:]); ok {
					if hi >= 0xD800 && hi <= 0xDBFF && i+12 <= len(pattern) && pattern[i+6] == '\\' && pattern[i+7] == 'u' {
						if lo, ok2 := protocolParseHex4(pattern[i+8:]); ok2 && lo >= 0xDC00 && lo <= 0xDFFF {
							cp := 0x10000 + ((hi - 0xD800) << 10) + (lo - 0xDC00)
							b.WriteString(`\x{`)
							b.WriteString(strings.ToUpper(strconv.FormatUint(cp, 16)))
							b.WriteByte('}')
							i += 12
							continue
						}
					}
					b.WriteString(`\x{`)
					b.WriteString(pattern[i+2 : i+6])
					b.WriteByte('}')
					i += 6
					continue
				}
			}
		}
		r, size := utf8.DecodeRuneInString(pattern[i:])
		if r >= 0xD800 && r <= 0xDFFF {
			b.WriteString(`\x{`)
			b.WriteString(strings.ToUpper(strconv.FormatInt(int64(r), 16)))
			b.WriteByte('}')
			i += size
			continue
		}
		b.WriteString(pattern[i : i+size])
		i += size
	}
	out := b.String()
	if _, err := regexp.Compile(out); err != nil {
		return "", false
	}
	return out, true
}

// Only descend through schema nodes, never into example values or defaults.
// Clone each changed node, since response_meta keeps the original tool list.
func protocolSchema(src protocolObject, depth int) (protocolObject, error) {
	if src == nil || depth > 64 {
		return nil, errProtocolTool
	}
	out := maps.Clone(src)
	for k, v := range src {
		if v == nil {
			delete(out, k)
			continue
		}
		switch k {
		case "$ref":
			if !strings.HasPrefix(chatString(v), "#/") {
				return nil, errProtocolTool
			}
		case "type":
			if depth == 0 {
				continue
			}
			if list, ok := v.([]any); ok {
				var types []string
				for _, x := range list {
					t, e := protocolType(x)
					if e != nil {
						return nil, e
					}
					types = append(types, t)
				}
				if len(types) == 0 {
					return nil, errProtocolTool
				}
				out[k] = types
			} else {
				t, e := protocolType(v)
				if e != nil {
					return nil, e
				}
				out[k] = t
			}
		case "properties", "definitions", "$defs":
			if chatMap(v) == nil {
				return nil, errProtocolTool
			}
			children := protocolObject{}
			for name, child := range chatMap(v) {
				node, err := protocolSchema(chatMap(child), depth+1)
				if err != nil {
					return nil, err
				}
				children[name] = node
			}
			out[k] = children
		case "items", "additionalProperties":
			if flag, ok := v.(bool); ok {
				out[k] = flag
				continue
			}
			if list, ok := v.([]any); ok && len(list) > 0 && k == "items" {
				v = list[0]
			}
			node, err := protocolSchema(chatMap(v), depth+1)
			if err != nil {
				return nil, err
			}
			out[k] = node
		case "oneOf", "allOf", "anyOf":
			list, ok := v.([]any)
			if !ok {
				return nil, errProtocolTool
			}
			nodes := []any{}
			for _, item := range list {
				node, err := protocolSchema(chatMap(item), depth+1)
				if err != nil {
					return nil, err
				}
				nodes = append(nodes, node)
			}
			out[k] = nodes
		case "required":
			list := chatList(v)
			if name, ok := v.(string); ok {
				list = []any{name}
			}
			var req []string
			for _, e := range list {
				if key := strings.TrimSpace(chatString(e)); key != "" {
					req = append(req, key)
				}
			}
			if len(req) > 0 {
				out[k] = req
			} else {
				delete(out, k)
			}
		case "minLength", "maxLength", "maximum", "minimum", "exclusiveMaximum", "exclusiveMinimum", "multipleOf", "minItems", "maxItems", "minProperties", "maxProperties":
			if _, ok := protocolNumber(v); !ok {
				n, err := strconv.ParseFloat(strings.TrimSpace(chatString(v)), 64)
				if err == nil {
					out[k] = n
				} else {
					delete(out, k)
				}
			}
		case "pattern":
			s, ok := v.(string)
			if !ok {
				delete(out, k)
				continue
			}
			if normalized, valid := protocolNormalizePattern(s); valid {
				out[k] = normalized
			} else {
				delete(out, k)
			}
		case "uniqueItems", "readOnly", "writeOnly", "deprecated":
			if _, ok := v.(bool); !ok {
				switch strings.ToLower(chatString(v)) {
				case "true":
					out[k] = true
				case "false":
					out[k] = false
				default:
					delete(out, k)
				}
			}
		}
	}
	if depth == 0 || out["type"] == nil && out["properties"] != nil {
		out["type"] = "object"
	}
	if out["type"] == "object" && out["properties"] == nil {
		out["properties"] = protocolObject{}
	}
	return out, nil
}

// Check even schema keywords that the normalizer passes through unchanged.
func protocolLocalRefs(value any, depth int) bool {
	if depth > 192 {
		return false
	}
	switch node := value.(type) {
	case protocolObject:
		for k, v := range node {
			switch k {
			case "$ref", "$dynamicRef", "$recursiveRef":
				if !strings.HasPrefix(chatString(v), "#") {
					return false
				}
			}
			if !protocolLocalRefs(v, depth+1) {
				return false
			}
		}
	case []any:
		for _, v := range node {
			if !protocolLocalRefs(v, depth+1) {
				return false
			}
		}
	}
	return true
}

func protocolHasLocalRef(value any, depth int) bool {
	if depth > 48 {
		return false
	}
	switch node := value.(type) {
	case protocolObject:
		if ref, ok := node["$ref"].(string); ok && strings.HasPrefix(ref, "#/") {
			return true
		}
		for k, v := range node {
			if k == "default" || k == "example" || k == "examples" || k == "const" || k == "enum" {
				continue
			}
			if protocolHasLocalRef(v, depth+1) {
				return true
			}
		}
	case []any:
		for _, v := range node {
			if protocolHasLocalRef(v, depth+1) {
				return true
			}
		}
	}
	return false
}

func protocolCloneValue(v any) any {
	switch x := v.(type) {
	case protocolObject:
		cp := make(protocolObject, len(x))
		for k, val := range x {
			cp[k] = protocolCloneValue(val)
		}
		return cp
	case []any:
		cp := make([]any, len(x))
		for i, val := range x {
			cp[i] = protocolCloneValue(val)
		}
		return cp
	default:
		return v
	}
}

func protocolLookupPointer(root protocolObject, pointer string) (protocolObject, bool) {
	if !strings.HasPrefix(pointer, "#/") {
		return nil, false
	}
	parts := strings.Split(pointer[2:], "/")
	var cur any = root
	for _, raw := range parts {
		key := strings.ReplaceAll(strings.ReplaceAll(raw, "~1", "/"), "~0", "~")
		switch n := cur.(type) {
		case protocolObject:
			next, ok := n[key]
			if !ok {
				return nil, false
			}
			cur = next
		case []any:
			idx, err := strconv.Atoi(key)
			if err != nil || idx < 0 || idx >= len(n) {
				return nil, false
			}
			cur = n[idx]
		default:
			return nil, false
		}
	}
	obj := chatMap(cur)
	return obj, obj != nil
}

// protocolDerefLocal inlines local `#/...` JSON Pointer $ref nodes inside
// schema positions (skipping default/example/examples/const/enum) and removes
// root $defs/definitions once every reference resolves cleanly.
func protocolDerefLocal(root protocolObject) protocolObject {
	if root == nil || !protocolHasLocalRef(root, 0) {
		return root
	}
	unresolved := false
	var walk func(v any, visiting map[string]bool, depth int) any
	walk = func(v any, visiting map[string]bool, depth int) any {
		if depth > 32 {
			unresolved = true
			return v
		}
		switch node := v.(type) {
		case []any:
			out := make([]any, len(node))
			for i, it := range node {
				out[i] = walk(it, visiting, depth+1)
			}
			return out
		case protocolObject:
			if ref, ok := node["$ref"].(string); ok && strings.HasPrefix(ref, "#/") {
				if visiting[ref] {
					unresolved = true
					return node
				}
				target, found := protocolLookupPointer(root, ref)
				if !found {
					unresolved = true
					return node
				}
				nextVisit := maps.Clone(visiting)
				if nextVisit == nil {
					nextVisit = map[string]bool{}
				}
				nextVisit[ref] = true
				resolved := chatMap(walk(protocolCloneValue(target), nextVisit, depth+1))
				if resolved == nil {
					unresolved = true
					return node
				}
				merged := maps.Clone(resolved)
				for k, val := range node {
					if k == "$ref" {
						continue
					}
					if k == "default" || k == "example" || k == "examples" || k == "const" || k == "enum" {
						merged[k] = val
					} else {
						merged[k] = walk(val, visiting, depth+1)
					}
				}
				return merged
			}
			out := make(protocolObject, len(node))
			for k, val := range node {
				if k == "default" || k == "example" || k == "examples" || k == "const" || k == "enum" {
					out[k] = val
				} else {
					out[k] = walk(val, visiting, depth+1)
				}
			}
			return out
		default:
			return v
		}
	}
	res := chatMap(walk(root, map[string]bool{}, 0))
	if res == nil {
		return root
	}
	if !unresolved && !protocolHasLocalRef(res, 0) {
		delete(res, "$defs")
		delete(res, "definitions")
	}
	return res
}
