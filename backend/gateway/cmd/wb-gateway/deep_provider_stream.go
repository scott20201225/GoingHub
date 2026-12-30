package main

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"regexp"
	"strings"
	"unicode/utf8"
)

var (
	providerThinkTags = regexp.MustCompile("(?i)</?(thinking|reason|thought)>")
	errProviderFinish = errors.New("upstream provider error finish")
)

func providerFailure(obj providerObject) int {
	for _, fields := range []providerObject{chatMap(obj["error"]), obj} {
		if fields == nil {
			continue
		}
		for _, key := range []string{"code", "error_code"} {
			switch fields[key] {
			case nil, "", "0", float64(0):
				continue
			case "11351", float64(11351):
				return 404
			case "11140", float64(11140):
				return 403
			case "429", float64(429), "TM.00001041", "TM.00001050", "CREDIT_EXHAUSTED":
				return 429
			default:
				raw := strings.TrimSpace(chatString(fields["error_msg"]) + " " + chatString(fields["message"]) + " " + chatString(fields["msg"]))
				full := strings.TrimSpace(fmt.Sprint(fields[key]) + " " + raw)
				if isCodeArtsCreditExhausted(fmt.Sprint(fields[key]), full) || isCodeArtsConcurrency(fmt.Sprint(fields[key]), full) {
					return 429
				}
				if isCodeArtsParamErrorMessage(raw) || isCloudWAFMessage(raw) || isCloudWAFMessage(full) {
					return 400
				}
				return 502
			}
		}
	}
	if obj["error"] != nil {
		return 502
	}
	return 0
}

func providerUsage(obj providerObject) providerObject {
	u := chatMap(obj["usage"])
	for _, k := range []string{"prompt_tokens", "completion_tokens", "total_tokens", "credit", "cached_tokens", "reasoning_tokens"} {
		if v, ok := obj[k].(float64); ok && u[k] == nil {
			if u == nil {
				u = providerObject{}
			}
			u[k] = v
		}
	}
	if len(u) == 0 {
		return nil
	}
	if u["prompt_tokens"] == nil && u["input_tokens"] != nil {
		u["prompt_tokens"] = u["input_tokens"]
	}
	if u["completion_tokens"] == nil && u["output_tokens"] != nil {
		u["completion_tokens"] = u["output_tokens"]
	}
	if u["total_tokens"] == nil && (u["prompt_tokens"] != nil || u["completion_tokens"] != nil) {
		u["total_tokens"] = chatNumber(u["prompt_tokens"]) + chatNumber(u["completion_tokens"])
	}
	normalizeChatUsage(u)
	return u
}

// A pull adapter between provider wire formats and the existing three Go
// translators. No pump goroutine, so cancellation or a failed client write
// immediately stops reading. CodeArts also emits adjacent single-line events
// without the usual empty separator and cumulative text snapshots.
type providerStream struct {
	lines                *bufio.Scanner
	jsonBody             io.Reader
	realm, previous      string
	pending              []byte
	usage                providerObject
	onContent            func()
	done, finished, seen bool
	blocked              bool
	creditExhausted      bool
	inThink              bool
	thinkBuf             string
	status               int
}

func (p *providerStream) splitThinkingStream(text string) (reasoning, clean string) {
	p.thinkBuf += text
	for len(p.thinkBuf) > 0 {
		low := strings.ToLower(p.thinkBuf)
		if !p.inThink {
			idx := strings.Index(low, "<think")
			if idx == -1 {
				keep := 0
				for i := 1; i <= 9 && i <= len(p.thinkBuf); i++ {
					if strings.HasPrefix("<think", low[len(p.thinkBuf)-i:]) && i > keep {
						keep = i
					}
				}
				if keep > 0 {
					if len(p.thinkBuf) > keep {
						clean += p.thinkBuf[:len(p.thinkBuf)-keep]
					}
					p.thinkBuf = p.thinkBuf[len(p.thinkBuf)-keep:]
					break
				}
				clean += p.thinkBuf
				p.thinkBuf = ""
				break
			}
			matched := ""
			for _, tag := range []string{"<thinking>", "<think>"} {
				if strings.HasPrefix(low[idx:], tag) {
					matched = tag
					break
				}
			}
			if matched == "" {
				if idx == 0 {
					if strings.HasPrefix("<thinking>", low) || strings.HasPrefix("<think>", low) {
						break
					}
					clean += p.thinkBuf[:1]
					p.thinkBuf = p.thinkBuf[1:]
					continue
				}
				clean += p.thinkBuf[:idx+1]
				p.thinkBuf = p.thinkBuf[idx+1:]
				continue
			}
			if idx > 0 {
				clean += p.thinkBuf[:idx]
			}
			p.thinkBuf = p.thinkBuf[idx+len(matched):]
			p.inThink = true
		} else {
			bestPos, bestTag := -1, ""
			for _, tag := range []string{"</thinking>", "</think>"} {
				if pos := strings.Index(low, tag); pos != -1 && (bestPos == -1 || pos < bestPos) {
					bestPos, bestTag = pos, tag
				}
			}
			if bestPos == -1 {
				keep := 0
				for _, tag := range []string{"</thinking>", "</think>"} {
					for i := 1; i < len(tag) && i <= len(p.thinkBuf); i++ {
						if strings.HasPrefix(tag, low[len(p.thinkBuf)-i:]) && i > keep {
							keep = i
						}
					}
				}
				if keep > 0 {
					if len(p.thinkBuf) > keep {
						reasoning += p.thinkBuf[:len(p.thinkBuf)-keep]
					}
					p.thinkBuf = p.thinkBuf[len(p.thinkBuf)-keep:]
					break
				}
				reasoning += p.thinkBuf
				p.thinkBuf = ""
				break
			}
			if bestPos > 0 {
				reasoning += p.thinkBuf[:bestPos]
			}
			p.thinkBuf = p.thinkBuf[bestPos+len(bestTag):]
			p.inThink = false
		}
	}
	return reasoning, clean
}

