package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"io"
	"maps"
	"regexp"
	"sort"
	"strconv"
	"strings"
)

const (
	redactMaxEntries        = 8192
	redactMaxItems          = 200
	redactMaxWordLen        = 256
	redactMaxPlaceholderLen = 32
)

type promptRedactConfig struct {
	Enabled bool     `json:"enabled"`
	Words   []string `json:"words"`
	Allow   []string `json:"allow"`
}

func diskPromptRedact(m diskFields) (promptRedactConfig, bool) {
	raw, exists := m["prompt_redact"]
	if !exists || len(raw) == 0 || string(raw) == "null" {
		return promptRedactConfig{}, true
	}
	var obj diskFields
	if json.Unmarshal(raw, &obj) != nil || obj == nil {
		return promptRedactConfig{}, false
	}
	var cfg promptRedactConfig
	if !obj.read("enabled", &cfg.Enabled) {
		return promptRedactConfig{}, false
	}
	if _, has := obj["words"]; has {
		if !obj.read("words", &cfg.Words) || len(cfg.Words) > redactMaxItems {
			return promptRedactConfig{}, false
		}
		clean := make([]string, 0, len(cfg.Words))
		seen := map[string]bool{}
		for _, w := range cfg.Words {
			w = strings.TrimSpace(w)
			if len(w) < 2 || len(w) > redactMaxWordLen || seen[w] {
				continue
			}
			seen[w] = true
			clean = append(clean, w)
		}
		cfg.Words = clean
	}
	if _, has := obj["allow"]; has {
		if !obj.read("allow", &cfg.Allow) || len(cfg.Allow) > redactMaxItems {
			return promptRedactConfig{}, false
		}
		clean := make([]string, 0, len(cfg.Allow))
		seen := map[string]bool{}
		for _, a := range cfg.Allow {
			a = strings.TrimSpace(a)
			if len(a) < 1 || len(a) > redactMaxWordLen || seen[a] {
				continue
			}
			seen[a] = true
			clean = append(clean, a)
		}
		cfg.Allow = clean
	}
	return cfg, true
}

var (
	redactPlaceholderRe     = regexp.MustCompile(`\{\{[A-Z]{2,8}_[0-9a-f]{8}\}\}`)
	redactPlaceholderFullRe = regexp.MustCompile(`^\{\{[A-Z]{2,8}_[0-9a-f]{8}\}\}$`)
	redactPartialTailRe     = regexp.MustCompile(`\{\{[A-Z]{0,8}(?:_[0-9a-f]{0,8})?\}?$`)

	redactPEMRe  = regexp.MustCompile(`-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----`)
	redactJWTRe  = regexp.MustCompile(`\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b`)
	redactKeyRe  = regexp.MustCompile(`(?:^|[^A-Za-z0-9_-])(sk-proj-[A-Za-z0-9_-]{20,}|sk-ant-[A-Za-z0-9_-]{20,}|sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AIza[0-9A-Za-z_-]{35}|AKIA[0-9A-Z]{16}|xox[baprs]-[0-9A-Za-z-]{10,}|hf_[A-Za-z0-9]{20,})`)
	redactAuthRe = regexp.MustCompile(`(?i)\b(Bearer\s+)([A-Za-z0-9._~+/=-]{20,})`)
	redactCredRe = regexp.MustCompile(`([a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+:)([^/\s@]{4,})(@)`)
	redactSecRe  = regexp.MustCompile(`(?i)\b((?:api[_-]?key|access[_-]?token|secret[_-]?key|client[_-]?secret|password|passwd|private[_-]?key)\s*[:=]\s*["']?)([^\s"',;}{]{8,})(["']?)`)
)

func redactPlaceholder(kind, val string) string {
	sum := sha256.Sum256([]byte(val))
	return "{{" + kind + "_" + hex.EncodeToString(sum[:4]) + "}}"
}

func jsonEscapeInner(val string) string {
	raw, err := json.Marshal(val)
	if err != nil || len(raw) < 2 {
		return val
	}
	return string(raw[1 : len(raw)-1])
}

