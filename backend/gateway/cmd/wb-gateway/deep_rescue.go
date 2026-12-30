package main

import (
	"bytes"
	"container/list"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"regexp"
	"strings"
	"sync"
	"time"
)

const (
	rescueMaxStage          = 3
	rescueDefaultTTL        = 30 * time.Minute
	rescueDefaultMaxEntries = 1024
	rescueToolDescMaxRunes  = 120
	rescueContextPrefix     = "[Context]\n"
	rescueDegradedPrompt    = "You are a helpful assistant. Respond in the user's language, follow the user's instructions, and be direct and concise."
)

var rescueStageLabels = map[int]string{
	1: "split_system",
	2: "strip_system",
	3: "neutral_minimal",
}

var channelRejectCodeRe = regexp.MustCompile(`"code"\s*:\s*"?11128([^0-9]|$)`)

func isChannelRejection(status int, detail []byte) bool {
	if status != http.StatusBadRequest && status != http.StatusForbidden {
		return false
	}
	if len(detail) == 0 {
		return false
	}
	low := bytes.ToLower(detail)
	return bytes.Contains(low, []byte("11-128")) ||
		bytes.Contains(low, []byte("unapproved channel")) ||
		channelRejectCodeRe.Match(low)
}

func rescueContentToText(content any) string {
	switch v := content.(type) {
	case nil:
		return ""
	case string:
		return v
	case []any:
		parts := make([]string, 0, len(v))
		for _, item := range v {
			switch it := item.(type) {
			case string:
				parts = append(parts, it)
			case map[string]any:
				if txt, ok := it["text"].(string); ok {
					parts = append(parts, txt)
				} else if b, err := json.Marshal(it); err == nil {
					parts = append(parts, string(b))
				}
			default:
				if b, err := json.Marshal(it); err == nil {
					parts = append(parts, string(b))
				}
			}
		}
		return strings.Join(parts, "\n")
	case map[string]any:
		if b, err := json.Marshal(v); err == nil {
			return string(b)
		}
	default:
		if b, err := json.Marshal(v); err == nil {
			return string(b)
		}
	}
	return ""
}

func rescueExtractSystemBlob(messages []any) string {
	var chunks []string
	for _, raw := range messages {
		msg, ok := raw.(map[string]any)
		if !ok {
			continue
		}
		role, _ := msg["role"].(string)
		if role == "system" || role == "developer" {
			chunks = append(chunks, rescueContentToText(msg["content"]))
		}
	}
	return strings.Join(chunks, "\n\n")
}

func rescueExtractToolsBlob(tools []any) string {
	if len(tools) == 0 {
		return ""
	}
	b, err := json.Marshal(tools)
	if err != nil {
		return ""
	}
	return string(b)
}

func rescueKeyFromBody(realm, model, promptMode string, rawBody []byte) string {
	var body map[string]any
	dec := json.NewDecoder(bytes.NewReader(rawBody))
	dec.UseNumber()
	if err := dec.Decode(&body); err != nil {
		return ""
	}
	messages, _ := body["messages"].([]any)
	tools, _ := body["tools"].([]any)
	return rescueKey(realm, model, promptMode, messages, tools)
}

func rescueKey(realm, model, promptMode string, messages, tools []any) string {
	if promptMode == "" {
		promptMode = "passthrough"
	}
	material := []string{
		realm,
		model,
		promptMode,
		rescueExtractSystemBlob(messages),
		rescueExtractToolsBlob(tools),
	}
	raw, err := json.Marshal(material)
	if err != nil {
		return ""
	}
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:])
}

func rescueCloneMap(src map[string]any) map[string]any {
	out := make(map[string]any, len(src))
	for k, v := range src {
		out[k] = v
	}
	return out
}

