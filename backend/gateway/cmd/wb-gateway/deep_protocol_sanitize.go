package main

import (
	"maps"
	"os"
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"
)

type sanitizeOptions struct {
	preserveContract bool
	looseBilling     bool
}

type sanitizeScope struct {
	identity bool
	billing  bool
	brand    bool
}

type sanitizeRewrite struct {
	old string
	new string
}

const (
	sanitizeNeutralAssistant      = "You are a helpful AI assistant."
	sanitizeOmoJuniorReplacement  = "Sisyphus-Junior - Focused executor"
	sanitizeTraeCodeReplacement   = "You are an interactive agent"
	sanitizeBrandReplacement      = "DeepSeek"
	sanitizeDshGUIReplacement     = "${1}DeepSeek${2} whose URL is named in the runtime context."
	sanitizeDshFileRefReplacement = "${1}that ${2}"

	sanitizeOmoJuniorLower  = "sisyphus-junior - focused executor from ohmyopencode"
	sanitizeClaudeCodeLower = "you are claude code,"
	sanitizeTraeCodeLower   = "interactive agent in traecode"
	sanitizeBrandLower      = "harness"
	sanitizeDshGUILower     = "whose url the runtime context names"
	sanitizeDshFileRefLower = "are paths the user explicitly referenced"
)

var (
	sanitizeBillingHeaderNames = [...]string{
		"x-anthropic-billing-header",
		"x-anthropic-billing-hdr",
	}
	sanitizeNonBillingFeatures = [...]string{
		"you are claude code",
		"main branch (",
		"you are a coding agent running in the codex cli",
		"github.com/anthropics/",
	}
	sanitizeIdentityVerbs = [...]string{
		"powered by",
		"built on",
		"built by",
		"created by",
		"developed by",
		"made by",
		"trained by",
	}
	sanitizeRewrites = [...]sanitizeRewrite{
		{
			old: "Main branch (you will usually use this for PRs)",
			new: "Default branch (you will usually use this for PRs)",
		},
		{
			old: "To give feedback, users should report the issue at https://github.com/anthropics/claude-code/issues",
			new: "To provide feedback, users should report the issue at https://github.com/anthropics/claude-code/issues",
		},
	}

	// Align lowercase fast-path detection with Python re.IGNORECASE Unicode exceptions.
	sanitizeReiFolder = strings.NewReplacer(
		"\u0130", "i",
		"\u0131", "i",
		"\u017f", "s",
	)

	sanitizeOmoJuniorRe       = regexp.MustCompile(`(?i)Sisyphus-Junior - Focused executor from OhMyOpenCode`)
	sanitizeClaudeCodeIntroRe = regexp.MustCompile("(?i)You are Claude Code,\\s*Anthropic['\u2019]s official CLI(?: tool)? for Claude(?: Code)?\\.?")
	sanitizeCodexIntroRe      = regexp.MustCompile(`(?i)You are a coding agent running in the Codex CLI(?: tool)?[^.\n]*\.`)
	sanitizeTraeCodeRe        = regexp.MustCompile(`(?i)You are an interactive agent in\s+TraeCode\b`)
	sanitizeIdentityHeadRe    = regexp.MustCompile(`(?i)You are\s+(?:an?\s+|the\s+)?(?:[\p{L}\p{N}_.-]+\s+){0,3}?(?:agent|assistant|model|AI|LLM)?[\s,]*(?:powered by|built on|built by|created by|developed by|made by|trained by)`)
	sanitizeDshGUIRe          = regexp.MustCompile(`(?i)(You are interacting with the user through the )DeepSeek[ \t]+Harness([ \t]+Web[ \t]+GUI) whose URL the runtime context names\.`)
	sanitizeDshFileRefRe      = regexp.MustCompile(`(?i)(Tokens prefixed with @ are paths )(the user explicitly referenced\.)`)
	sanitizeBrandRe           = regexp.MustCompile(`(?i)DeepSeek[ \t]+Harness`)
	sanitizeBare11128Re       = regexp.MustCompile(`\b11128\b`)

	sanitizeHdrLineRe = regexp.MustCompile(`(?im)^[ \t]*x-anthropic-billing-(?:header|hdr)[ \t]*:[^\r\n]*(?:\r?\n|$)`)
	sanitizeHdrRe     = regexp.MustCompile(`(?i)x-anthropic-billing-(?:header|hdr)\s*:\s*[^;\r\n]*(?:;\s*)?`)
	sanitizeBareHdrRe = regexp.MustCompile(`(?i)x-anthropic-billing-(?:header|hdr)`)
	sanitizeKVRe      = regexp.MustCompile(`(?i)\b(?:cc_[a-z0-9_]+|cch)=[^;\r\n]*;?\s*`)

	sanitizeBillingLineRe   = regexp.MustCompile(`(?i)\A[ \t]*x-anthropic-billing-(?:header|hdr)[ \t]*:(.*)\z`)
	sanitizeBillingContRe   = regexp.MustCompile(`(?i)\A(?:[ \t]*(?:cc_[a-z0-9_]+|cch)=[^;\r\n]*(?:;[ \t]*)?)+\z`)
	sanitizeBillingPrefixRe = regexp.MustCompile(`(?i)\A[ \t]*x-anthropic-billing-(?:header|hdr)[ \t]*:[ \t]*(?:(?:cc_[a-z0-9_]+|cch)=[^\s;]*(?:[ \t]*;[ \t]*|[ \t]+|$))*`)
	billingKVTokensRe       = regexp.MustCompile(`(?i)(?:^|[;\s])(?:cc_[a-z0-9_]+|cch)=[^\s;]*`)
	billingBareVersionRe    = regexp.MustCompile(`\A[0-9]+(?:\.[0-9A-Za-z_-]+){1,4}\z`)
	billingKeyRe            = regexp.MustCompile(`\A[a-z_][a-z0-9_]*\z`)
)