type redactSession struct {
	enabled bool
	wordRe  *regexp.Regexp
	allow   map[string]bool
	entries map[string]string
	order   []string
}

func newRedactSession(cfg promptRedactConfig) *redactSession {
	if !cfg.Enabled {
		return nil
	}
	s := &redactSession{
		enabled: true,
		allow:   make(map[string]bool, len(cfg.Allow)),
		entries: make(map[string]string),
	}
	for _, a := range cfg.Allow {
		if a = strings.TrimSpace(a); a != "" {
			s.allow[a] = true
		}
	}
	if len(cfg.Words) > 0 {
		words := make([]string, 0, len(cfg.Words))
		seen := map[string]bool{}
		for _, w := range cfg.Words {
			w = strings.TrimSpace(w)
			if len(w) >= 2 && !seen[w] {
				seen[w] = true
				words = append(words, w)
			}
		}
		sort.Slice(words, func(i, j int) bool { return len(words[i]) > len(words[j]) })
		if len(words) > 0 {
			escaped := make([]string, len(words))
			for i, w := range words {
				escaped[i] = regexp.QuoteMeta(w)
			}
			s.wordRe = regexp.MustCompile(strings.Join(escaped, "|"))
		}
	}
	return s
}

func (s *redactSession) hasEntries() bool {
	return s != nil && len(s.entries) > 0
}

func (s *redactSession) register(kind, value string) string {
	if value == "" || s.allow[value] || redactPlaceholderFullRe.MatchString(value) {
		return value
	}
	token := redactPlaceholder(kind, value)
	if _, exists := s.entries[token]; !exists {
		if len(s.order) >= redactMaxEntries {
			evict := s.order[0]
			s.order = s.order[1:]
			delete(s.entries, evict)
		}
		s.entries[token] = value
		s.order = append(s.order, token)
	}
	return token
}

func isWordIdentByte(b byte) bool {
	return (b >= 'a' && b <= 'z') || (b >= 'A' && b <= 'Z') || (b >= '0' && b <= '9') || b == '_' || b == '-'
}

func (s *redactSession) replaceKeys(text string) string {
	idxs := redactKeyRe.FindAllStringSubmatchIndex(text, -1)
	if len(idxs) == 0 {
		return text
	}
	var out strings.Builder
	last := 0
	for _, m := range idxs {
		ks, ke := m[2], m[3]
		if ke < len(text) && isWordIdentByte(text[ke]) {
			continue
		}
		out.WriteString(text[last:ks])
		out.WriteString(s.register("KEY", text[ks:ke]))
		last = ke
	}
	if last == 0 {
		return text
	}
	out.WriteString(text[last:])
	return out.String()
}

func (s *redactSession) redactText(text string) string {
	if s == nil || !s.enabled || text == "" {
		return text
	}
	out := redactPEMRe.ReplaceAllStringFunc(text, func(m string) string {
		return s.register("PEM", m)
	})
	out = redactJWTRe.ReplaceAllStringFunc(out, func(m string) string {
		return s.register("JWT", m)
	})
	out = s.replaceKeys(out)
	out = replaceSubmatches(redactAuthRe, out, func(sub []string) string {
		return sub[1] + s.register("AUTH", sub[2])
	})
	out = replaceSubmatches(redactCredRe, out, func(sub []string) string {
		return sub[1] + s.register("CRED", sub[2]) + sub[3]
	})
	out = replaceSubmatches(redactSecRe, out, func(sub []string) string {
		return sub[1] + s.register("SEC", sub[2]) + sub[3]
	})
	if s.wordRe != nil {
		out = s.wordRe.ReplaceAllStringFunc(out, func(m string) string {
			return s.register("WORD", m)
		})
	}
	return out
}