func rescuePrependContext(msg map[string]any, contextText string) map[string]any {
	prefix := rescueContextPrefix + contextText + "\n\n"
	copied := rescueCloneMap(msg)
	switch content := copied["content"].(type) {
	case []any:
		next := make([]any, 0, len(content)+1)
		next = append(next, map[string]any{"type": "text", "text": prefix})
		next = append(next, content...)
		copied["content"] = next
	case nil:
		copied["content"] = strings.TrimRight(prefix, "\n")
	case string:
		copied["content"] = prefix + content
	default:
		copied["content"] = prefix + rescueContentToText(content)
	}
	return copied
}

func rescueStripContextPrefix(msg map[string]any) map[string]any {
	switch content := msg["content"].(type) {
	case string:
		if strings.HasPrefix(content, rescueContextPrefix) {
			if sep := strings.Index(content, "\n\n"); sep != -1 {
				copied := rescueCloneMap(msg)
				copied["content"] = content[sep+2:]
				return copied
			}
		}
	case []any:
		if len(content) > 0 {
			if first, ok := content[0].(map[string]any); ok {
				if typ, _ := first["type"].(string); typ == "text" {
					if txt, _ := first["text"].(string); strings.HasPrefix(txt, rescueContextPrefix) {
						copied := rescueCloneMap(msg)
						rest := make([]any, len(content)-1)
						copy(rest, content[1:])
						copied["content"] = rest
						return copied
					}
				}
			}
		}
	}
	return msg
}

func rescueCompactDescription(text string, limit int) string {
	s := strings.TrimSpace(text)
	runes := []rune(s)
	if len(runes) <= limit {
		return s
	}
	return strings.TrimRight(string(runes[:limit]), " \t\r\n")
}

func rescueNeutralizeTools(tools []any) []any {
	out := make([]any, 0, len(tools))
	for _, raw := range tools {
		tool, ok := raw.(map[string]any)
		if !ok {
			out = append(out, raw)
			continue
		}
		tcopy := rescueCloneMap(tool)
		if desc, ok := tcopy["description"].(string); ok {
			tcopy["description"] = rescueCompactDescription(desc, rescueToolDescMaxRunes)
		}
		if fn, ok := tcopy["function"].(map[string]any); ok {
			fncopy := rescueCloneMap(fn)
			if desc, ok := fncopy["description"].(string); ok {
				fncopy["description"] = rescueCompactDescription(desc, rescueToolDescMaxRunes)
			}
			tcopy["function"] = fncopy
		}
		out = append(out, tcopy)
	}
	return out
}

func rescueRewriteSystem(messages []any, systemPrompt string) []any {
	kept := make([]any, 0, len(messages)+1)
	kept = append(kept, map[string]any{"role": "system", "content": systemPrompt})
	for _, raw := range messages {
		if msg, ok := raw.(map[string]any); ok {
			role, _ := msg["role"].(string)
			if role == "system" || role == "developer" {
				continue
			}
		}
		kept = append(kept, raw)
	}
	return kept
}

func applyRescueStage(body map[string]any, stage int) map[string]any {
	if body == nil || stage <= 0 {
		return body
	}
	out := rescueCloneMap(body)
	msgs, _ := body["messages"].([]any)

	switch stage {
	case 1:
		var sysParts []string
		nonSys := make([]any, 0, len(msgs))
		for _, raw := range msgs {
			if msg, ok := raw.(map[string]any); ok {
				role, _ := msg["role"].(string)
				if role == "system" || role == "developer" {
					if txt := strings.TrimSpace(rescueContentToText(msg["content"])); txt != "" {
						sysParts = append(sysParts, txt)
					}
					continue
				}
			}
			nonSys = append(nonSys, raw)
		}
		if len(sysParts) > 0 {
			combined := strings.Join(sysParts, "\n\n")
			placed := false
			rebuilt := make([]any, 0, len(nonSys)+1)
			for _, raw := range nonSys {
				if !placed {
					if msg, ok := raw.(map[string]any); ok {
						if role, _ := msg["role"].(string); role == "user" {
							rebuilt = append(rebuilt, rescuePrependContext(msg, combined))
							placed = true
							continue
						}
					}
				}
				rebuilt = append(rebuilt, raw)
			}
			if !placed {
				rebuilt = append([]any{map[string]any{"role": "user", "content": combined}}, rebuilt...)
			}
			nonSys = rebuilt
		}
		nextMsgs := make([]any, 0, len(nonSys)+1)
		nextMsgs = append(nextMsgs, map[string]any{"role": "system", "content": rescueDegradedPrompt})
		nextMsgs = append(nextMsgs, nonSys...)
		out["messages"] = nextMsgs
		return out
	case 2:
		out["messages"] = rescueRewriteSystem(msgs, rescueDegradedPrompt)
		return out
	default:
		rewritten := rescueRewriteSystem(msgs, rescueDegradedPrompt)
		cleaned := make([]any, 0, len(rewritten))
		strippedFirst := false
		for _, raw := range rewritten {
			if !strippedFirst {
				if msg, ok := raw.(map[string]any); ok {
					if role, _ := msg["role"].(string); role == "user" {
						cleaned = append(cleaned, rescueStripContextPrefix(msg))
						strippedFirst = true
						continue
					}
				}
			}
			cleaned = append(cleaned, raw)
		}
		out["messages"] = cleaned
		if tools, ok := out["tools"].([]any); ok && len(tools) > 0 {
			out["tools"] = rescueNeutralizeTools(tools)
		}
		return out
	}
}