func stripReasoningEcho(content, reasoning string) string {
	r := strings.TrimSpace(reasoning)
	c := strings.TrimLeft(content, " \t\r\n")
	if len(r) < 16 || c == "" {
		return content
	}
	if strings.HasPrefix(c, r) {
		rest := strings.TrimLeft(c[len(r):], " \t\r\n")
		if rest != "" {
			return rest
		}
	}
	return content
}

func newProviderStream(src io.Reader, realm, mime string) *providerStream {
	p := &providerStream{realm: realm, status: 502}
	if strings.Contains(strings.ToLower(mime), "application/json") {
		p.jsonBody = src
	} else {
		p.lines = bufio.NewScanner(src)
		p.lines.Buffer(make([]byte, 4096), 8<<20)
	}
	return p
}

func (p *providerStream) mergeUsage(obj providerObject) {
	if u := providerUsage(obj); u != nil {
		if p.usage == nil {
			p.usage = u
		} else if chatNumber(u["total_tokens"]) >= chatNumber(p.usage["total_tokens"]) || u["total_tokens"] == nil {
			for k, v := range u {
				p.usage[k] = v
			}
		}
	}
}

func (p *providerStream) drainUsage() {
	for i := 0; i < maxErrorDrain; i++ {
		obj, terminal, err := p.next()
		if obj != nil {
			p.mergeUsage(obj)
		}
		if terminal || err != nil {
			return
		}
	}
}

func (p *providerStream) Read(dst []byte) (int, error) {
	for len(p.pending) == 0 {
		if p.done {
			return 0, io.EOF
		}
		obj, terminal, err := p.next()
		if err != nil {
			return 0, err
		}
		if obj != nil {
			p.mergeUsage(obj)
			if p.realm == "codearts" && codeArtsBlocked(obj) {
				p.blocked = true
				return 0, errContentBlocked
			}
			if status := providerFailure(obj); status != 0 {
				if p.realm == "codearts" && status == 429 {
					for _, fields := range []providerObject{chatMap(obj["error"]), obj} {
						if fields == nil {
							continue
						}
						code := chatString(fields["error_code"])
						if code == "" {
							code = chatString(fields["code"])
						}
						msg := strings.TrimSpace(chatString(fields["error_msg"]) + " " + chatString(fields["message"]) + " " + chatString(fields["msg"]))
						if isCodeArtsCreditExhausted(code, code+" "+msg) {
							p.creditExhausted = true
							break
						}
					}
				}
				p.status = status
				return 0, errProviderReply
			}
			chunk, stop, err := p.chunk(obj)
			if err != nil {
				if errors.Is(err, errProviderFinish) {
					if !terminal {
						p.drainUsage()
					}
					return 0, errProviderReply
				}
				return 0, err
			}
			terminal = terminal || stop
			if chunk != nil {
				p.pending, err = chatFrame(chunk)
				if err != nil {
					return 0, err
				}
				// The upstream is always streamed, including for non-streaming
				// clients. Observe the normalized frame before aggregation so both
				// response modes get the same TTFT semantics as the Python engine.
				if p.onContent != nil && contentFrame(p.pending) {
					callback := p.onContent
					p.onContent = nil
					callback()
				}
			}
		}
		if terminal {
			if !p.seen {
				return 0, io.ErrUnexpectedEOF
			}
			if !p.finished {
				p.pending = append(p.pending, []byte("data: {\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n")...)
			}
			if p.usage != nil {
				tail, err := chatFrame(providerObject{"choices": []any{}, "usage": p.usage})
				if err != nil {
					return 0, err
				}
				p.pending = append(p.pending, tail...)
			}
			p.pending = append(p.pending, "data: [DONE]\n\n"...)
			p.done = true
		}
	}
	n := copy(dst, p.pending)
	p.pending = p.pending[n:]
	return n, nil
}

