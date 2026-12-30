package main

import (
	"bufio"
	"bytes"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"math"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

type nativeResult struct {
	Usage map[string]any
	// Release only after finish has committed.
	Final             []byte
	ContentType       string
	TruncatedToolCall string
}

func translateNative(plan nativePlan, src io.Reader, emit func([]byte) error) (nativeResult, error) {
	switch plan.RouteKind {
	case "responses":
		return translateResponses(plan, src, emit)
	case "messages":
		return translateMessages(plan, src, emit)
	case "chat":
		model := plan.EchoModel
		if model == "" {
			model = plan.Model
		}
		if plan.Stream {
			include, ok := plan.Plan["include_usage"].(bool)
			return streamNativeChat(model, !ok || include, src, emit, plan.Redact)
		}
		return aggregateNativeChat(model, src, plan.Redact)
	default:
		return nativeResult{}, errors.New("unsupported native route")
	}
}

func chatNumber(v any) float64     { n, _ := v.(float64); return n }
func chatString(v any) string      { s, _ := v.(string); return s }
func chatMap(v any) map[string]any { m, _ := v.(map[string]any); return m }
func chatList(v any) []any         { a, _ := v.([]any); return a }

const maxErrorDrain = 4

func isErrorFinishReason(v any) bool {
	switch strings.ToLower(strings.TrimSpace(chatString(v))) {
	case "error", "abort", "aborted", "network_error":
		return true
	default:
		return false
	}
}

// readChatSSE retains the highest cumulative usage even on read or write
// failure. Never include the upstream payload in diagnostics.
func readChatSSE(src io.Reader, consume func(map[string]any) error) (map[string]any, error) {
	const maxEvent = 8 << 20
	scanner := bufio.NewScanner(src)
	scanner.Buffer(make([]byte, 4096), maxEvent)
	var data []byte
	var usage map[string]any
	var frameCredit float64
	var hasFrameCredit bool
	var terminalErr error
	finishUsage := func() map[string]any {
		if hasFrameCredit {
			if usage == nil {
				usage = map[string]any{}
			}
			if _, ok := usage["credit"]; !ok || chatNumber(usage["credit"]) < frameCredit {
				usage["credit"] = frameCredit
				if usage["credit_source"] == nil {
					usage["credit_source"] = "upstream_response"
				}
			}
		}
		return usage
	}
	collectCredit := func(chunk map[string]any) {
		if raw, ok := chunk["credit"]; ok && raw != nil {
			n, ok := raw.(float64)
			if !ok {
				return
			}
			if n >= 0 && !math.IsInf(n, 0) && !math.IsNaN(n) {
				if !hasFrameCredit || n > frameCredit {
					frameCredit = n
					hasFrameCredit = true
				}
			}
		}
	}
	drained := 0
	seen := false
	errorEvent := false
	for scanner.Scan() {
		line := scanner.Bytes()
		if len(line) > 0 {
			field, value, _ := bytes.Cut(line, []byte(":"))
			value = bytes.TrimPrefix(value, []byte(" "))
			switch string(field) {
			case "event":
				// Read the whole event before failing: its data can include
				// the final cumulative usage even when no output is usable.
				errorEvent = string(bytes.TrimSpace(value)) == "error"
			case "data":
				if len(data)+len(value)+1 > maxEvent {
					return finishUsage(), errors.New("upstream SSE event too large")
				}
				data = append(data, value...)
				data = append(data, '\n')
			}
			continue
		}
		payload := bytes.TrimSpace(data)
		data = data[:0]
		if terminalErr != nil {
			if len(payload) == 0 {
				continue
			}
			if bytes.Equal(payload, []byte("[DONE]")) {
				return finishUsage(), terminalErr
			}
			var chunk map[string]any
			if utf8.Valid(payload) && json.Unmarshal(payload, &chunk) == nil && chunk != nil {
				if u := chatMap(chunk["usage"]); len(u) > 0 && chatNumber(u["total_tokens"]) >= chatNumber(usage["total_tokens"]) {
					usage = u
				}
				collectCredit(chunk)
			}
			drained++
			if drained >= maxErrorDrain {
				return finishUsage(), terminalErr
			}
			continue
		}
		if errorEvent && (len(payload) == 0 || bytes.Equal(payload, []byte("[DONE]"))) {
			return finishUsage(), errors.New("upstream SSE error")
		}
		if len(payload) == 0 {
			continue
		}
		if bytes.Equal(payload, []byte("[DONE]")) {
			if !seen {
				return finishUsage(), io.ErrUnexpectedEOF
			}
			return finishUsage(), nil
		}
		var chunk map[string]any
		if !utf8.Valid(payload) || json.Unmarshal(payload, &chunk) != nil || chunk == nil {
			return finishUsage(), errors.New("invalid upstream SSE data")
		}
		if u := chatMap(chunk["usage"]); len(u) > 0 && chatNumber(u["total_tokens"]) >= chatNumber(usage["total_tokens"]) {
			usage = u
		}
		collectCredit(chunk)
		if errorEvent || chunk["error"] != nil {
			return finishUsage(), errors.New("upstream SSE error")
		}
		switch chunk["code"] {
		case "11102", "11103", "11152", float64(11102), float64(11103), float64(11152):
			return finishUsage(), errors.New("upstream request rejected")
		}
		for _, v := range chatList(chunk["choices"]) {
			choice := chatMap(v)
			if choice == nil {
				return finishUsage(), errors.New("invalid upstream choice")
			}
			if isErrorFinishReason(choice["finish_reason"]) {
				reason := strings.ToLower(strings.TrimSpace(chatString(choice["finish_reason"])))
				terminalErr = errors.New("upstream stream ended with " + reason)
				break
			}
			if len(chatMap(choice["delta"])) > 0 || chatString(choice["finish_reason"]) != "" {
				seen = true
			}
		}
		if terminalErr != nil {
			continue
		}
		if err := consume(chunk); err != nil {
			return finishUsage(), err
		}
	}
	if terminalErr != nil {
		return finishUsage(), terminalErr
	}
	if err := scanner.Err(); err != nil {
		return finishUsage(), err
	}
	return finishUsage(), io.ErrUnexpectedEOF
}

func newChatID(prefix string, size int) string {
	var b [16]byte
	rand.Read(b[:])
	return prefix + hex.EncodeToString(b[:size])
}

// Match Python _best_cached_tokens. A zero alias must not shadow a hit.
func chatCachedTokens(u map[string]any) float64 {
	prompt, input := chatMap(u["prompt_tokens_details"]), chatMap(u["input_tokens_details"])
	for _, v := range []any{prompt["cached_tokens"], u["prompt_cache_hit_tokens"], u["cache_read_input_tokens"], u["cached_tokens"], input["cached_tokens"], chatMap(u["completion_tokens_details"])["cached_tokens"]} {
		n := chatNumber(v)
		switch raw := v.(type) {
		case int:
			n = float64(raw)
		case int64:
			n = float64(raw)
		case string:
			parsed, err := strconv.ParseFloat(strings.TrimSpace(raw), 64)
			if err != nil {
				continue
			}
			n = parsed
		}
		n = math.Trunc(n)
		if !(n > 0) || math.IsInf(n, 1) {
			continue
		}
		return n
	}
	return 0
}

func normalizeChatUsage(u map[string]any) {
	if n := chatCachedTokens(u); n > 0 {
		prompt, input := chatMap(u["prompt_tokens_details"]), chatMap(u["input_tokens_details"])
		if prompt == nil {
			prompt = map[string]any{}
			u["prompt_tokens_details"] = prompt
		}
		prompt["cached_tokens"] = n
		if input != nil {
			input["cached_tokens"] = n
		}
		u["prompt_cache_hit_tokens"], u["cache_read_input_tokens"], u["cached_tokens"] = n, n, n
	}
}

// Count incrementally so a stream without usage does not require buffering text.
type chatTokenEstimate struct{ cjk, other int }

func (e *chatTokenEstimate) add(s string) {
	for _, r := range s {
		if r >= 0x4e00 && r <= 0x9fff || r >= 0x3400 && r <= 0x4dbf {
			e.cjk++
		} else {
			e.other++
		}
	}
}

func (e chatTokenEstimate) count() int {
	if e.cjk+e.other == 0 {
		return 0
	}
	return e.cjk + max(1, int(float64(e.other)/3.6))
}

func estimateChatUsage(u map[string]any, content, reasoning chatTokenEstimate) map[string]any {
	comp := content.count() + reasoning.count()
	if chatNumber(u["total_tokens"]) != 0 || comp == 0 {
		return u
	}
	prompt := max(1, comp/2)
	// Keep reported cache hits and credit when only the total is missing.
	out := map[string]any{"prompt_tokens": float64(prompt), "completion_tokens": float64(comp),
		"completion_tokens_details": map[string]any{"reasoning_tokens": float64(reasoning.count())},
		"prompt_tokens_details":     map[string]any{"cached_tokens": float64(0)}}
	for k, v := range u {
		if v != nil {
			out[k] = v
		}
	}
	out["total_tokens"] = chatNumber(out["prompt_tokens"]) + chatNumber(out["completion_tokens"])
	return out
}

func chatFrame(obj map[string]any) ([]byte, error) {
	var buf bytes.Buffer
	buf.WriteString("data: ")
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(obj); err != nil {
		return nil, err
	}
	buf.WriteByte('\n')
	return buf.Bytes(), nil
}

// Match clean_chunk without suppressing meaningful reasoning or tool fragments.
func cleanChatDelta(delta map[string]any) {
	if fc := chatMap(delta["function_call"]); chatString(fc["name"]) == "" && chatString(fc["arguments"]) == "" {
		delete(delta, "function_call")
	}
	if calls := chatList(delta["tool_calls"]); len(calls) == 0 {
		delete(delta, "tool_calls")
	} else {
		for _, item := range calls {
			if tc := chatMap(item); tc != nil {
				if fn := chatMap(tc["function"]); fn != nil {
					if name, ok := fn["name"].(string); ok && name == "" {
						delete(fn, "name")
					}
				}
			}
		}
	}
	for _, key := range []string{"extra_fields", "refusal", "reasoning_content"} {
		switch val := delta[key].(type) {
		case map[string]any:
			if len(val) == 0 {
				delete(delta, key)
			}
		case []any:
			if len(val) == 0 {
				delete(delta, key)
			}
		default:
			if val == nil || val == "" || val == false || val == float64(0) {
				delete(delta, key)
			}
		}
	}
}

// Some upstream models print a DSML block instead of emitting tool_calls.
// Require a complete wrapper and complete invocations. Plain prose, malformed
// markup and unfinished arguments must never become executable calls.
const (
	dsmlPrefix     = `[|｜]+\s*DSML\s*[|｜]+\s*`
	maxPrintedCall = 262144
)

var (
	dsmlBlock         = regexp.MustCompile(`(?s)^<` + dsmlPrefix + `(?:tool_)?calls>(.*?)</` + dsmlPrefix + `(?:tool_)?calls>`)
	dsmlInvoke        = regexp.MustCompile(`(?s)<` + dsmlPrefix + `invoke\s+name=["']([^"']+)["']\s*>(.*?)</` + dsmlPrefix + `invoke>`)
	printedParam      = regexp.MustCompile(`(?s)<(?:` + dsmlPrefix + `)?parameter\s+([^>]*)>(.*?)</(?:` + dsmlPrefix + `)?parameter>`)
	printedNameAttr   = regexp.MustCompile(`name=["']([^"']+)["']`)
	printedStringAttr = regexp.MustCompile(`string=["']?(true|false)["']?`)
	// Hybrid output uses XML opening tags and may append DSML closing tags.
	hybridTail  = regexp.MustCompile(`^\s*</(?:` + dsmlPrefix + `)?(?:parameter|invoke|calls)>`)
	hybridBlock = regexp.MustCompile(`(?s)^<(run_code|run_shell)>(.*?)</(run_code|run_shell)>(?:\s*</(?:` + dsmlPrefix + `)?(?:parameter|invoke|calls)>)*`)
)

func printedParamValue(attrs, raw string) any {
	val := strings.TrimSpace(raw)
	if m := printedStringAttr.FindStringSubmatch(attrs); len(m) == 2 && strings.EqualFold(m[1], "false") {
		var parsed any
		if json.Unmarshal([]byte(val), &parsed) == nil {
			return parsed
		}
	}
	return val
}

func printedCall(name, body string) map[string]any {
	args := map[string]any{}
	end := 0
	for _, m := range printedParam.FindAllStringSubmatchIndex(body, -1) {
		if strings.TrimSpace(body[end:m[0]]) != "" {
			return nil
		}
		attrs := body[m[2]:m[3]]
		nm := printedNameAttr.FindStringSubmatch(attrs)
		if len(nm) != 2 {
			return nil
		}
		args[nm[1]] = printedParamValue(attrs, body[m[4]:m[5]])
		end = m[1]
	}
	if strings.TrimSpace(body[end:]) != "" {
		return nil
	}
	raw, _ := json.Marshal(args)
	return map[string]any{"id": newChatID("call_", 16), "type": "function", "function": map[string]any{"name": name, "arguments": string(raw)}}
}

func parsePrintedCalls(piece string, hybrid bool) (int, []map[string]any) {
	if hybrid {
		if m := hybridBlock.FindStringSubmatch(piece); m != nil {
			if call := printedCall(m[1], m[2]); m[1] == m[3] && call != nil && strings.TrimSpace(m[2]) != "" {
				return len(m[0]), []map[string]any{call}
			}
			return len(m[0]), nil
		}
	}
	match := dsmlBlock.FindStringSubmatch(piece)
	if match == nil {
		return 0, nil
	}
	var calls []map[string]any
	block, end := match[1], 0
	for _, m := range dsmlInvoke.FindAllStringSubmatchIndex(block, -1) {
		call := printedCall(block[m[2]:m[3]], block[m[4]:m[5]])
		if call == nil || strings.TrimSpace(block[end:m[0]]) != "" {
			return len(match[0]), nil
		}
		calls = append(calls, call)
		end = m[1]
	}
	if strings.TrimSpace(block[end:]) != "" {
		return len(match[0]), nil
	}
	return len(match[0]), calls
}

// Hold only a possible tag suffix. Ordinary text passes through immediately.
type printedCallFilter struct {
	pending     strings.Builder
	hybrid      bool
	afterHybrid bool
}

func (f *printedCallFilter) candidate(s string) int {
	for i, c := range s {
		if c != '<' {
			continue
		}
		tail := s[i:]
		if tail == "<" || strings.HasPrefix(tail, "<|") || strings.HasPrefix(tail, "<｜") {
			return i
		}
		if f.hybrid {
			for _, tag := range []string{"<run_code>", "<run_shell>"} {
				if strings.HasPrefix(tail, tag) || strings.HasPrefix(tag, tail) {
					return i
				}
			}
		}
	}
	return -1
}

func (f *printedCallFilter) feed(piece string, text func(string) error, tool func(map[string]any) error) error {
	if f.pending.Len() > 0 {
		old := f.pending.Len()
		f.pending.WriteString(piece)
		piece = f.pending.String()
		// Avoid repeatedly parsing a large argument on each token.
		if len(piece) <= maxPrintedCall && old >= 12 && !strings.Contains(piece[old:], ">") {
			return nil
		}
		f.pending.Reset()
	}
	for len(piece) > 0 {
		// An XML call can be followed by extra DSML closing tags in
		// separate chunks. Drop those tags without eating subsequent prose.
		if f.afterHybrid {
			if tail := hybridTail.FindString(piece); tail != "" {
				piece = piece[len(tail):]
				continue
			}
			rest := strings.TrimLeft(piece, " \n\r\t")
			if len(piece) < 128 && (rest == "" || rest == "<" || (strings.HasPrefix(rest, "</") && !strings.Contains(rest, ">"))) {
				f.pending.WriteString(piece)
				return nil
			}
			f.afterHybrid = false
		}
		start := f.candidate(piece)
		if start < 0 {
			return text(piece)
		}
		if start > 0 {
			if err := text(piece[:start]); err != nil {
				return err
			}
			piece = piece[start:]
		}
		end, calls := parsePrintedCalls(piece, f.hybrid)
		if end == 0 {
			if len(piece) > maxPrintedCall {
				return text(piece)
			}
			if head, _, ok := strings.Cut(piece, ">"); ok && !strings.Contains(head, "DSML") && head != "<run_code" && head != "<run_shell" {
				if err := text(piece[:len(head)+1]); err != nil {
					return err
				}
				piece = piece[len(head)+1:]
				continue
			}
			f.pending.WriteString(piece)
			return nil
		}
		if len(calls) == 0 {
			if err := text(piece[:end]); err != nil {
				return err
			}
		}
		for _, call := range calls {
			if err := tool(call); err != nil {
				return err
			}
		}
		f.afterHybrid = len(calls) > 0 && strings.HasPrefix(piece, "<run_")
		piece = piece[end:]
	}
	return nil
}

func (f *printedCallFilter) flush(text func(string) error) error {
	if f.pending.Len() == 0 {
		return nil
	}
	tail := f.pending.String()
	f.pending.Reset()
	return text(tail)
}

// Nonstream Python aggregates Chat first for all three public protocols.
// Native structured calls always take precedence over printed calls.
func recoverPrintedCalls(content string, tools chatTools) string {
	if len(tools) != 0 || !strings.Contains(content, "<") {
		return content
	}
	var clean strings.Builder
	filter := printedCallFilter{hybrid: true}
	write := func(s string) error { clean.WriteString(s); return nil }
	filter.feed(content, write, func(call map[string]any) error {
		tools.merge(len(tools), call, chatMap(call["function"]), false)
		return nil
	})
	filter.flush(write)
	if len(tools) == 0 {
		return content
	}
	return strings.TrimSpace(clean.String())
}

func streamNativeChat(model string, include bool, src io.Reader, emit func([]byte) error, redact ...*redactSession) (nativeResult, error) {
	var rs *redactSession
	if len(redact) > 0 {
		rs = redact[0]
	}
	id := newChatID("chatcmpl-wb-", 8)
	makeChunk := func(delta map[string]any, finish any) map[string]any {
		return map[string]any{"id": id, "object": "chat.completion.chunk", "created": time.Now().Unix(), "model": model,
			"choices": []any{map[string]any{"index": 0, "delta": delta, "finish_reason": finish}}}
	}
	send := func(obj map[string]any) error {
		frame, err := chatFrame(obj)
		if err != nil {
			return err
		}
		return emit(frame)
	}
	filter := printedCallFilter{hybrid: true}
	printed := 0
	sendText := func(text string) error { return send(makeChunk(map[string]any{"content": text}, nil)) }
	sendTool := func(call map[string]any) error {
		call["index"] = printed
		printed++
		return send(makeChunk(map[string]any{"tool_calls": []any{call}}, nil))
	}
	var estimate chatTokenEstimate
	var finish string
	var tcTracker streamToolCallTracker
	usage, err := readChatSSERedacted(src, rs, func(chunk map[string]any) error {
		tcTracker.observe(chunk)
		delete(chunk, "usage")
		chunk["id"], chunk["model"] = id, model
		choices := chatList(chunk["choices"])
		keep := choices[:0]
		for _, v := range choices {
			choice := chatMap(v)
			delta := chatMap(choice["delta"])
			estimate.add(chatString(delta["reasoning_content"]))
			// Python releases text before the remaining role/reasoning delta.
			if text := chatString(delta["content"]); text != "" {
				estimate.add(text)
				delete(delta, "content")
				if err := filter.feed(text, sendText, sendTool); err != nil {
					return err
				}
			}
			if reason := chatString(choice["finish_reason"]); reason != "" {
				finish = reason
			}
			if _, ok := choice["finish_reason"]; ok {
				choice["finish_reason"] = nil
			}
			cleanChatDelta(delta)
			if len(delta) > 0 {
				keep = append(keep, choice)
			}
		}
		if len(keep) == 0 {
			return nil
		}
		chunk["choices"] = keep
		return send(chunk)
	})
	result := nativeResult{Usage: usage, ContentType: "text/event-stream; charset=utf-8"}
	if err != nil {
		return result, err
	}
	if bad, name := tcTracker.truncated(); bad {
		result.TruncatedToolCall = name
	}
	if err := filter.flush(sendText); err != nil {
		return result, err
	}
	if printed > 0 {
		finish = "tool_calls"
	}
	normalizeChatUsage(usage)
	// As in Python, missing stream usage is estimated for settlement only.
	result.Usage = estimateChatUsage(usage, estimate, chatTokenEstimate{})
	var final []byte
	if finish != "" {
		final, err = chatFrame(makeChunk(map[string]any{}, finish))
		if err != nil {
			return result, err
		}
	}
	if include && usage != nil {
		chunk := makeChunk(map[string]any{}, nil)
		chunk["usage"] = usage
		frame, err := chatFrame(chunk)
		if err != nil {
			return result, err
		}
		final = append(final, frame...)
	}
	result.Final = append(final, "data: [DONE]\n\n"...)
	return result, nil
}

type chatTool struct {
	id, kind   string
	name, args strings.Builder
}
type chatTools map[int]*chatTool

const maxTrackedToolArgsBytes = 512 * 1024

type trackedStreamTool struct {
	name     strings.Builder
	args     strings.Builder
	overflow bool
}

type anonToolKey int

// streamToolCallTracker accumulates streamed tool_calls[].function.arguments
// by index/id and verifies JSON validity at stream end without mutating bytes.
type streamToolCallTracker struct {
	calls   map[any]*trackedStreamTool
	order   []any
	idToKey map[string]any
	lastKey any
	anonSeq int
}

func (tr *streamToolCallTracker) observe(chunk map[string]any) {
	for _, v := range chatList(chunk["choices"]) {
		choice := chatMap(v)
		delta := chatMap(choice["delta"])
		for _, raw := range chatList(delta["tool_calls"]) {
			tc := chatMap(raw)
			if tc == nil {
				continue
			}
			id := chatString(tc["id"])
			var key any
			if n, ok := tc["index"].(float64); ok {
				key = int(n)
				if id != "" {
					if tr.idToKey == nil {
						tr.idToKey = map[string]any{}
					}
					tr.idToKey[id] = key
				}
			} else if id != "" {
				if prev, exists := tr.idToKey[id]; exists {
					key = prev
				} else {
					key = id
					if tr.idToKey == nil {
						tr.idToKey = map[string]any{}
					}
					tr.idToKey[id] = id
				}
			} else if tr.lastKey != nil {
				key = tr.lastKey
			} else {
				tr.anonSeq++
				key = anonToolKey(tr.anonSeq)
			}
			tr.lastKey = key
			tr.append(key, chatMap(tc["function"]), false)
		}
		if fc := chatMap(delta["function_call"]); chatString(fc["name"]) != "" || chatString(fc["arguments"]) != "" {
			tr.append("__fc__", fc, true)
		}
	}
}

func (tr *streamToolCallTracker) append(key any, fn map[string]any, legacy bool) {
	if fn == nil {
		return
	}
	if tr.calls == nil {
		tr.calls = map[any]*trackedStreamTool{}
	}
	entry := tr.calls[key]
	if entry == nil {
		entry = &trackedStreamTool{}
		tr.calls[key] = entry
		tr.order = append(tr.order, key)
	}
	if !legacy || entry.name.Len() == 0 {
		entry.name.WriteString(chatString(fn["name"]))
	}
	if args := chatString(fn["arguments"]); args != "" && !entry.overflow {
		if entry.args.Len()+len(args) > maxTrackedToolArgsBytes {
			entry.overflow = true
		} else {
			entry.args.WriteString(args)
		}
	}
}

func (tr *streamToolCallTracker) truncated() (bool, string) {
	for _, key := range tr.order {
		entry := tr.calls[key]
		if entry == nil || entry.overflow {
			continue
		}
		raw := strings.TrimSpace(entry.args.String())
		if raw == "" {
			continue
		}
		if !json.Valid([]byte(raw)) {
			name := strings.TrimSpace(entry.name.String())
			if name == "" {
				name = "unknown"
			}
			return true, name
		}
	}
	return false, ""
}

func (tools chatTools) merge(index int, tc, fn map[string]any, legacy bool) {
	tool := tools[index]
	if tool == nil {
		tool = &chatTool{kind: chatString(tc["type"])}
		if tool.kind == "" {
			tool.kind = "function"
		}
		tools[index] = tool
	}
	if id := chatString(tc["id"]); id != "" {
		tool.id = id
	}
	if !legacy || tool.name.Len() == 0 {
		tool.name.WriteString(chatString(fn["name"]))
	}
	tool.args.WriteString(chatString(fn["arguments"]))
}

func (tools chatTools) ordered(finish string) []any {
	indices := make([]int, 0, len(tools))
	for i := range tools {
		indices = append(indices, i)
	}
	sort.Ints(indices)
	var calls []any
	for _, i := range indices {
		tool := tools[i]
		args := tool.args.String()
		if tool.name.Len() == 0 || (finish == "length" && strings.TrimSpace(args) != "" && !json.Valid([]byte(args))) {
			continue
		}
		if tool.id == "" {
			tool.id = newChatID("call_", 16)
		}
		calls = append(calls, map[string]any{"id": tool.id, "type": tool.kind, "function": map[string]any{"name": tool.name.String(), "arguments": args}})
	}
	return calls
}

func aggregateNativeChat(model string, src io.Reader, redact ...*redactSession) (nativeResult, error) {
	var rs *redactSession
	if len(redact) > 0 {
		rs = redact[0]
	}
	start := time.Now()
	var first float64
	var content, reasoning strings.Builder
	id, finish := "", "stop"
	tools := chatTools{}
	usage, err := readChatSSERedacted(src, rs, func(chunk map[string]any) error {
		if first == 0 {
			first = float64(time.Now().UnixNano()) / 1e9
		}
		if s := chatString(chunk["id"]); s != "" {
			id = s
		}
		for _, v := range chatList(chunk["choices"]) {
			choice := chatMap(v)
			delta := chatMap(choice["delta"])
			content.WriteString(chatString(delta["content"]))
			reasoning.WriteString(chatString(delta["reasoning_content"]))
			for _, raw := range chatList(delta["tool_calls"]) {
				tc := chatMap(raw)
				index := len(tools)
				if n, ok := tc["index"].(float64); ok {
					index = int(n)
				}
				tools.merge(index, tc, chatMap(tc["function"]), false)
			}
			if fc := chatMap(delta["function_call"]); chatString(fc["name"]) != "" || chatString(fc["arguments"]) != "" {
				tools.merge(0, nil, fc, true)
			}
			if reason := chatString(choice["finish_reason"]); reason != "" {
				finish = reason
			}
		}
		return nil
	})
	result := nativeResult{Usage: usage, ContentType: "application/json; charset=utf-8"}
	if err != nil {
		return result, err
	}
	if id == "" {
		id = newChatID("chatcmpl-wb-", 8)
	}
	text := recoverPrintedCalls(content.String(), tools)
	if text != content.String() {
		finish = "tool_calls"
	}
	message := map[string]any{"role": "assistant", "content": text}
	if reasoning.Len() > 0 {
		message["reasoning_content"] = reasoning.String()
	}
	if calls := tools.ordered(finish); len(calls) > 0 {
		message["tool_calls"] = calls
		if finish == "stop" {
			finish = "tool_calls"
		}
	} else if finish == "tool_calls" {
		finish = "stop"
	}
	if chatNumber(usage["total_tokens"]) == 0 {
		var c, r chatTokenEstimate
		c.add(content.String())
		r.add(reasoning.String())
		usage = estimateChatUsage(usage, c, r)
	}
	normalizeChatUsage(usage)
	result.Usage = usage
	body := map[string]any{"id": id, "model": model, "object": "chat.completion", "created": time.Now().Unix(),
		"choices":    []any{map[string]any{"index": 0, "message": message, "finish_reason": finish}},
		"elapsed_ms": time.Since(start).Milliseconds(), "first_chunk_at": first}
	if rs.hasEntries() {
		rs.restoreChatMessage(message)
	}
	if usage != nil {
		body["usage"] = usage
	}
	result.Final, err = json.Marshal(body)
	return result, err
}
