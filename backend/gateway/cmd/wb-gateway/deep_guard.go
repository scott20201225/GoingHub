package main

// Context-window guard for the deep provider path.
//
// PATCHED-BY-OPS (2026-12-15). Ported from the 2.2.7 Python gateway
// (`wb_codearts._fit_context_window` / `_model_context_limit` /
// `_estimate_prompt_tokens`), in production since 2026-12-04.
//
// Why this exists: CodeArts answers "The request param is invalid, Please
// check it" both when the body is too large (handled by deep_trim.go) *and*
// when prompt + output reservation exceeds the model's context window. The two
// causes are indistinguishable from the client's point of view, and the second
// one silently appears once the 2 MiB ingress cap is lifted.
//
// Strategy: give up output room rather than fail. A request that fits produces
// a shorter answer, which is strictly better than a 400. Only when even the
// minimum reservation does not fit is the request refused with a message that
// says what to do.

import (
	"encoding/json"
	"fmt"
)

const (
	// promptBytesPerToken is the calibrated text density for this deployment:
	// pure-text sessions measured 3.7-3.9 B/token over 930 KB - 1 MB bodies
	// (CJK-heavy mix). 3.6 is deliberately slightly optimistic - it is only
	// used to decide whether to shrink an output reservation, and
	// over-estimating would take away output room the user could have used.
	promptBytesPerToken = 3.6

	// tokensPerImage is the going rate for a screenshot-sized image. The
	// encoded payload is charged separately by the byte budget, not here.
	tokensPerImage = 1500

	// minOutputReserve is the smallest output allocation worth sending. Below
	// this the answer would be cut off after a handful of tokens, which is
	// worse than a clear error telling the caller to compact.
	minOutputReserve = 1024

	// defaultContextWindow is the fallback when the model catalogue carries no
	// metadata. 1,048,576 is deepseek-v4.1-flash-1017's documented window and
	// the value every production request on this deployment has used.
	defaultContextWindow = 1_048_576
)

// knownContextWindows pins the models this deployment actually serves, so the
// guard still works when the account catalogue is cold (the Go gateway loads
// account models lazily, and a fresh process has an empty catalogue until the
// first refresh). Exact ids come first; the base name is a fallback.
var knownContextWindows = map[string]int{
	"deepseek-v4.1-flash-1017":    1_048_576,
	"deepseek-v4.1-flash":         1_000_000,
	"glm-5.4":                     128_000,
	"glm-5.3":                     128_000,
	"glm-5.3-flash":               128_000,
	"glm-5.2":                     128_000,
	"kimi-k3":                     256_000,
	"kimi-k3.1-pro":               256_000,
	"openpangu-2.0-flash":         128_000,
	"openpangu-2.0-pro":           128_000,
	"openpangu-2.1-pro":           131_072,
	"sn-deepseek-v4-1-flash-1214": 1_000_000,
	"sn-deepseek-v4-1-flash-1017": 1_000_000,
	"sn-qwen4-max":                262_144,
	"sn-sensenova-6-9-flash":      262_144,
	"sn-glm-5-3":                  128_000,
	"sn-kimi-k3-1-pro":            262_144,
	"sn-minimax-m4":               1_000_000,
}

// modelContextLimit resolves the context window for a model on an account.
//
// Order: exact id in the pinned table, then the account's own catalogue entry
// (first element of the [context_window, max_output] pair stored in
// model.json), then the base name (trailing -NNNN stripped), then the default.
func modelContextLimit(accountModels map[string][]int, model string) int {
	name := lowerTrim(model)
	if v, ok := knownContextWindows[name]; ok {
		return v
	}
	if accountModels != nil {
		if pair, ok := accountModels[name]; ok && len(pair) > 0 && pair[0] > 0 {
			return pair[0]
		}
	}
	// Trailing -NNNN variants (e.g. -1017) may share the base model's window.
	if base := stripTrailingDigits(name); base != name {
		if v, ok := knownContextWindows[base]; ok {
			return v
		}
		if accountModels != nil {
			if pair, ok := accountModels[base]; ok && len(pair) > 0 && pair[0] > 0 {
				return pair[0]
			}
		}
	}
	return defaultContextWindow
}

// estimatePromptTokens approximates the prompt size of a provider payload.
//
// Images are counted per image, not by their base64 length: an image is billed
// by pixels upstream, and charging encoded bytes at the text rate would
// overstate by two orders of magnitude. Everything else is charged at the
// calibrated bytes-per-token rate.
func estimatePromptTokens(payload providerObject) int {
	raw, err := guardMarshal(payload)
	if err != nil {
		return 0
	}
	imageBytes, imageCount := imagePayload(payload)
	textBytes := len(raw) - imageBytes
	if textBytes < 0 {
		textBytes = 0
	}
	return int(float64(textBytes)/promptBytesPerToken) + imageCount*tokensPerImage
}

