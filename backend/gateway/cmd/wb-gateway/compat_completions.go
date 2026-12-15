package main

import (
	"bytes"
	"encoding/json"
	"net/http"
	"time"
)

// One deep request per choice keeps admission and settlement authoritative.
func (g *gateway) compatCompletions(w http.ResponseWriter, r *http.Request, b protocolObject) {
	bad := func() {
		nativeError(streamWriter{w}, "chat", 400, false, "invalid or unsupported completion parameters")
	}
	prompts := chatList(b["prompt"])
	if s, ok := b["prompt"].(string); ok {
		prompts = []any{s}
	}
	n := 1
	if b["n"] != nil {
		v, ok := protocolNumber(b["n"])
		if !ok || v < 1 || v > 128 || v != float64(int(v)) {
			bad()
			return
		}
		n = int(v)
	}
	if len(prompts) == 0 || len(prompts) > 128/n || b["best_of"] != nil && b["best_of"] != float64(n) || b["suffix"] != nil && b["suffix"] != "" || b["logprobs"] != nil || b["messages"] != nil {
		bad()
		return
	}
	for _, v := range prompts {
		if _, ok := v.(string); !ok {
			bad()
			return
		}
	}
	echo, ok := b["echo"].(bool)
	if !ok && b["echo"] != nil {
		bad()
		return
	}
	for _, key := range []string{"prompt", "echo", "best_of", "suffix", "n", "logprobs"} {
		delete(b, key)
	}
	stream := b["stream"] == true
	s := &completionOutput{ResponseWriter: w, id: responseID("cmpl-"), created: time.Now().Unix(), model: chatString(b["model"]), usage: protocolObject{}}
	var choices []any
	for _, prompt := range prompts {
		b["messages"] = []any{protocolObject{"role": "user", "content": prompt}}
		for i := 0; i < n; i++ {
			if r.Context().Err() != nil {
				return
			}
			if echo {
				s.prefix = prompt.(string)
			}
			if stream {
				s.done = false
				g.deepRequest(s, compatRequest(r, b), "chat")
				if !s.done || s.failed {
					return
				}
			} else {
				var c compatCapture
				g.deepRequest(&c, compatRequest(r, b), "chat")
				obj := c.result(w, "chat")
				if obj == nil {
					return
				}
				list := chatList(obj["choices"])
				if len(list) != 1 {
					nativeError(streamWriter{w}, "chat", 502, false, "invalid completion")
					return
				}
				choice := chatMap(list[0])
				choices = append(choices, s.choice(chatString(chatMap(choice["message"])["content"]), choice["finish_reason"]))
				s.addUsage(chatMap(obj["usage"]))
			}
			s.index++
		}
	}
	if stream {
		if len(s.usage) > 0 {
			obj := s.object([]any{})
			obj["usage"] = s.usage
			if s.send(obj) != nil {
				return
			}
		}
		_, _ = streamWriter{w}.Write([]byte("data: [DONE]\n\n"))
		return
	}
	out := s.object(choices)
	out["usage"] = s.usage
	compatJSON(w, out)
}

type completionOutput struct {
	http.ResponseWriter
	id, model, prefix     string
	created               int64
	index                 int
	usage                 protocolObject
	done, failed, started bool
}

func (s *completionOutput) Unwrap() http.ResponseWriter { return s.ResponseWriter }
func (s *completionOutput) WriteHeader(code int) {
	if code >= 400 {
		s.failed = true
	}
	if !s.started {
		s.ResponseWriter.WriteHeader(code)
	}
}
func (s *completionOutput) object(choices []any) protocolObject {
	return protocolObject{"id": s.id, "object": "text_completion", "created": s.created, "model": s.model, "choices": choices}
}
func (s *completionOutput) choice(text string, finish any) protocolObject {
	text = s.prefix + text
	s.prefix = ""
	return protocolObject{"text": text, "index": s.index, "finish_reason": finish, "logprobs": nil}
}
func (s *completionOutput) addUsage(u protocolObject) {
	for _, k := range []string{"prompt_tokens", "completion_tokens", "total_tokens"} {
		if u[k] != nil {
			s.usage[k] = chatNumber(s.usage[k]) + chatNumber(u[k])
		}
	}
}
func (s *completionOutput) send(obj protocolObject) error {
	frame, err := chatFrame(obj)
	if err != nil {
		return err
	}
	s.started = true
	_, err = streamWriter{s.ResponseWriter}.Write(frame)
	return err
}

// Native chat emits complete frames; its settlement tail may contain several.
func (s *completionOutput) Write(data []byte) (int, error) {
	if s.failed {
		if !s.started {
			return s.ResponseWriter.Write(data)
		}
		nativeError(streamWriter{s.ResponseWriter}, "chat", 502, true, "completion failed")
		return len(data), nil
	}
	for _, line := range bytes.Split(data, []byte("\n")) {
		if !bytes.HasPrefix(line, []byte("data:")) {
			continue
		}
		raw := bytes.TrimSpace(line[5:])
		if bytes.Equal(raw, []byte("[DONE]")) {
			s.done = true
			continue
		}
		var chunk protocolObject
		if json.Unmarshal(raw, &chunk) != nil {
			return 0, errProtocolInput
		}
		if chunk["error"] != nil {
			s.failed = true
			return len(data), s.send(chunk)
		}
		s.addUsage(chatMap(chunk["usage"]))
		for _, v := range chatList(chunk["choices"]) {
			a := chatMap(v)
			text := chatString(chatMap(a["delta"])["content"])
			if text == "" && a["finish_reason"] == nil {
				continue
			}
			if err := s.send(s.object([]any{s.choice(text, a["finish_reason"])})); err != nil {
				return 0, err
			}
		}
	}
	return len(data), nil
}
