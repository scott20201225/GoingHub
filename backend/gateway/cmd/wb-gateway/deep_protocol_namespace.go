package main

import (
	"maps"
	"strings"
)

// Keep the caller's original definitions for Responses metadata. A duplicate
// bare name is ambiguous on the Chat wire and is rejected by protocolTools.
func protocolExpandTools(raw []any) ([]any, protocolObject, error) {
	var flat []any
	names := protocolObject{}
	var walk func([]any, string, int) error
	walk = func(items []any, parent string, depth int) error {
		if depth > 8 {
			return errProtocolTool
		}
		for _, v := range items {
			m := chatMap(v)
			if m["type"] == "namespace" {
				ns := chatString(m["name"])
				if !protocolToolName.MatchString(ns) {
					return errProtocolTool
				}
				if parent != "" {
					ns = parent + "__" + ns
				}
				var children []any
				for _, k := range []string{"tools", "children", "functions"} {
					if m[k] != nil {
						if children != nil || len(chatList(m[k])) == 0 {
							return errProtocolTool
						}
						children = chatList(m[k])
					}
				}
				if children == nil {
					return errProtocolTool
				}
				if err := walk(children, ns, depth+1); err != nil {
					return err
				}
				continue
			}
			if parent != "" {
				src := chatMap(m["function"])
				if src == nil {
					src = m
					if m["parameters"] == nil && m["input_schema"] != nil {
						m = maps.Clone(m)
						m["parameters"] = m["input_schema"]
					}
				}
				childName := strings.TrimSpace(chatString(src["name"]))
				if !protocolToolName.MatchString(childName) {
					return errProtocolTool
				}
				names[childName] = parent
			}
			flat = append(flat, m)
		}
		return nil
	}
	err := walk(raw, "", 0)
	return flat, names, err
}

// Only restore prefixes that match a declared namespace exactly.
func protocolResolveTool(name string, names protocolObject) (string, string) {
	if ns, ok := names[name].(string); ok {
		return name, ns
	}
	// Look up only candidate suffixes; avoid scanning the full catalog on
	// every tool history item. Reject ambiguous qualified spellings.
	if len(names) == 0 || len(name) > 8*66+64 {
		return name, ""
	}
	qualified := strings.ReplaceAll(name, "::", "__")
	var matched, namespace string
	for i := 1; i+2 < len(qualified); i++ {
		if qualified[i:i+2] != "__" {
			continue
		}
		bare := qualified[i+2:]
		if ns, ok := names[bare].(string); ok && ns == qualified[:i] {
			if matched != "" {
				return name, ""
			}
			matched, namespace = bare, ns
		}
	}
	if matched != "" {
		return matched, namespace
	}
	return name, ""
}