// imagePayload returns the total encoded length of image payloads in the
// payload plus how many images there are. Recognises the shapes providerMessages
// produces: image_url objects, bare url strings, and Anthropic-style source.
func imagePayload(payload providerObject) (int, int) {
	var bytes int
	var count int
	var walk func(any)
	walk = func(v any) {
		switch t := v.(type) {
		case []any:
			for _, item := range t {
				walk(item)
			}
		case map[string]any:
			kind := chatString(t["type"])
			_, hasImageURL := t["image_url"]
			if kind == "image_url" || kind == "input_image" || kind == "image" || hasImageURL {
				count++
				bytes += imageBlobLen(t)
				// Charge the surviving keys as text so a caption next to the
				// image still counts; skip the payload-bearing keys themselves
				// to avoid walking the base64 again.
				for k, item := range t {
					if k == "image_url" || k == "url" || k == "source" || k == "data" {
						continue
					}
					walk(item)
				}
				return
			}
			for _, item := range t {
				walk(item)
			}
		}
	}
	walk(payload)
	return bytes, count
}

func imageBlobLen(part map[string]any) int {
	raw := part["image_url"]
	if raw == nil {
		raw = part["url"]
	}
	if raw == nil {
		raw = part["source"]
	}
	var blob string
	switch v := raw.(type) {
	case string:
		blob = v
	case map[string]any:
		if s, ok := v["url"].(string); ok {
			blob = s
		} else if s, ok := v["data"].(string); ok {
			blob = s
		} else if src, ok := v["source"].(map[string]any); ok {
			if s, ok := src["data"].(string); ok {
				blob = s
			}
		}
	}
	if blob == "" {
		if s, ok := part["data"].(string); ok {
			blob = s
		}
	}
	return len(blob)
}

// fitContextWindow shrinks the output reservation so prompt + output fits the
// model's context window. Explicit client max_tokens is honoured as an upper
// bound - this only ever shrinks, never grows.
//
// Returns an error message (client-facing) when even minOutputReserve cannot
// fit; the caller turns it into a 400.
type contextWindowError string

func (e contextWindowError) Error() string { return string(e) }

func fitContextWindow(payload providerObject, model string, accountModels map[string][]int) string {
	context := modelContextLimit(accountModels, model)
	if context <= 0 {
		return ""
	}
	promptTokens := estimatePromptTokens(payload)
	if promptTokens <= 0 {
		return ""
	}
	key := ""
	if payload["max_tokens"] != nil {
		key = "max_tokens"
	} else if payload["max_completion_tokens"] != nil {
		key = "max_completion_tokens"
	}
	reserve := defaultOutputReserve
	if key != "" {
		if n, ok := payload[key].(float64); ok && n > 0 {
			reserve = int(n)
		} else if n, ok := payload[key].(int); ok && n > 0 {
			reserve = int(n)
		}
	}
	if reserve <= 0 {
		reserve = defaultOutputReserve
	}
	available := context - promptTokens
	if available >= reserve {
		return ""
	}
	if available < minOutputReserve {
		return fmt.Sprintf(
			"对话上下文超出模型上限：估算 prompt 约 %d tokens，模型上下文窗口 %d tokens，"+
				"放不下最小输出预留 %d tokens。请压缩对话历史后重试（新建会话或使用 /compact）。",
			promptTokens, context, minOutputReserve)
	}
	if key == "" {
		key = "max_tokens"
	}
	payload[key] = float64(available)
	return ""
}

// defaultOutputReserve is used when the client sent no max_tokens. Matches the
// 65,536 the Python gateway defaulted to for CodeArts.
const defaultOutputReserve = 65_536

// lowerTrim lowercases and trims a model name for table lookups.
func lowerTrim(s string) string {
	out := make([]rune, 0, len(s))
	start := true
	for _, r := range s {
		if start && (r == ' ' || r == '\t' || r == '\n' || r == '\r') {
			continue
		}
		start = false
		if r >= 'A' && r <= 'Z' {
			r += 'a' - 'A'
		}
		out = append(out, r)
	}
	// trim trailing whitespace
	for len(out) > 0 {
		last := out[len(out)-1]
		if last != ' ' && last != '\t' && last != '\n' && last != '\r' {
			break
		}
		out = out[:len(out)-1]
	}
	return string(out)
}

// stripTrailingDigits removes a trailing "-<digits>" suffix ("-1017"), used to
// fall back to the base model's window. Returns the input unchanged when there
// is no such suffix.
func stripTrailingDigits(name string) string {
	i := len(name)
	for i > 0 && name[i-1] >= '0' && name[i-1] <= '9' {
		i--
	}
	if i == len(name) || i == 0 || name[i-1] != '-' {
		return name
	}
	base := name[:i-1]
	if base == "" { // "-1017" has no model name before the dash
		return name
	}
	return base
}

// compactJSON is a small helper for size probes in tests.
func compactJSON(v any) int {
	raw, err := json.Marshal(v)
	if err != nil {
		return 0
	}
	return len(raw)
}

// guardMarshal encodes without HTML escaping so the byte count matches the
// wire body (Go's default would expand <, > and & and overstate the size).
// Self-contained so this guard does not depend on the trim module.
func guardMarshal(payload providerObject) ([]byte, error) {
	var buf guardBuffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(payload); err != nil {
		return nil, err
	}
	raw := buf.b
	if n := len(raw); n > 0 && raw[n-1] == '\n' {
		raw = raw[:n-1]
	}
	return raw, nil
}

type guardBuffer struct{ b []byte }

func (g *guardBuffer) Write(p []byte) (int, error) {
	g.b = append(g.b, p...)
	return len(p), nil
}