func replaceSubmatches(re *regexp.Regexp, src string, fn func([]string) string) string {
	matches := re.FindAllStringSubmatchIndex(src, -1)
	if len(matches) == 0 {
		return src
	}
	var out strings.Builder
	last := 0
	for _, m := range matches {
		out.WriteString(src[last:m[0]])
		groups := make([]string, len(m)/2)
		for i := range groups {
			if m[2*i] >= 0 {
				groups[i] = src[m[2*i]:m[2*i+1]]
			}
		}
		out.WriteString(fn(groups))
		last = m[1]
	}
	out.WriteString(src[last:])
	return out.String()
}

func (s *redactSession) redactJSONValue(v any) any {
	switch x := v.(type) {
	case string:
		return s.redactText(x)
	case []any:
		out := make([]any, len(x))
		for i, item := range x {
			out[i] = s.redactJSONValue(item)
		}
		return out
	case map[string]any:
		out := make(map[string]any, len(x))
		for k, val := range x {
			out[k] = s.redactJSONValue(val)
		}
		return out
	default:
		return v
	}
}

func (s *redactSession) redactJSONString(raw string) string {
	if s == nil || !s.enabled || raw == "" {
		return raw
	}
	var parsed any
	if json.Unmarshal([]byte(raw), &parsed) != nil {
		return s.redactText(raw)
	}
	b, err := json.Marshal(s.redactJSONValue(parsed))
	if err != nil {
		return s.redactText(raw)
	}
	return string(b)
}

func (s *redactSession) redactContent(content any) any {
	switch c := content.(type) {
	case string:
		return s.redactText(c)
	case []any:
		out := make([]any, len(c))
		for i, item := range c {
			m := chatMap(item)
			if m == nil {
				out[i] = item
				continue
			}
			cp := maps.Clone(m)
			ptype := strings.ToLower(chatString(cp["type"]))
			switch ptype {
			case "text", "input_text", "output_text":
				if txt, ok := cp["text"].(string); ok {
					cp["text"] = s.redactText(txt)
				}
			case "tool_use":
				if inp, has := cp["input"]; has {
					cp["input"] = s.redactAny(inp)
				}
			case "tool_result":
				if sub, has := cp["content"]; has {
					cp["content"] = s.redactContent(sub)
				}
			case "function_call", "custom_tool_call":
				if args, ok := cp["arguments"].(string); ok {
					cp["arguments"] = s.redactJSONString(args)
				}
				if inp, has := cp["input"]; has {
					cp["input"] = s.redactAny(inp)
				}
			case "function_call_output":
				if o, ok := cp["output"].(string); ok {
					cp["output"] = s.redactText(o)
				}
			}
			out[i] = cp
		}
		return out
	default:
		return content
	}
}

func (s *redactSession) redactAny(v any) any {
	switch x := v.(type) {
	case string:
		return s.redactText(x)
	case []any:
		out := make([]any, len(x))
		for i, item := range x {
			out[i] = s.redactAny(item)
		}
		return out
	case map[string]any:
		out := make(map[string]any, len(x))
		for k, val := range x {
			out[k] = s.redactAny(val)
		}
		return out
	default:
		return v
	}
}

func (s *redactSession) redactMessages(raw any) any {
	items, ok := raw.([]any)
	if !ok {
		return raw
	}
	out := make([]any, len(items))
	for i, item := range items {
		m := chatMap(item)
		if m == nil {
			out[i] = item
			continue
		}
		cp := maps.Clone(m)
		if c, has := cp["content"]; has {
			cp["content"] = s.redactContent(c)
		}
		if tcs, ok := cp["tool_calls"].([]any); ok {
			tcOut := make([]any, len(tcs))
			for j, tcRaw := range tcs {
				tc := chatMap(tcRaw)
				if tc == nil {
					tcOut[j] = tcRaw
					continue
				}
				tcCp := maps.Clone(tc)
				if fn := chatMap(tcCp["function"]); fn != nil {
					fnCp := maps.Clone(fn)
					if args, ok := fnCp["arguments"].(string); ok {
						fnCp["arguments"] = s.redactJSONString(args)
					}
					tcCp["function"] = fnCp
				}
				tcOut[j] = tcCp
			}
			cp["tool_calls"] = tcOut
		}
		out[i] = cp
	}
	return out
}

