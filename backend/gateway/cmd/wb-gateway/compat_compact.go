package main

import (
	"crypto/aes"
	"crypto/cipher"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"strings"
)

// Bind the opaque replay item to the caller, just like previous_response_id.
// Domain separation prevents using the history owner digest as an AES key.
func compactCipher(secret string) cipher.AEAD {
	key := sha256.Sum256([]byte("wb/compaction/v1\x00" + secret))
	block, _ := aes.NewCipher(key[:])
	aead, err := cipher.NewGCM(block)
	if err != nil {
		panic(err)
	}
	return aead
}

func (g *gateway) compatResponses(w http.ResponseWriter, r *http.Request, b protocolObject, compact bool) {
	secret := deepSecret(r)
	owner, _ := r.Context().Value(pinnedAccount{}).(string)
	if owner != "" {
		secret += "\x00" + owner
	}
	items := historyInput(b["input"])
	kept := make([]any, 0, len(items)+1)
	lastUser := ""
	for _, v := range items {
		m := chatMap(v)
		switch m["type"] {
		case "compaction_trigger":
			compact = true
			continue
		case "compaction", "compaction_summary", "context_compaction":
			raw, err := base64.StdEncoding.DecodeString(chatString(m["encrypted_content"]))
			if err == nil {
				aead := compactCipher(secret)
				if len(raw) < aead.NonceSize() {
					err = errProtocolInput
				} else {
					raw, err = aead.Open(nil, raw[:aead.NonceSize()], raw[aead.NonceSize():], nil)
				}
			}
			if err != nil || len(raw) == 0 {
				nativeError(streamWriter{w}, "responses", 400, false, "invalid compaction item")
				return
			}
			v = protocolObject{"role": "user", "content": "Previous conversation summary:\n" + string(raw)}
		case "message", "user", nil:
			if m["role"] == "user" || m["role"] == nil {
				text, _ := json.Marshal(v)
				lastUser = string(text)
			}
		}
		kept = append(kept, v)
	}
	if !compact {
		if _, ok := b["input"].([]any); ok {
			b["input"] = kept
		}
		g.deepRequest(w, compatRequest(r, b), "responses")
		return
	}
	if len(kept) == 0 && b["previous_response_id"] == nil {
		nativeError(streamWriter{w}, "responses", 400, false, "compaction requires history")
		return
	}
	if !strings.Contains(strings.ToUpper(lastUser), "CONTEXT CHECKPOINT COMPACTION") {
		kept = append(kept, protocolObject{"role": "user", "content": "CONTEXT CHECKPOINT COMPACTION. Summarize the conversation for the next assistant. Preserve the user's goals, constraints, decisions, completed work, relevant references and remaining steps. Do not continue the task or call tools. Return only the handoff summary."})
	}
	stream := b["stream"] == true
	store := b["store"] == nil || b["store"] == true
	if _, ok := b["store"].(bool); b["store"] != nil && !ok {
		nativeError(streamWriter{w}, "responses", 400, false, "invalid store")
		return
	}
	for _, k := range []string{"tools", "tool_choice", "parallel_tool_calls", "text", "context_management"} {
		delete(b, k)
	}
	b["input"], b["stream"], b["store"] = kept, false, false
	var c compatCapture
	if owner != "" && b["previous_response_id"] != nil {
		expanded, err := g.resumeHistory(secret, b)
		if err != nil {
			nativeError(streamWriter{w}, "responses", 400, false, "invalid or expired previous_response_id")
			return
		}
		b = expanded
	}
	g.deepRequest(&c, compatRequest(r, b), "responses")
	result := c.result(w, "responses")
	if result == nil {
		return
	}
	summary := strings.TrimSpace(chatString(result["output_text"]))
	if result["status"] != "completed" || summary == "" {
		nativeError(streamWriter{w}, "responses", 502, false, "compaction produced no complete summary")
		return
	}
	aead := compactCipher(secret)
	nonce := make([]byte, aead.NonceSize())
	if _, err := rand.Read(nonce); err != nil {
		nativeError(streamWriter{w}, "responses", 503, false, "random source unavailable")
		return
	}
	blob := aead.Seal(nonce, nonce, []byte(summary), nil)
	item := protocolObject{"type": "compaction", "id": responseID("cmp_"), "encrypted_content": base64.StdEncoding.EncodeToString(blob)}
	out := protocolObject{"object": "response", "status": "completed", "output": []any{item}, "output_text": "", "metadata": protocolObject{}}
	copyProtocolFields(out, result, "id created_at model usage")
	if store {
		// Resume only the summary, never the original uncompressed transcript.
		history, _ := json.Marshal([]any{protocolObject{"role": "user", "content": "Previous conversation summary:\n" + summary}})
		g.history.put(sha256.Sum256([]byte(secret)), chatString(out["id"]), history)
	}
	if !stream {
		compatJSON(w, out)
		return
	}
	w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
	w.Header().Set("Cache-Control", "no-cache")
	tr := responseTranslator{stream: true, emit: func(frame []byte) error {
		if _, err := w.Write(frame); err != nil {
			return err
		}
		return http.NewResponseController(w).Flush()
	}}
	start := protocolObject{"status": "in_progress", "output": []any{}}
	copyProtocolFields(start, out, "id object created_at model output_text metadata")
	tr.send("response.created", protocolObject{"response": start})
	tr.send("response.in_progress", protocolObject{"response": start})
	tr.send("response.output_item.done", protocolObject{"output_index": 0, "item": item})
	tr.send("response.completed", protocolObject{"response": out})
}
