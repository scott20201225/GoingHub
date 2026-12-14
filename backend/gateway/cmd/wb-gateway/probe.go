package main

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"time"
)

// Only the authenticated local control channel can create a pinned probe.
// No public request header is interpreted as a scheduler override.
type probeKey struct{}
type probeState struct{ uid, id string }

func (g *gateway) probe(w http.ResponseWriter, r *http.Request) {
	var spec struct {
		KeyID                    string `json:"key_id"`
		UID, Realm, Model, Route string
		Stream                   bool
	}
	if json.NewDecoder(http.MaxBytesReader(w, r.Body, 8192)).Decode(&spec) != nil || spec.Model == "" || spec.KeyID == "" || (spec.Realm != "intl" && spec.Realm != "cn") {
		http.Error(w, "invalid probe", 400)
		return
	}
	path := map[string]string{"chat": "/v1/chat/completions", "messages": "/v1/messages", "responses": "/v1/responses"}[spec.Route]
	if path == "" {
		http.Error(w, "invalid route", 400)
		return
	}
	p := g.deep.policy.Load()
	if !p.current() {
		http.Error(w, "stale policy", 503)
		return
	}
	var secret string
	for _, k := range p.Keys {
		if k.ID == spec.KeyID && k.Enabled && (k.Realm == "" || k.Realm == spec.Realm) {
			secret = k.Secret
			break
		}
	}
	if secret == "" {
		http.Error(w, "key not available", 403)
		return
	}
	payload := map[string]any{"model": spec.Model, "stream": spec.Stream}
	const prompt = "Reply with only OK."
	if spec.Route == "responses" {
		payload["input"] = prompt
		payload["max_output_tokens"] = 64
	} else {
		payload["messages"] = []any{map[string]any{"role": "user", "content": prompt}}
		payload["max_tokens"] = 64
	}
	raw, _ := json.Marshal(payload)
	ctx, cancel := context.WithTimeout(r.Context(), 40*time.Second)
	defer cancel()
	state := &probeState{uid: spec.UID}
	req, _ := http.NewRequestWithContext(context.WithValue(ctx, probeKey{}, state), "POST", path, bytes.NewReader(raw))
	req.RemoteAddr = r.RemoteAddr
	req.Header.Set("Authorization", "Bearer "+secret)
	req.Header.Set("X-Realm", spec.Realm)
	req.Header.Set("Content-Type", "application/json")
	out := httptest.NewRecorder()
	start := time.Now()
	g.ServeHTTP(out, req)
	var reply string
	if out.Code == 200 {
		if spec.Stream {
			complete := false
			for _, line := range strings.Split(out.Body.String(), "\n") {
				if !strings.HasPrefix(line, "data:") {
					continue
				}
				data := strings.TrimSpace(strings.TrimPrefix(line, "data:"))
				if data == "[DONE]" {
					complete = true
					continue
				}
				var chunk struct {
					Choices []struct{ Delta struct{ Content string } }
				}
				if json.Unmarshal([]byte(data), &chunk) == nil && len(chunk.Choices) > 0 {
					reply += chunk.Choices[0].Delta.Content
				}
			}
			if !complete {
				reply = ""
			}
		} else {
			var result struct {
				Choices []struct{ Message struct{ Content string } }
				Output  string `json:"output_text"`
				Content []struct{ Text string }
			}
			if json.Unmarshal(out.Body.Bytes(), &result) == nil {
				switch spec.Route {
				case "chat":
					if len(result.Choices) > 0 {
						reply = result.Choices[0].Message.Content
					}
				case "responses":
					reply = result.Output
				case "messages":
					for _, v := range result.Content {
						reply += v.Text
					}
				}
			}
		}
	}
	reply = strings.TrimSpace(reply)
	if len([]rune(reply)) > 80 {
		reply = string([]rune(reply)[:80])
	}
	json.NewEncoder(w).Encode(map[string]any{"ok": true, "status": out.Code, "reply": reply, "event": state.id, "ms": time.Since(start).Milliseconds()})
}