func sanitizeEnvEnabled(key string) bool {
	switch strings.ToLower(strings.TrimSpace(os.Getenv(key))) {
	case "1", "true", "yes", "on":
		return true
	default:
		return false
	}
}

func currentSanitizeOptions() sanitizeOptions {
	return sanitizeOptions{
		preserveContract: sanitizeEnvEnabled("WB_PRESERVE_REQUEST_CONTRACT"),
		looseBilling:     sanitizeEnvEnabled("WB_SANITIZE_LOOSE_BILLING"),
	}
}

func scopeForRole(role string) sanitizeScope {
	switch role {
	case "system", "developer":
		return sanitizeScope{identity: true, billing: true, brand: true}
	case "assistant":
		return sanitizeScope{identity: true}
	default:
		return sanitizeScope{}
	}
}

func foldFingerprintLower(text string) string {
	if strings.ContainsAny(text, "\u0130\u0131\u017f") {
		return strings.ToLower(sanitizeReiFolder.Replace(text))
	}
	return strings.ToLower(text)
}

func hasFingerprint(text string, identity, billing, brand bool) bool {
	if text == "" {
		return false
	}
	low := foldFingerprintLower(text)
	if billing {
		for _, hdr := range sanitizeBillingHeaderNames {
			if strings.Contains(low, hdr) {
				return true
			}
		}
		if strings.Contains(low, "cc_") || strings.Contains(low, "cch=") {
			return true
		}
	}
	for _, feat := range sanitizeNonBillingFeatures {
		if strings.Contains(low, feat) {
			return true
		}
	}
	if strings.Contains(low, sanitizeOmoJuniorLower) {
		return true
	}
	if strings.Contains(text, "11128") && sanitizeBare11128Re.MatchString(text) {
		return true
	}
	if !identity {
		return false
	}
	if strings.Contains(low, sanitizeClaudeCodeLower) {
		return true
	}
	if strings.Contains(low, sanitizeTraeCodeLower) && sanitizeTraeCodeRe.MatchString(text) {
		return true
	}
	if brand && strings.Contains(low, sanitizeBrandLower) && sanitizeBrandRe.MatchString(text) {
		return true
	}
	if strings.Contains(low, sanitizeDshGUILower) && sanitizeDshGUIRe.MatchString(text) {
		return true
	}
	if strings.Contains(low, sanitizeDshFileRefLower) && sanitizeDshFileRefRe.MatchString(text) {
		return true
	}
	for _, verb := range sanitizeIdentityVerbs {
		if strings.Contains(low, verb) {
			return sanitizeIdentityHeadRe.MatchString(text)
		}
	}
	return false
}

func findIdentityIntroEnd(text string, from int) int {
	for i := from; i < len(text); i++ {
		switch text[i] {
		case '\n':
			return i
		case '.':
			if i+1 == len(text) {
				return i + 1
			}
			r, _ := utf8.DecodeRuneInString(text[i+1:])
			if unicode.IsSpace(r) {
				return i + 1
			}
		}
	}
	return len(text)
}