func applyRescueStageJSON(rawBody []byte, stage int) ([]byte, error) {
	if stage <= 0 {
		return rawBody, nil
	}
	var body map[string]any
	dec := json.NewDecoder(bytes.NewReader(rawBody))
	dec.UseNumber()
	if err := dec.Decode(&body); err != nil {
		return nil, err
	}
	next := applyRescueStage(body, stage)
	return json.Marshal(next)
}

type rescueEntry struct {
	key       string
	stage     int
	expiresAt time.Time
}

type contentRescueMemory struct {
	mu         sync.Mutex
	ttl        time.Duration
	maxEntries int
	order      *list.List
	entries    map[string]*list.Element
}

func newContentRescueMemory(ttl time.Duration, maxEntries int) *contentRescueMemory {
	if ttl <= 0 {
		ttl = rescueDefaultTTL
	}
	if maxEntries < 1 {
		maxEntries = rescueDefaultMaxEntries
	}
	return &contentRescueMemory{
		ttl:        ttl,
		maxEntries: maxEntries,
		order:      list.New(),
		entries:    make(map[string]*list.Element),
	}
}

func (m *contentRescueMemory) isEmpty() bool {
	if m == nil {
		return true
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	return len(m.entries) == 0
}

func (m *contentRescueMemory) pruneLocked(now time.Time) {
	for el := m.order.Front(); el != nil; {
		next := el.Next()
		ent := el.Value.(*rescueEntry)
		if !now.Before(ent.expiresAt) {
			m.order.Remove(el)
			delete(m.entries, ent.key)
		}
		el = next
	}
}

func (m *contentRescueMemory) get(key string, now time.Time) int {
	if m == nil || key == "" {
		return 0
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	el, ok := m.entries[key]
	if !ok {
		return 0
	}
	ent := el.Value.(*rescueEntry)
	if !now.Before(ent.expiresAt) {
		m.order.Remove(el)
		delete(m.entries, key)
		return 0
	}
	m.order.MoveToBack(el)
	return ent.stage
}

func (m *contentRescueMemory) remember(key string, stage int, now time.Time) bool {
	if m == nil || key == "" || stage < 1 || stage > rescueMaxStage {
		return false
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	m.pruneLocked(now)
	if el, ok := m.entries[key]; ok {
		ent := el.Value.(*rescueEntry)
		ent.stage = stage
		ent.expiresAt = now.Add(m.ttl)
		m.order.MoveToBack(el)
		return true
	}
	el := m.order.PushBack(&rescueEntry{
		key:       key,
		stage:     stage,
		expiresAt: now.Add(m.ttl),
	})
	m.entries[key] = el
	for len(m.entries) > m.maxEntries {
		front := m.order.Front()
		if front == nil {
			break
		}
		ent := front.Value.(*rescueEntry)
		m.order.Remove(front)
		delete(m.entries, ent.key)
	}
	return true
}

func (m *contentRescueMemory) invalidate(key string) bool {
	if m == nil || key == "" {
		return false
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	el, ok := m.entries[key]
	if !ok {
		return false
	}
	m.order.Remove(el)
	delete(m.entries, key)
	return true
}

func (m *contentRescueMemory) reset() {
	if m == nil {
		return
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	m.order.Init()
	clear(m.entries)
}

func (m *contentRescueMemory) stats(now time.Time) map[string]any {
	if m == nil {
		return map[string]any{
			"entries":     0,
			"ttl_seconds": rescueDefaultTTL.Seconds(),
			"max_entries": rescueDefaultMaxEntries,
		}
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	m.pruneLocked(now)
	return map[string]any{
		"entries":     len(m.entries),
		"ttl_seconds": m.ttl.Seconds(),
		"max_entries": m.maxEntries,
	}
}

// CodeBuddy 11153 ("must end with a user message") request-level rescue.
// Inserting an empty assistant message between trailing tool results and the
// trailing user message satisfies the upstream check without rotating accounts.
func repairAfterToolsRequest(raw []byte) ([]byte, bool) {
	var obj map[string]any
	if json.Unmarshal(raw, &obj) != nil {
		return nil, false
	}
	msgs, ok := obj["messages"].([]any)
	if !ok || len(msgs) == 0 {
		return nil, false
	}
	roleOf := func(v any) string {
		m, _ := v.(map[string]any)
		s, _ := m["role"].(string)
		return strings.ToLower(strings.TrimSpace(s))
	}
	idx := len(msgs) - 1
	for idx >= 0 && roleOf(msgs[idx]) == "user" {
		idx--
	}
	if idx == len(msgs)-1 || idx < 0 || roleOf(msgs[idx]) != "tool" {
		return nil, false
	}
	fixedMsgs := make([]any, 0, len(msgs)+1)
	fixedMsgs = append(fixedMsgs, msgs[:idx+1]...)
	fixedMsgs = append(fixedMsgs, map[string]any{"role": "assistant", "content": ""})
	fixedMsgs = append(fixedMsgs, msgs[idx+1:]...)
	obj["messages"] = fixedMsgs
	out, err := json.Marshal(obj)
	if err != nil {
		return nil, false
	}
	return out, true
}

func isAfterToolsRefusal(out attemptResult) bool {
	if out.errCode == 11153 {
		return true
	}
	low := strings.ToLower(out.errDetail)
	return strings.Contains(low, "must end with a user message") ||
		strings.Contains(low, `"code":11153`) ||
		strings.Contains(low, `"code":"11153"`)
}

func (d *deepEngine) rememberAfterTools(uid, model string) {
	if d == nil || model == "" {
		return
	}
	key := uid + "|" + model
	d.afterToolsMu.Lock()
	if d.afterToolsModels == nil {
		d.afterToolsModels = map[string]map[string]time.Time{}
	}
	bucket := d.afterToolsModels[key]
	if bucket == nil {
		bucket = map[string]time.Time{}
		d.afterToolsModels[key] = bucket
	}
	bucket[model] = time.Now()
	if len(d.afterToolsModels) > 512 {
		cutoff := time.Now().Add(-30 * time.Minute)
		for k, v := range d.afterToolsModels {
			for mk, ts := range v {
				if ts.Before(cutoff) {
					delete(v, mk)
				}
			}
			if len(v) == 0 {
				delete(d.afterToolsModels, k)
			}
		}
	}
	d.afterToolsMu.Unlock()
}

func (d *deepEngine) hasAfterToolsMemory(uid, model string) bool {
	if d == nil || model == "" {
		return false
	}
	key := uid + "|" + model
	d.afterToolsMu.Lock()
	defer d.afterToolsMu.Unlock()
	bucket := d.afterToolsModels[key]
	if bucket == nil {
		return false
	}
	_, ok := bucket[model]
	return ok
}
