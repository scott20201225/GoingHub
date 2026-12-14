package main

import (
	"bytes"
	"compress/gzip"
	"encoding/json"
	"testing"
)

func TestDeepWire(t *testing.T) {
	base := map[string]string{"X-Conversation-Message-ID": "msg", "X-Request-ID": "msg", "X-Root-Request-ID": "turn", "X-Conversation-Request-ID": "turn", "X-Model-ID": "snapshot", "baggage": "request=turn"}
	last := ""
	for _, profile := range []string{"", "cli", "vscode", "desktop_compat"} {
		p, err := deepProtocol("chat", map[string]any{"messages": []any{map[string]any{"role": "user", "content": "hello"}}}, "deepseek-v4.1-flash-sg", "You are a helpful assistant.")
		if err != nil {
			t.Fatal(err)
		}
		if err = prepareDeepWire(&p, base, profile, p.Model); err != nil {
			t.Fatal(err)
		}
		h := p.Upstream.Headers
		id := h["X-Request-ID"]
		turn := h["X-Conversation-Request-ID"]
		if id == last || len(id) != 32 || len(turn) != 32 || h["X-Conversation-Message-ID"] != id || h["X-Root-Request-ID"] != turn || h["baggage"] != "request="+turn || h["X-Model-ID"] != p.Model || base["X-Request-ID"] != "msg" {
			t.Fatal(profile)
		}
		last = id
		d := json.NewDecoder(bytes.NewReader(p.Upstream.Body))
		if profile == "cli" || profile == "vscode" {
			z, e := gzip.NewReader(bytes.NewReader(p.Upstream.Body))
			if e != nil {
				t.Fatal(e)
			}
			defer z.Close()
			d = json.NewDecoder(z)
		}
		var obj map[string]any
		if err = d.Decode(&obj); err != nil {
			t.Fatal(err)
		}
		msgs := chatList(obj["messages"])
		if len(msgs) != 2 || chatMap(msgs[0])["role"] != "system" || obj["model"] != p.Model {
			t.Fatal("body")
		}
		if profile == "cli" && obj["cache_retention"] != "long" {
			t.Fatal("cli")
		}
		if profile == "desktop_compat" && chatMap(msgs[1])["conversationRequestId"] != turn {
			t.Fatal("turn")
		}
	}
}