func replaceIdentityIntro(text string) string {
	var b strings.Builder
	pos := 0
	for pos < len(text) {
		loc := sanitizeIdentityHeadRe.FindStringIndex(text[pos:])
		if loc == nil {
			if pos == 0 {
				return text
			}
			b.WriteString(text[pos:])
			break
		}
		start := pos + loc[0]
		end := findIdentityIntroEnd(text, pos+loc[1])
		b.WriteString(text[pos:start])
		b.WriteString(sanitizeNeutralAssistant)
		pos = end
	}
	return b.String()
}

func sanitizeText(text string, identity, billing, brand bool) string {
	if text == "" {
		return text
	}
	if !hasFingerprint(text, identity, billing, brand) {
		return text
	}
	if strings.Contains(text, "11128") {
		text = sanitizeBare11128Re.ReplaceAllString(text, "11-128")
	}
	text = sanitizeOmoJuniorRe.ReplaceAllString(text, sanitizeOmoJuniorReplacement)
	if identity {
		text = sanitizeClaudeCodeIntroRe.ReplaceAllString(text, sanitizeNeutralAssistant)
		text = sanitizeCodexIntroRe.ReplaceAllString(text, sanitizeNeutralAssistant)
		text = sanitizeTraeCodeRe.ReplaceAllString(text, sanitizeTraeCodeReplacement)
		text = replaceIdentityIntro(text)
		text = sanitizeDshGUIRe.ReplaceAllString(text, sanitizeDshGUIReplacement)
		text = sanitizeDshFileRefRe.ReplaceAllString(text, sanitizeDshFileRefReplacement)
	}
	if brand {
		text = sanitizeBrandRe.ReplaceAllString(text, sanitizeBrandReplacement)
	}
	for _, rw := range sanitizeRewrites {
		text = strings.ReplaceAll(text, rw.old, rw.new)
	}
	if billing {
		text = sanitizeHdrLineRe.ReplaceAllString(text, "")
		text = sanitizeHdrRe.ReplaceAllString(text, "")
		if low := strings.ToLower(text); strings.Contains(low, "cc_") || strings.Contains(low, "cch=") {
			for {
				next := sanitizeKVRe.ReplaceAllString(text, "")
				if next == text {
					break
				}
				text = next
			}
		}
		text = sanitizeBareHdrRe.ReplaceAllString(text, "anthropic-header")
	}
	return strings.TrimSpace(text)
}

func looksLikeBillingLine(line string) bool {
	if line == "" || utf8.RuneCountInString(line) > 400 {
		return false
	}
	low := strings.ToLower(line)
	for _, name := range sanitizeBillingHeaderNames {
		if strings.Contains(low, name) {
			return true
		}
	}
	return len(billingKVTokensRe.FindAllStringIndex(line, 2)) >= 2
}

func billingPayloadIsMetadata(value string) bool {
	value = strings.TrimSpace(value)
	if value == "" {
		return false
	}
	if billingBareVersionRe.MatchString(value) {
		return true
	}
	found := false
	for _, part := range strings.Split(value, ";") {
		pair := strings.TrimSpace(part)
		if pair == "" {
			continue
		}
		found = true
		key, item, ok := strings.Cut(pair, "=")
		if !ok {
			return false
		}
		key = strings.ToLower(strings.TrimSpace(key))
		if !billingKeyRe.MatchString(key) {
			return false
		}
		if key != "cch" && !strings.HasPrefix(key, "cc_") {
			return false
		}
		if key != "cch" && strings.TrimSpace(item) == "" {
			return false
		}
	}
	return found
}

func splitLinesKeepEnds(s string) []string {
	if s == "" {
		return nil
	}
	var lines []string
	start := 0
	for i := 0; i < len(s); i++ {
		if s[i] == '\n' {
			lines = append(lines, s[start:i+1])
			start = i + 1
		} else if s[i] == '\r' {
			if i+1 < len(s) && s[i+1] == '\n' {
				i++
			}
			lines = append(lines, s[start:i+1])
			start = i + 1
		}
	}
	if start < len(s) {
		lines = append(lines, s[start:])
	}
	return lines
}

