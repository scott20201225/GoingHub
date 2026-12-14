package main

import (
	"encoding/json"
	"testing"
)

func TestGeminiTextContract(t *testing.T) {
	raw := []byte(`{"system_instruction":{"parts":[{"text":"system"}]},"contents":[{"role":"model","parts":[{"text":"hi"}]},{"parts":[{"text":"你"},{"text":"好"}]}],"generationConfig":{"maxOutputTokens":15,"topP":0.8,"stopSequences":["end"]}}`)
	encoded, ok := geminiChat(raw, "test")
	var v struct {
		Messages []struct{ Role, Content string }
		Max      int     `json:"max_tokens"`
		Top      float64 `json:"top_p"`
		Stop     []string
	}
	if !ok || json.Unmarshal(encoded, &v) != nil || len(v.Messages) != 3 || v.Messages[0].Role != "system" || v.Messages[1].Role != "assistant" || v.Messages[2].Content != "你\n好" || v.Max != 15 || v.Top != 0.8 || len(v.Stop) != 1 {
		t.Fatalf("invalid adapter: %s", encoded)
	}
	for _, input := range []string{`{"contents":{"parts":[{"text":"q"}]},"tools":[{"googleSearch":{}}]}`, `{"contents":{"parts":[{"inlineData":{"data":"abc"}}]}}`, `{"contents":[]}`, `{"contents":{"parts":[{"text":"q"}]}}{}`} {
		if _, ok := geminiChat([]byte(input), "test"); ok {
			t.Errorf("must defer extension %s", input)
		}
	}
}
