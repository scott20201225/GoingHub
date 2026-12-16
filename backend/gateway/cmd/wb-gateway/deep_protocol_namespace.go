package main

import (
	"crypto/sha256"
	"fmt"
	"maps"
	"strings"
)

type protocolToolIdentity struct {
	name, namespace string
}

type protocolToolDefinition struct {
	body      protocolObject
	namespace string
}

type protocolToolNames struct {
	byIdentity map[protocolToolIdentity]string
	byWire     map[string]protocolToolIdentity
}

func protocolExpandTools(raw []any) ([]protocolToolDefinition, error) {
	var flat []protocolToolDefinition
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
				if !protocolToolName.MatchString(strings.TrimSpace(chatString(src["name"]))) {
					return errProtocolTool
				}
			}
			flat = append(flat, protocolToolDefinition{body: m, namespace: parent})
		}
		return nil
	}
	err := walk(raw, "", 0)
	return flat, err
}

func protocolResponseToolNames(definitions []protocolToolDefinition) (*protocolToolNames, error) {
	counts := make(map[string]int)
	names := &protocolToolNames{
		byIdentity: make(map[protocolToolIdentity]string),
		byWire:     make(map[string]protocolToolIdentity),
	}
	for _, def := range definitions {
		if def.namespace == "" && isResponsesServerWebSearch(def.body["type"]) {
			continue
		}
		src := chatMap(def.body["function"])
		if src == nil {
			src = def.body
		}
		name := strings.TrimSpace(chatString(src["name"]))
		id := protocolToolIdentity{name, def.namespace}
		if _, exists := names.byIdentity[id]; exists || !protocolToolName.MatchString(name) {
			return nil, errProtocolTool
		}
		names.byIdentity[id] = name
		counts[name]++
	}
	// Reserve every bare name before generating aliases, including names that
	// will only be used as qualified references by the client.
	for id, wire := range names.byIdentity {
		if counts[id.name] == 1 || id.namespace == "" {
			names.byWire[wire] = id
		}
	}
	for id := range names.byIdentity {
		if counts[id.name] == 1 || id.namespace == "" {
			continue
		}
		for attempt := 0; ; attempt++ {
			digest := sha256.Sum256([]byte(fmt.Sprintf("%s\x00%s\x00%d", id.namespace, id.name, attempt)))
			prefix := id.name
			if len(prefix) > 46 {
				prefix = prefix[:46]
			}
			wire := fmt.Sprintf("%s__%x", prefix, digest[:8])
			if _, used := names.byWire[wire]; used || counts[wire] != 0 {
				continue
			}
			names.byWire[wire] = id
			names.byIdentity[id] = wire
			break
		}
	}
	return names, nil
}

// Accept the wire name and the legacy qualified spellings when they identify
// a declared tool. An explicit namespace disambiguates a bare tool name.
func (names *protocolToolNames) resolve(name, namespace string) (string, protocolToolIdentity) {
	unknown := protocolToolIdentity{name: name}
	if names == nil {
		return name, unknown
	}
	if namespace != "" {
		id := protocolToolIdentity{name, namespace}
		if wire, ok := names.byIdentity[id]; ok {
			return wire, id
		}
	}
	if id, ok := names.byWire[name]; ok {
		return name, id
	}
	// Look up only candidate suffixes; avoid scanning the full catalog on
	// every tool history item. Reject ambiguous qualified spellings.
	if len(name) > 9*66+64 {
		return name, unknown
	}
	qualified := strings.ReplaceAll(name, "::", "__")
	var matched string
	var identity protocolToolIdentity
	for i := 1; i+2 < len(qualified); i++ {
		if qualified[i:i+2] != "__" {
			continue
		}
		id := protocolToolIdentity{qualified[i+2:], qualified[:i]}
		if wire, ok := names.byIdentity[id]; ok {
			if matched != "" {
				return name, unknown
			}
			matched, identity = wire, id
		}
	}
	if matched != "" {
		return matched, identity
	}
	return name, unknown
}
