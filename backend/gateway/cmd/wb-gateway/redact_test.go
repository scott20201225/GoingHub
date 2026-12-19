package main

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestRedactPatternsAllowAndDeterminism(t *testing.T) {
	cfg := promptRedactConfig{
		Enabled: true,
		Words:   []string{"InternalCodename", "ProjectPhoenix"},
		Allow:   []string{"ProjectPhoenix"},
	}
	s := newRedactSession(cfg)
	in := "key=sk-proj-1234567890abcdefghij auth=Bearer tok_1234567890abcdefghij db=postgres://user:superpass@host/db password=\"mysecret123\" code=InternalCodename ok=ProjectPhoenix"
	out1 := s.redactText(in)
	out2 := s.redactText(in)
	if out1 != out2 {
		t.Fatalf("placeholder must be deterministic:\n%s\n%s", out1, out2)
	}
	for _, secret := range []string{"sk-proj-1234567890abcdefghij", "tok_1234567890abcdefghij", "superpass", "mysecret123", "InternalCodename"} {
		if strings.Contains(out1, secret) {
			t.Fatalf("secret %q leaked in %q", secret, out1)
		}
	}
	if !strings.Contains(out1, "ProjectPhoenix") {
		t.Fatalf("allowlisted word should stay intact: %q", out1)
	}
	restored := s.restoreText(out1, false)
	if restored != in {
		t.Fatalf("round-trip mismatch:\ngot:  %q\nwant: %q", restored, in)
	}
}

func TestRedactToolCallJSONAndSplitStream(t *testing.T) {
	s := newRedactSession(promptRedactConfig{Enabled: true, Words: []string{`val"with\quote`}})
	body := map[string]any{
		"messages": []any{
			map[string]any{
				"role":    "user",
				"content": `please pass val"with\quote to tool`,
			},
		},
	}
	redacted := s.redactBody("chat", body)
	msgs := redacted["messages"].([]any)
	prompt := msgs[0].(map[string]any)["content"].(string)
	token := prompt[strings.Index(prompt, "{{") : strings.Index(prompt, "}}")+2]

	// Non-stream JSON tool call arguments restoration must remain valid JSON.
	msg := map[string]any{
		"content": "got " + token,
		"tool_calls": []any{
			map[string]any{
				"function": map[string]any{
					"name":      "echo",
					"arguments": `{"arg":"` + token + `"}`,
				},
			},
		},
	}
	s.restoreChatMessage(msg)
	if msg["content"] != `got val"with\quote` {
		t.Fatalf("content restore mismatch: %q", msg["content"])
	}
	argsStr := msg["tool_calls"].([]any)[0].(map[string]any)["function"].(map[string]any)["arguments"].(string)
	var parsed map[string]string
	if err := json.Unmarshal([]byte(argsStr), &parsed); err != nil {
		t.Fatalf("restored arguments invalid JSON: %v (%s)", err, argsStr)
	}
	if parsed["arg"] != `val"with\quote` {
		t.Fatalf("unexpected arg value: %q", parsed["arg"])
	}

	// Stream restoration across 1-byte chunks including literal braces.
	input := `a { b {{not_token}} ` + token + ` end`
	r := newStreamRestorer(s, false)
	var buf strings.Builder
	for i := 0; i < len(input); i++ {
		buf.WriteString(r.feed(input[i : i+1]))
	}
	buf.WriteString(r.flush())
	want := `a { b {{not_token}} val"with\quote end`
	if buf.String() != want {
		t.Fatalf("split stream mismatch:\ngot:  %q\nwant: %q", buf.String(), want)
	}

	// Stream tool argument delta restoration via readChatSSERedacted.
	sse := "data: {\"choices\":[{\"index\":0,\"delta\":{\"tool_calls\":[{\"index\":0,\"function\":{\"arguments\":\"{\\\"k\\\":\\\"\"}}]}}]}\n\n" +
		"data: {\"choices\":[{\"index\":0,\"delta\":{\"tool_calls\":[{\"index\":0,\"function\":{\"arguments\":\"" + token[:5] + "\"}}]}}]}\n\n" +
		"data: {\"choices\":[{\"index\":0,\"delta\":{\"tool_calls\":[{\"index\":0,\"function\":{\"arguments\":\"" + token[5:] + "\\\"}\"}}]}}]}\n\n" +
		"data: [DONE]\n\n"
	var gotArgs strings.Builder
	_, err := readChatSSERedacted(strings.NewReader(sse), s, func(chunk map[string]any) error {
		for _, ch := range chatList(chunk["choices"]) {
			for _, tc := range chatList(chatMap(chatMap(ch)["delta"])["tool_calls"]) {
				gotArgs.WriteString(chatString(chatMap(chatMap(tc)["function"])["arguments"]))
			}
		}
		return nil
	})
	if err != nil {
		t.Fatalf("readChatSSERedacted failed: %v", err)
	}
	var streamedParsed map[string]string
	if err := json.Unmarshal([]byte(gotArgs.String()), &streamedParsed); err != nil {
		t.Fatalf("streamed tool args invalid JSON: %v (%s)", err, gotArgs.String())
	}
	if streamedParsed["k"] != `val"with\quote` {
		t.Fatalf("unexpected streamed tool arg: %q", streamedParsed["k"])
	}
}