func (s *redactSession) redactBody(route string, body map[string]any) map[string]any {
	if s == nil || !s.enabled || body == nil {
		return body
	}
	out := maps.Clone(body)
	switch route {
	case "responses":
		if inst, ok := out["instructions"].(string); ok {
			out["instructions"] = s.redactText(inst)
		}
		switch inp := out["input"].(type) {
		case string:
			out["input"] = s.redactText(inp)
		case []any:
			items := make([]any, len(inp))
			for i, item := range inp {
				m := chatMap(item)
				if m == nil {
					items[i] = item
					continue
				}
				cp := maps.Clone(m)
				if c, has := cp["content"]; has {
					cp["content"] = s.redactContent(c)
				}
				if args, ok := cp["arguments"].(string); ok {
					cp["arguments"] = s.redactJSONString(args)
				}
				if inp, has := cp["input"]; has {
					cp["input"] = s.redactAny(inp)
				}
				if o, ok := cp["output"].(string); ok {
					cp["output"] = s.redactText(o)
				}
				items[i] = cp
			}
			out["input"] = items
		}
	case "messages":
		if sys, has := out["system"]; has {
			out["system"] = s.redactContent(sys)
		}
		if msgs, has := out["messages"]; has {
			out["messages"] = s.redactMessages(msgs)
		}
	default:
		if msgs, has := out["messages"]; has {
			out["messages"] = s.redactMessages(msgs)
		}
	}
	return out
}

func (s *redactSession) restoreText(text string, jsonEscape bool) string {
	if !s.hasEntries() || !strings.Contains(text, "{{") {
		return text
	}
	return redactPlaceholderRe.ReplaceAllStringFunc(text, func(token string) string {
		orig, ok := s.entries[token]
		if !ok {
			return token
		}
		if jsonEscape {
			return jsonEscapeInner(orig)
		}
		return orig
	})
}

func (s *redactSession) restoreJSONValue(v any) any {
	switch x := v.(type) {
	case string:
		return s.restoreText(x, false)
	case []any:
		out := make([]any, len(x))
		for i, item := range x {
			out[i] = s.restoreJSONValue(item)
		}
		return out
	case map[string]any:
		out := make(map[string]any, len(x))
		for k, val := range x {
			out[k] = s.restoreJSONValue(val)
		}
		return out
	default:
		return v
	}
}

func (s *redactSession) restoreJSONString(raw string) string {
	if !s.hasEntries() || !strings.Contains(raw, "{{") {
		return raw
	}
	var parsed any
	if json.Unmarshal([]byte(raw), &parsed) != nil {
		return s.restoreText(raw, false)
	}
	b, err := json.Marshal(s.restoreJSONValue(parsed))
	if err != nil {
		return s.restoreText(raw, false)
	}
	return string(b)
}

func (s *redactSession) restoreChatMessage(msg map[string]any) {
	if !s.hasEntries() || msg == nil {
		return
	}
	if txt, ok := msg["content"].(string); ok {
		msg["content"] = s.restoreText(txt, false)
	}
	if rsn, ok := msg["reasoning_content"].(string); ok {
		msg["reasoning_content"] = s.restoreText(rsn, false)
	}
	for _, raw := range chatList(msg["tool_calls"]) {
		tc := chatMap(raw)
		if fn := chatMap(tc["function"]); fn != nil {
			if args, ok := fn["arguments"].(string); ok {
				fn["arguments"] = s.restoreJSONString(args)
			}
		}
	}
}

type streamRestorer struct {
	session    *redactSession
	jsonEscape bool
	buf        string
}

func newStreamRestorer(s *redactSession, jsonEscape bool) *streamRestorer {
	return &streamRestorer{session: s, jsonEscape: jsonEscape}
}