func (p *providerStream) next() (providerObject, bool, error) {
	if p.jsonBody != nil {
		obj, err := providerJSON(p.jsonBody)
		return obj, true, err
	}
	var payload []byte
	errorEvent := false
	for p.lines.Scan() {
		line := bytes.TrimSpace(p.lines.Bytes())
		if len(line) == 0 && (len(payload) > 0 || errorEvent) {
			return nil, false, errProviderReply
		}
		if bytes.HasPrefix(line, []byte("event:")) && strings.TrimSpace(string(line[6:])) == "error" {
			if p.realm == "codearts" {
				errorEvent = true
				continue
			}
			return nil, false, errProviderReply
		}
		data, ok := bytes.CutPrefix(line, []byte("data:"))
		if !ok {
			continue
		}
		data = bytes.TrimSpace(data)
		if len(data) == 0 {
			continue
		}
		if !errorEvent && len(payload) == 0 && bytes.Equal(data, []byte("[DONE]")) {
			return nil, true, nil
		}
		if len(payload)+len(data) > 8<<20 {
			return nil, false, errProviderReply
		}
		payload = append(payload, data...)
		if !utf8.Valid(payload) {
			return nil, false, errProviderReply
		}
		var obj providerObject
		if json.Unmarshal(payload, &obj) == nil && obj != nil {
			if errorEvent && !codeArtsBlocked(obj) && providerFailure(obj) == 0 {
				return nil, false, errProviderReply
			}
			return obj, false, nil
		}
		// Multi-line SSE data fields are joined with LF, never concatenated
		// into an unquoted JSON token.
		payload = append(payload, '\n')
	}
	if p.lines.Err() != nil {
		return nil, false, errProviderReply
	}
	return nil, false, io.ErrUnexpectedEOF
}

func (p *providerStream) chunk(obj providerObject) (providerObject, bool, error) {
	var delta providerObject
	var finish any
	if choices := chatList(obj["choices"]); len(choices) > 0 {
		choice := chatMap(choices[0])
		if choice == nil {
			return nil, false, errProviderReply
		}
		if isErrorFinishReason(choice["finish_reason"]) {
			return nil, false, errProviderFinish
		}
		delta = chatMap(choice["delta"])
		if delta == nil {
			delta = chatMap(choice["message"])
		}
		finish = choice["finish_reason"]
	} else if d := chatMap(obj["delta"]); d != nil {
		delta = d
	} else if p.realm == "codearts" {
		text, ok := obj["text"].(string)
		if output := chatList(obj["output"]); len(output) > 0 {
			var b strings.Builder
			for _, item := range output {
				if m := chatMap(item); m["type"] == "output_text" {
					b.WriteString(chatString(m["text"]))
				}
			}
			text, ok = b.String(), true
		}
		if ok {
			if strings.TrimSpace(text) == "[DONE]" || strings.EqualFold(strings.TrimSpace(text), "done") {
				return nil, true, nil
			}
			piece := strings.TrimPrefix(text, p.previous)
			p.previous = text
			if piece != "" {
				delta = providerObject{"content": piece}
			}
		}
	}
	if len(delta) == 0 && finish == nil {
		return nil, false, nil
	}
	if delta == nil {
		delta = providerObject{}
	}
	if p.realm == "raccoon" {
		if reason, ok := delta["reasoning_content"].(string); ok {
			delta["reasoning_content"] = providerThinkTags.ReplaceAllString(reason, "")
		}
	} else if p.realm != "codearts" {
		if piece, ok := delta["content"].(string); ok && piece != "" {
			if p.inThink || strings.Contains(strings.ToLower(piece), "<think") {
				reasonPart, cleanPart := p.splitThinkingStream(piece)
				if reasonPart != "" {
					if prev, _ := delta["reasoning_content"].(string); prev != "" {
						delta["reasoning_content"] = prev + reasonPart
					} else {
						delta["reasoning_content"] = reasonPart
					}
				}
				if cleanPart != "" {
					delta["content"] = cleanPart
				} else {
					delete(delta, "content")
				}
			}
		}
		if content, ok := delta["content"].(string); ok && content != "" {
			if reason, ok := delta["reasoning_content"].(string); ok && reason != "" {
				delta["content"] = stripReasoningEcho(content, reason)
			}
		}
	}
	if len(delta) > 0 {
		p.seen = true
	}
	if chatString(finish) != "" {
		p.finished = true
	}
	chunk := providerObject{"object": "chat.completion.chunk", "choices": []any{providerObject{"index": 0, "delta": delta, "finish_reason": finish}}}
	if id := chatString(obj["id"]); id != "" {
		chunk["id"] = id
	}
	if created := obj["created"]; created != nil {
		chunk["created"] = created
	}
	return chunk, false, nil
}
