package main

import (
	"encoding/json"
	"strings"
	"unicode/utf8"
)

func diskAliases(m diskFields) (map[string]string, bool) {
	var enabled bool
	aliases := make(map[string]string)
	if !m.read("model_aliases_enabled", &enabled) {
		return nil, false
	}
	raw := m["model_aliases"]
	if !enabled || raw == nil {
		return aliases, true
	}
	add := func(from, to string) bool {
		from = strings.ToLower(strings.TrimSpace(from))
		to = strings.TrimSpace(to)
		if from == "" || to == "" || strings.ContainsAny(from+to, "\r\n\x00") {
			return false
		}
		if from == strings.ToLower(to) {
			return true
		}
		if old, ok := aliases[from]; ok && old != to {
			return false
		}
		aliases[from] = to
		return true
	}
	if raw[0] == '{' {
		var pairs map[string]string
		if json.Unmarshal(raw, &pairs) != nil {
			return nil, false
		}
		for k, v := range pairs {
			if !add(k, v) {
				return nil, false
			}
		}
	} else {
		var rows []diskFields
		if !m.read("model_aliases", &rows) {
			return nil, false
		}
		for _, r := range rows {
			if !add(r.aliasField("from", "alias", "name"), r.aliasField("to", "target", "model")) {
				return nil, false
			}
		}
	}
	return aliases, true
}

func (m diskFields) aliasField(names ...string) string {
	for _, name := range names {
		var s string
		if !m.read(name, &s) {
			return ""
		}
		if s != "" {
			return s
		}
	}
	return ""
}

// wb_prompt.DEFAULT_PROMPT is selected only for custom/append without a source.
const diskBuiltinPrompt = `你是一名工程助手，幫助用戶完成軟件工程任務。

- 先理解代碼與上下文再動手，遵循既有模式與約定。
- 最小改動：只改必要部分，不做無關重構。
- 改動後要驗證：跑測試或構建確認結果，不假設「應該沒問題」。
- 對不確定的事保持誠實：說明不確定並給出驗證路徑，不編造。
- 跟隨用戶語言；簡潔直接，技術術語精確。
- 如實報告失敗與邊界，不掩蓋、不粉飾。
`

func diskPrompt(m diskFields) (string, bool, bool) {
	const fallback = "You are a helpful assistant."
	var cfg diskFields
	mode := "passthrough"
	var text, file string
	if !m.read("prompt", &cfg) || !cfg.read("mode", &mode) || !cfg.read("text", &text) || !cfg.read("file", &file) || len(text) > 64<<10 {
		return "", false, false
	}
	mode = strings.ToLower(strings.TrimSpace(mode))
	switch mode {
	case "passthrough":
		return fallback, false, true
	case "custom", "append":
	default:
		return "", false, false
	}
	if strings.TrimSpace(text) == "" {
		text = diskBuiltinPrompt
		if file = strings.TrimSpace(file); file != "" {
			// 与 Python apply_prompt_mode 一致：提示词文件不可读/非 UTF-8 时
			// fail-open 透传客户端原提示词（Prompt="" 时不注入也不删 system），
			// 不能返回 ok=false 拖垮整份 Go 策略导致全站 503。
			if strings.HasPrefix(strings.ReplaceAll(file, "\\", "/"), "//") {
				return "", false, true
			}
			raw, ok := localRead(file)
			if !ok || !utf8.Valid(raw) {
				return "", false, true
			}
			text = strings.NewReplacer("\r\n", "\n", "\r", "\n").Replace(string(raw))
		}
	}
	if text == "" {
		return fallback, false, true
	}
	return text, mode == "custom", true
}