func (r *streamRestorer) feed(piece string) string {
	if piece == "" || r == nil || !r.session.hasEntries() {
		return piece
	}
	data := r.buf + piece
	r.buf = ""
	restored := r.session.restoreText(data, r.jsonEscape)
	if restored == "" {
		return ""
	}
	if strings.HasSuffix(restored, "{") && !strings.HasSuffix(restored, "{{") {
		r.buf = "{"
		return restored[:len(restored)-1]
	}
	if loc := redactPartialTailRe.FindStringIndex(restored); loc != nil && len(restored)-loc[0] <= redactMaxPlaceholderLen {
		r.buf = restored[loc[0]:]
		return restored[:loc[0]]
	}
	return restored
}

func (r *streamRestorer) flush() string {
	if r == nil || r.buf == "" {
		return ""
	}
	tail := r.buf
	r.buf = ""
	return r.session.restoreText(tail, r.jsonEscape)
}

func (s *redactSession) restoreAnyChunk(chunk map[string]any, restorers map[string]*streamRestorer) {
	if !s.hasEntries() || chunk == nil {
		return
	}
	get := func(key string, jsonEsc bool) *streamRestorer {
		r := restorers[key]
		if r == nil {
			r = newStreamRestorer(s, jsonEsc)
			restorers[key] = r
		}
		return r
	}
	for _, rawChoice := range chatList(chunk["choices"]) {
		choice := chatMap(rawChoice)
		delta := chatMap(choice["delta"])
		if delta == nil {
			continue
		}
		if c, ok := delta["content"].(string); ok && c != "" {
			delta["content"] = get("c", false).feed(c)
		}
		if rsn, ok := delta["reasoning_content"].(string); ok && rsn != "" {
			delta["reasoning_content"] = get("r", false).feed(rsn)
		}
		for _, rawTC := range chatList(delta["tool_calls"]) {
			tc := chatMap(rawTC)
			fn := chatMap(tc["function"])
			if fn == nil {
				continue
			}
			if args, ok := fn["arguments"].(string); ok && args != "" {
				idx := int(chatNumber(tc["index"]))
				key := "t:" + strconv.Itoa(idx)
				fn["arguments"] = get(key, true).feed(args)
			}
		}
	}
}

type redactCtxKey struct{}

func readChatSSERedacted(src io.Reader, redact *redactSession, consume func(map[string]any) error) (map[string]any, error) {
	if !redact.hasEntries() {
		return readChatSSE(src, consume)
	}
	restorers := map[string]*streamRestorer{}
	usage, err := readChatSSE(src, func(chunk map[string]any) error {
		redact.restoreAnyChunk(chunk, restorers)
		return consume(chunk)
	})
	if err != nil {
		return usage, err
	}
	delta := map[string]any{}
	if r := restorers["c"]; r != nil {
		if tail := r.flush(); tail != "" {
			delta["content"] = tail
		}
	}
	if r := restorers["r"]; r != nil {
		if tail := r.flush(); tail != "" {
			delta["reasoning_content"] = tail
		}
	}
	var toolFlushes []any
	indices := make([]int, 0)
	for k := range restorers {
		if strings.HasPrefix(k, "t:") {
			if idx, convErr := strconv.Atoi(strings.TrimPrefix(k, "t:")); convErr == nil {
				indices = append(indices, idx)
			}
		}
	}
	sort.Ints(indices)
	for _, idx := range indices {
		if r := restorers["t:"+strconv.Itoa(idx)]; r != nil {
			if tail := r.flush(); tail != "" {
				toolFlushes = append(toolFlushes, map[string]any{
					"index":    float64(idx),
					"function": map[string]any{"arguments": tail},
				})
			}
		}
	}
	if len(toolFlushes) > 0 {
		delta["tool_calls"] = toolFlushes
	}
	if len(delta) > 0 {
		if ferr := consume(map[string]any{
			"choices": []any{map[string]any{"index": float64(0), "delta": delta}},
		}); ferr != nil {
			return usage, ferr
		}
	}
	return usage, nil
}
