package main

import (
	"bytes"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"io"
	"net/http"
	"strings"
)

// Gemini shares Chat's authorization, account lease and atomic settlement.
func geminiChat(raw []byte, model string) ([]byte, bool) {
	b, _, ok := geminiRequest(raw, model)
	return b, ok
}

func geminiRequest(raw []byte, model string) ([]byte, bool, bool) {
	var src protocolObject
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	if dec.Decode(&src) != nil || dec.Decode(new(any)) != io.EOF {
		return nil, false, false
	}
	body, ok := geminiFields(src, "contents generationConfig systemInstruction tools toolConfig")
	if !ok {
		return nil, false, false
	}
	messages, ok := geminiMessages(body)
	if !ok {
		return nil, false, false
	}
	chat := protocolObject{"model": model, "messages": messages}
	thoughts, ok := geminiGeneration(body["generationConfig"], chat)
	if !ok || !geminiFunctions(body, chat) {
		return nil, false, false
	}
	b, err := json.Marshal(chat)
	return b, thoughts, err == nil
}

type geminiWriter struct {
	http.ResponseWriter
	model    string
	stream   bool
	thoughts bool
	status   int
}

func (w *geminiWriter) Unwrap() http.ResponseWriter { return w.ResponseWriter }
func (w *geminiWriter) WriteHeader(code int) {
	w.status = code
	if code >= 200 && code < 300 {
		// deepWriter commits headers before Write translates the Chat payload.
		w.Header().Del("Content-Length")
		if w.stream {
			w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
			w.Header().Set("Cache-Control", "no-cache")
		} else {
			w.Header().Set("Content-Type", "application/json; charset=utf-8")
		}
	}
	if code >= 400 {
		switch code {
		case 400, 401, 403, 404, 413, 429:
		default:
			code = 502
		}
	}
	w.ResponseWriter.WriteHeader(code)
}
func (w *geminiWriter) Write(b []byte) (int, error) {
	if w.status >= 400 {
		return w.ResponseWriter.Write(b)
	}
	var chat struct {
		Choices []struct {
			Finish  string `json:"finish_reason"`
			Message struct {
				Content   string
				Reasoning string `json:"reasoning_content"`
				Legacy    string `json:"reasoning"`
				Calls     []struct {
					ID       string
					Function struct{ Name, Arguments string }
				} `json:"tool_calls"`
			}
		}
		Usage struct {
			Prompt     int64 `json:"prompt_tokens"`
			Completion int64 `json:"completion_tokens"`
		}
	}
	if json.Unmarshal(b, &chat) != nil || len(chat.Choices) == 0 {
		http.Error(w.ResponseWriter, "invalid chat response", 502)
		return len(b), nil
	}
	var id [8]byte
	if _, err := rand.Read(id[:]); err != nil {
		return 0, err
	}
	choice := chat.Choices[0]
	msg := choice.Message
	var parts []any
	if w.thoughts {
		text := msg.Reasoning
		if text == "" {
			text = msg.Legacy
		}
		if text != "" {
			parts = append(parts, protocolObject{"thought": true, "text": text})
		}
	}
	if msg.Content != "" {
		parts = append(parts, protocolObject{"text": msg.Content})
	}
	finish := "STOP"
	switch choice.Finish {
	case "length":
		finish = "MAX_TOKENS"
	case "content_filter":
		finish = "SAFETY"
	}
	for _, call := range msg.Calls {
		args := json.RawMessage(call.Function.Arguments)
		if len(args) == 0 {
			args = json.RawMessage("{}")
		}
		if !protocolToolName.MatchString(call.Function.Name) || !json.Valid(args) || bytes.TrimSpace(args)[0] != '{' {
			finish = "MALFORMED_FUNCTION_CALL"
			break
		}
		fn := protocolObject{"name": call.Function.Name, "args": args}
		if call.ID != "" {
			fn["id"] = call.ID
		}
		parts = append(parts, protocolObject{"functionCall": fn})
	}
	if len(parts) == 0 {
		parts = []any{protocolObject{"text": ""}}
	}
	usage := chat.Usage
	out, _ := json.Marshal(map[string]any{
		"responseId": "wb-" + hex.EncodeToString(id[:]), "modelVersion": w.model,
		"usageMetadata": map[string]any{"promptTokenCount": usage.Prompt, "candidatesTokenCount": usage.Completion, "totalTokenCount": usage.Prompt + usage.Completion},
		"candidates":    []any{map[string]any{"index": 0, "finishReason": finish, "content": map[string]any{"role": "model", "parts": parts}}},
	})
	if w.status == 0 {
		w.WriteHeader(http.StatusOK)
	}
	if w.stream {
		out = append(append([]byte("data: "), out...), '\n', '\n')
	}
	_, err := w.ResponseWriter.Write(out)
	if err != nil {
		return 0, err
	}
	return len(b), nil
}

func (g *gateway) tryGemini(w http.ResponseWriter, r *http.Request) bool {
	const prefix = "/v1beta/models/"
	limit := int64(maxFrame)
	if g.deep != nil {
		limit = maxChatBody
		if p := g.deep.policy.Load(); p != nil && p.MaxPayloadMB > 0 && p.MaxPayloadMB <= 256 {
			limit = int64(p.MaxPayloadMB) << 20
		}
	}
	if !strings.HasPrefix(r.URL.Path, prefix) || r.Method != "POST" || r.ContentLength > limit || r.URL.RawPath != "" || r.Header.Get("Content-Encoding") != "" || r.Header.Get("Authorization") == "" || (r.URL.RawQuery != "" && r.URL.RawQuery != "alt=sse") {
		return false
	}
	model, action, ok := strings.Cut(strings.TrimPrefix(r.URL.Path, prefix), ":")
	if !ok || model == "" || strings.Contains(model, "/") || (action != "generateContent" && action != "streamGenerateContent") {
		return false
	}
	raw, err := io.ReadAll(io.LimitReader(r.Body, limit+1))
	if int64(len(raw)) > limit {
		g.hit("rejected", "other")
		http.Error(w, "body too large", 413)
		return true
	}
	if err != nil || len(raw) == 0 || (r.ContentLength > 0 && int64(len(raw)) != r.ContentLength) {
		g.hit("rejected", "other")
		http.Error(w, "invalid body", 400)
		return true
	}
	r.Body = io.NopCloser(bytes.NewReader(raw))
	body, thoughts, ok := geminiRequest(raw, model)
	if !ok {
		return false
	}
	c := r.Clone(r.Context())
	c.URL.Path = "/v1/chat/completions"
	c.URL.RawQuery = ""
	c.Body = io.NopCloser(bytes.NewReader(body))
	c.ContentLength = int64(len(body))
	gw := &geminiWriter{ResponseWriter: w, model: model, thoughts: thoughts, stream: action == "streamGenerateContent" || r.URL.RawQuery == "alt=sse"}
	if g.deep != nil {
		g.deepRequest(gw, c, "chat")
		return true
	}
	return g.tryNative(streamWriter{gw}, c, "chat") == ""
}