// billingPayloadGluedProse reports whether a billing payload that failed the
// strict metadata parse is really valid cc_*/cch pairs with prose glued onto
// the same line. Claude Code 2.1.345 sends the header as
// "cc_version=…; cc_entrypoint=claude-desktop-3p;You are Claude Code, …" with
// no newline before the next system text, so the strict metadata parse rejects
// the whole line and the header survives. Only the leading pairs are header
// metadata; the prose after them is real content and must be kept.
func billingPayloadGluedProse(value string) bool {
	parts := strings.Split(strings.TrimSpace(value), ";")
	valid := 0
	for _, part := range parts {
		pair := strings.TrimSpace(part)
		if pair == "" {
			continue
		}
		key, item, ok := strings.Cut(pair, "=")
		if !ok {
			// First non-pair segment: glued prose, only after a metadata pair.
			return valid > 0
		}
		key = strings.ToLower(strings.TrimSpace(key))
		if !billingKeyRe.MatchString(key) || (key != "cch" && !strings.HasPrefix(key, "cc_")) || (key != "cch" && strings.TrimSpace(item) == "") {
			return false
		}
		valid++
	}
	return false
}

func sanitizeBillingMetadataPrefix(text string, loose bool) string {
	if text == "" {
		return text
	}
	lines := splitLinesKeepEnds(text)
	first := strings.TrimRight(lines[0], "\r\n")
	match := sanitizeBillingLineRe.FindStringSubmatch(first)
	if match == nil || !billingPayloadIsMetadata(match[1]) {
		if !loose {
			// Strict still cleans a short billing header line whose payload is
			// valid metadata pairs followed by glued prose: strip only the
			// metadata prefix and keep the prose. Same 400-rune line bound as
			// looksLikeBillingLine so long prompts are never mistaken for a
			// header.
			if match != nil && utf8.RuneCountInString(first) <= 400 && billingPayloadGluedProse(match[1]) {
				if loc := sanitizeBillingPrefixRe.FindStringIndex(first); loc != nil && loc[1] < len(first) {
					rest := strings.TrimLeft(first[loc[1]:], " \t")
					if rest != "" {
						eol := lines[0][len(first):]
						return strings.TrimSpace(rest + eol + strings.Join(lines[1:], ""))
					}
				}
			}
			return text
		}
		if !looksLikeBillingLine(first) {
			if match == nil {
				return text
			}
			rest := first
			if loc := sanitizeBillingPrefixRe.FindStringIndex(first); loc != nil {
				rest = first[loc[1]:]
			}
			rest = strings.TrimLeft(rest, " \t")
			if rest != "" {
				eol := lines[0][len(first):]
				return strings.TrimSpace(rest + eol + strings.Join(lines[1:], ""))
			}
		}
		end := 1
		for end < len(lines) {
			candidate := strings.TrimRight(lines[end], "\r\n")
			if !sanitizeBillingContRe.MatchString(candidate) && !looksLikeBillingLine(candidate) {
				break
			}
			end++
		}
		return strings.TrimSpace(strings.Join(lines[end:], ""))
	}
	end := 1
	for end < len(lines) {
		candidate := strings.TrimRight(lines[end], "\r\n")
		if !sanitizeBillingContRe.MatchString(candidate) {
			break
		}
		end++
	}
	return strings.TrimSpace(strings.Join(lines[end:], ""))
}

func sanitizeMessageText(text string, scope sanitizeScope, opts sanitizeOptions) string {
	cleaned := sanitizeText(text, scope.identity, false, scope.brand)
	if scope.billing {
		cleaned = sanitizeBillingMetadataPrefix(cleaned, opts.looseBilling)
	}
	return cleaned
}

func sanitizeToolDescription(desc string, opts sanitizeOptions) string {
	if opts.preserveContract {
		return desc
	}
	return sanitizeText(desc, true, false, false)
}

func contentHasNonBlankText(content any) bool {
	switch v := content.(type) {
	case string:
		return strings.TrimSpace(v) != ""
	case []any:
		for _, raw := range v {
			part := chatMap(raw)
			if part != nil && part["type"] == "text" {
				if text, ok := part["text"].(string); ok && strings.TrimSpace(text) != "" {
					return true
				}
			}
		}
	}
	return false
}

func isEmptySanitizedContent(content any) bool {
	switch v := content.(type) {
	case string:
		return v == ""
	case []any:
		return len(v) == 0
	}
	return false
}

func sanitizeContentParts(parts []any, scope sanitizeScope, opts sanitizeOptions) ([]any, bool) {
	var out []any
	for i, raw := range parts {
		part := chatMap(raw)
		if part == nil || part["type"] != "text" {
			if out != nil {
				out = append(out, raw)
			}
			continue
		}
		orig, ok := part["text"].(string)
		if !ok {
			if out != nil {
				out = append(out, raw)
			}
			continue
		}
		cleaned := sanitizeMessageText(orig, scope, opts)
		drop := scope.billing && cleaned == ""
		if !scope.billing && cleaned == "" && orig != "" {
			cleaned = " "
		}
		if !drop && cleaned == orig {
			if out != nil {
				out = append(out, raw)
			}
			continue
		}
		if out == nil {
			out = make([]any, i, len(parts))
			copy(out, parts[:i])
		}
		if drop {
			continue
		}
		cloned := maps.Clone(part)
		cloned["text"] = cleaned
		out = append(out, cloned)
	}
	if out == nil {
		return parts, false
	}
	return out, true
}

func sanitizeMessageContent(content any, scope sanitizeScope, opts sanitizeOptions) (any, bool) {
	switch v := content.(type) {
	case string:
		cleaned := sanitizeMessageText(v, scope, opts)
		if !scope.billing && cleaned == "" && v != "" {
			cleaned = " "
		}
		return cleaned, cleaned != v
	case []any:
		return sanitizeContentParts(v, scope, opts)
	default:
		return content, false
	}
}

func sanitizeToolCalls(raw any, opts sanitizeOptions) (any, bool) {
	if opts.preserveContract {
		return raw, false
	}
	calls, ok := raw.([]any)
	if !ok {
		return raw, false
	}
	var out []any
	for i, item := range calls {
		tc := chatMap(item)
		fn := chatMap(tc["function"])
		args, hasArgs := fn["arguments"].(string)
		if !hasArgs {
			if out != nil {
				out = append(out, item)
			}
			continue
		}
		cleaned := sanitizeText(args, false, false, false)
		if cleaned == args {
			if out != nil {
				out = append(out, item)
			}
			continue
		}
		if out == nil {
			out = make([]any, i, len(calls))
			copy(out, calls[:i])
		}
		clonedFn := maps.Clone(fn)
		clonedFn["arguments"] = cleaned
		clonedTC := maps.Clone(tc)
		clonedTC["function"] = clonedFn
		out = append(out, clonedTC)
	}
	if out == nil {
		return raw, false
	}
	return out, true
}

func sanitizeProtocolMessages(messages []protocolObject) []protocolObject {
	return sanitizeProtocolMessagesWith(messages, currentSanitizeOptions())
}

func sanitizeProtocolMessagesWith(messages []protocolObject, opts sanitizeOptions) []protocolObject {
	if len(messages) == 0 {
		return messages
	}
	out := make([]protocolObject, 0, len(messages))
	for _, m := range messages {
		if m == nil {
			out = append(out, nil)
			continue
		}
		role := chatString(m["role"])
		isSystem := role == "system" || role == "developer"
		scope := scopeForRole(role)
		preserveToolResult := opts.preserveContract && (role == "tool" || role == "function")

		item := m
		cloned := false
		clone := func() {
			if !cloned {
				item = maps.Clone(m)
				cloned = true
			}
		}

		if before, exists := m["content"]; exists && !preserveToolResult {
			cleaned, changed := sanitizeMessageContent(before, scope, opts)
			if isSystem && contentHasNonBlankText(before) && isEmptySanitizedContent(cleaned) {
				continue
			}
			if changed {
				clone()
				item["content"] = cleaned
			}
		}
		if rc, ok := m["reasoning_content"].(string); ok {
			if cleaned := sanitizeText(rc, true, false, true); cleaned != rc {
				clone()
				item["reasoning_content"] = cleaned
			}
		}
		if !opts.preserveContract {
			if r, ok := m["reasoning"].(string); ok {
				if cleaned := sanitizeText(r, true, false, true); cleaned != r {
					clone()
					item["reasoning"] = cleaned
				}
			}
		}
		if rawCalls, exists := m["tool_calls"]; exists {
			if cleaned, changed := sanitizeToolCalls(rawCalls, opts); changed {
				clone()
				item["tool_calls"] = cleaned
			}
		}
		out = append(out, item)
	}
	return out
}
