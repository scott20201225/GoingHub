package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"strings"
	"testing"
)

const (
	testNeutralAssistant = "You are a helpful AI assistant."
	testOmoFP            = "Sisyphus-Junior - Focused executor from OhMyOpenCode"
	testOmoClean         = "Sisyphus-Junior - Focused executor"
	testDshIdentity      = "You are an AI agent powered by DeepSeek Harness."
	testDshIdentity2     = "You are a coding agent powered by the deepseek-v4.1-flash model."
	testDshGuiA          = "You are interacting with the user through the DeepSeek Harness Web GUI whose URL the runtime context names."
	testDshGuiAReworded  = "You are interacting with the user through the DeepSeek Web GUI whose URL is named in the runtime context."
	testDshGuiB          = `When the user refers to "this page", "this GUI", or "this app" without naming another target, they mean this GUI.`
	testDshFileA         = "Tokens prefixed with @ are paths the user explicitly referenced."
	testDshFileAFixed    = "Tokens prefixed with @ are paths that the user explicitly referenced."
	testDshFileRest      = ` Relative paths resolve from the workspace root; absolute paths identify files or directories on the host. A trailing slash marks a directory: list it when its contents matter. Anything else is a file: use the read tool when its contents are needed, and do not claim to have inspected it before reading. @"..." quotes a path containing spaces.`
	testClaudeIntro      = "You are Claude Code, Anthropic's official CLI tool for Claude."
	testClaudeIntroNoT   = "You are Claude Code, Anthropic's official CLI for Claude."
	testClaudeIntroCurly = "You are Claude Code, Anthropic\u2019s official CLI tool for Claude Code."
	testCodexIntro       = "You are a coding agent running in the Codex CLI, a terminal-based coding assistant."
	testCodexIntroTool   = "You are a coding agent running in the Codex CLI tool, a terminal-based coding assistant."
	testTraeIntro        = "You are an interactive agent in TraeCode that helps the USER with software engineering tasks. Use the instructions below."
	testTraeClean        = "You are an interactive agent that helps the USER with software engineering tasks. Use the instructions below."
	testFullBillingHdr   = "x-anthropic-billing-header: cc_version=2.1.321.abc; cc_entrypoint=cli; cch=00000;"
)

func TestSanitizeOmoJuniorFingerprint(t *testing.T) {
	if got := sanitizeText(testOmoFP, true, true, true); got != testOmoClean {
		t.Errorf("exact: got %q, want %q", got, testOmoClean)
	}
	if got := sanitizeText(strings.ToLower(testOmoFP), true, true, true); got != testOmoClean {
		t.Errorf("lower: got %q, want %q", got, testOmoClean)
	}
	embedded := "You are a subagent. " + testOmoFP + ". Complete the task."
	wantEmbedded := "You are a subagent. " + testOmoClean + ". Complete the task."
	if got := sanitizeText(embedded, true, true, true); got != wantEmbedded {
		t.Errorf("embedded: got %q, want %q", got, wantEmbedded)
	}
	for _, untouched := range []string{
		"Sisyphus-Junior alone",
		"from OhMyOpenCode alone",
		"Sisyphus master agent",
	} {
		if got := sanitizeText(untouched, true, true, true); got != untouched {
			t.Errorf("partial %q modified to %q", untouched, got)
		}
	}

	argsJSON := `{"query":"` + testOmoFP + `"}`
	msgs := []protocolObject{
		{"role": "system", "content": "System: " + testOmoFP},
		{"role": "user", "content": "User: " + testOmoFP},
		{
			"role":    "assistant",
			"content": nil,
			"tool_calls": []any{
				protocolObject{
					"id":   "call_1",
					"type": "function",
					"function": protocolObject{
						"name":      "run",
						"arguments": argsJSON,
					},
				},
			},
		},
		{"role": "tool", "tool_call_id": "call_1", "content": "Tool output: " + testOmoFP},
	}
	out := sanitizeProtocolMessagesWith(msgs, sanitizeOptions{})
	for _, idx := range []int{0, 1, 3} {
		got := chatString(out[idx]["content"])
		if !strings.Contains(got, testOmoClean) || strings.Contains(got, "from OhMyOpenCode") {
			t.Errorf("msg[%d] content not sanitized: %q", idx, got)
		}
	}
	var parsed map[string]string
	gotArgs := chatString(chatMap(chatMap(chatList(out[2]["tool_calls"])[0])["function"])["arguments"])
	if err := json.Unmarshal([]byte(gotArgs), &parsed); err != nil || parsed["query"] != testOmoClean {
		t.Errorf("tool_calls arguments: err=%v parsed=%v", err, parsed)
	}
}

func TestSanitizeDshChannelFingerprint(t *testing.T) {
	for _, text := range []string{
		testDshIdentity,
		strings.ToUpper(testDshIdentity),
		strings.ToLower(testDshIdentity),
		testDshIdentity2,
		"You are an AI assistant built on DeepSeek.",
	} {
		if got := sanitizeText(text, true, true, true); got != testNeutralAssistant {
			t.Errorf("sanitizeText(%q) = %q, want %q", text, got, testNeutralAssistant)
		}
	}

	embedded := testDshIdentity + "\n\nYou are a coding agent."
	got := sanitizeText(embedded, true, true, true)
	if got != testNeutralAssistant+"\n\nYou are a coding agent." {
		t.Errorf("embedded: got %q", got)
	}
	if hasFingerprint(got, true, true, true) {
		t.Errorf("sanitized output still has fingerprint: %q", got)
	}

	once := sanitizeText(testDshIdentity, true, true, true)
	if twice := sanitizeText(once, true, true, true); twice != once {
		t.Errorf("not idempotent: %q vs %q", once, twice)
	}

	for _, safe := range []string{
		"You are an AI agent.",
		"You are free to use tools built by the user.",
	} {
		if hasFingerprint(safe, true, true, true) {
			t.Errorf("unexpected fingerprint hit for %q", safe)
		}
		if out := sanitizeText(safe, true, true, true); out != safe {
			t.Errorf("safe text changed: %q -> %q", safe, out)
		}
	}

	scoped := sanitizeProtocolMessagesWith([]protocolObject{
		{"role": "system", "content": testDshIdentity},
		{"role": "developer", "content": testDshIdentity2},
		{"role": "user", "content": testDshIdentity},
		{"role": "assistant", "content": testDshIdentity2},
		{"role": "tool", "content": testDshIdentity},
	}, sanitizeOptions{})
	wants := []string{testNeutralAssistant, testNeutralAssistant, testDshIdentity, testNeutralAssistant, testDshIdentity}
	for i, want := range wants {
		if got := chatString(scoped[i]["content"]); got != want {
			t.Errorf("role %q: got %q, want %q", scoped[i]["role"], got, want)
		}
	}
}

func TestSanitizeDshGuiAndBrand(t *testing.T) {
	gui := testDshGuiA + " " + testDshGuiB
	guiReworded := testDshGuiAReworded + " " + testDshGuiB

	out := sanitizeProtocolMessagesWith([]protocolObject{
		{"role": "system", "content": gui},
		{"role": "developer", "content": gui},
		{"role": "assistant", "content": gui},
		{"role": "user", "content": gui},
		{"role": "tool", "content": gui},
	}, sanitizeOptions{})
	for i := 0; i < 3; i++ {
		if got := chatString(out[i]["content"]); got != guiReworded {
			t.Errorf("role %q: got %q, want %q", out[i]["role"], got, guiReworded)
		}
	}
	if chatString(out[3]["content"]) != gui || chatString(out[4]["content"]) != gui {
		t.Errorf("user/tool GUI text modified: user=%q tool=%q", out[3]["content"], out[4]["content"])
	}

	for _, tc := range []struct{ in, want string }{
		{"DeepSeek Harness", "DeepSeek"},
		{"the DeepSeek Harness project", "the DeepSeek project"},
		{"You are interacting with the user through the DeepSeek Harness CLI.", "You are interacting with the user through the DeepSeek CLI."},
	} {
		if got := sanitizeText(tc.in, true, true, true); got != tc.want {
			t.Errorf("brand(%q) = %q, want %q", tc.in, got, tc.want)
		}
	}

	for _, path := range []string{
		"github.com/deepseek-ai/deepseek-harness/tree/main",
		"import deepseek_harness as dsh",
		"/opt/deepseek-harness/app",
	} {
		if got := sanitizeText(path, true, true, true); got != path {
			t.Errorf("identifier %q corrupted to %q", path, got)
		}
		asst := sanitizeProtocolMessagesWith([]protocolObject{{"role": "assistant", "content": path}}, sanitizeOptions{})
		if chatString(asst[0]["content"]) != path {
			t.Errorf("assistant identifier %q corrupted to %q", path, asst[0]["content"])
		}
	}

	lowerOut := sanitizeText(strings.ToLower(gui), true, true, true)
	wantLower := strings.ReplaceAll(
		strings.ReplaceAll(strings.ToLower(gui), "whose url the runtime context names", "whose URL is named in the runtime context"),
		"deepseek harness", "DeepSeek",
	)
	if lowerOut != wantLower {
		t.Errorf("lowercase GUI mismatch:\ngot:  %q\nwant: %q", lowerOut, wantLower)
	}
	if twice := sanitizeText(lowerOut, true, true, true); twice != lowerOut {
		t.Errorf("GUI rewrite not idempotent: %q vs %q", lowerOut, twice)
	}

	prose := "Please echo the exact phrase: DeepSeek Harness works great."
	bareOut := sanitizeProtocolMessagesWith([]protocolObject{
		{"role": "system", "content": prose},
		{"role": "assistant", "content": prose},
		{"role": "user", "content": prose},
		{"role": "tool", "content": prose},
	}, sanitizeOptions{})
	if chatString(bareOut[0]["content"]) != "Please echo the exact phrase: DeepSeek works great." {
		t.Errorf("system bare brand not reduced: %q", bareOut[0]["content"])
	}
	for i := 1; i <= 3; i++ {
		if chatString(bareOut[i]["content"]) != prose {
			t.Errorf("role %q bare brand modified: %q", bareOut[i]["role"], bareOut[i]["content"])
		}
	}
	if got := sanitizeToolDescription(prose, sanitizeOptions{}); got != prose {
		t.Errorf("bare brand in tool desc modified: %q", got)
	}
}

func TestSanitizeIdentityVerbVariants(t *testing.T) {
	if got := sanitizeText("You are Example Agent, built by Example Corp. Be direct.", true, true, true); got != testNeutralAssistant+" Be direct." {
		t.Errorf("built by: got %q", got)
	}
	for _, sentence := range []string{
		"You are a coding assistant created by Example Corp.",
		"You are an AI agent developed by Example Corp.",
		"You are a chat model made by Example Corp.",
		"You are an assistant trained by Example Corp.",
		"You are powered by the model named glm-5.3-flash.",
		"You are an AI agent powered by DeepSeek",
	} {
		if got := sanitizeText(sentence, true, true, true); got != testNeutralAssistant {
			t.Errorf("sentence %q -> %q", sentence, got)
		}
	}
	if got := sanitizeText("You are an AI agent powered by DeepSeek\nNext line.", true, true, true); got != testNeutralAssistant+"\nNext line." {
		t.Errorf("newline termination without period: got %q", got)
	}
	multi := "You are an AI agent powered by Foo. Also You are a model built by Bar. Done."
	wantMulti := testNeutralAssistant + " Also " + testNeutralAssistant + " Done."
	if got := sanitizeText(multi, true, true, true); got != wantMulti {
		t.Errorf("multiple identity matches:\ngot:  %q\nwant: %q", got, wantMulti)
	}
	for _, safe := range []string{
		"You are free to use tools built by the user.",
		"You are a coding agent pairing with the user inside their codebase.",
	} {
		if got := sanitizeText(safe, true, true, true); got != safe {
			t.Errorf("participle false positive: %q -> %q", safe, got)
		}
	}
}

func TestSanitizeDshFileReference(t *testing.T) {
	para := testDshFileA + testDshFileRest
	paraFixed := testDshFileAFixed + testDshFileRest

	if got := sanitizeText(para, true, true, true); got != paraFixed {
		t.Errorf("full paragraph:\ngot:  %q\nwant: %q", got, paraFixed)
	}
	if got := sanitizeText(paraFixed, true, true, true); got != paraFixed {
		t.Errorf("not idempotent: %q", got)
	}
	if hasFingerprint(paraFixed, true, true, true) {
		t.Errorf("fixed paragraph still triggers hasFingerprint")
	}
	if got := sanitizeText(testDshFileA, true, true, true); got != testDshFileAFixed {
		t.Errorf("sentence A alone: got %q", got)
	}
	if got := sanitizeText(strings.ToLower(para), true, true, true); got != strings.ToLower(paraFixed) {
		t.Errorf("case insensitive mismatch: %q", got)
	}
	embedded := "You are a coding agent.\n\n" + para + "\n\nMore rules follow."
	wantEmbedded := "You are a coding agent.\n\n" + paraFixed + "\n\nMore rules follow."
	if got := sanitizeText(embedded, true, true, true); got != wantEmbedded {
		t.Errorf("embedded mismatch: %q", got)
	}

	scoped := sanitizeProtocolMessagesWith([]protocolObject{
		{"role": "system", "content": para},
		{"role": "developer", "content": para},
		{"role": "assistant", "content": para},
		{"role": "user", "content": para},
		{"role": "tool", "content": para},
	}, sanitizeOptions{})
	for i := 0; i < 3; i++ {
		if chatString(scoped[i]["content"]) != paraFixed {
			t.Errorf("role %q not rewritten", scoped[i]["role"])
		}
	}
	if chatString(scoped[3]["content"]) != para || chatString(scoped[4]["content"]) != para {
		t.Errorf("user/tool file-ref touched")
	}

	for _, safe := range []string{
		"mail me at foo@bar.com",
		"npm i @deepseek-ai/dsh",
		`see C:\work\@cache for details`,
	} {
		if got := sanitizeText(safe, true, true, true); got != safe {
			t.Errorf("unrelated @ path modified: %q -> %q", safe, got)
		}
	}
}

func TestSanitizeCodexClaudeTraeAndLegacyRewrites(t *testing.T) {
	for _, intro := range []string{testCodexIntro, testCodexIntroTool} {
		if !hasFingerprint(intro, true, true, true) {
			t.Errorf("codex intro not detected: %q", intro)
		}
		out := sanitizeText(intro, true, true, true)
		if out != testNeutralAssistant || hasFingerprint(out, true, true, true) {
			t.Errorf("codex intro rewrite: %q", out)
		}
		if sanitizeText(out, true, true, true) != out {
			t.Errorf("codex intro not idempotent")
		}
	}
	codexEmbedded := testNeutralAssistant + " " + testCodexIntro + "\n\nYour capabilities:\n\n- Receive user prompts."
	if out := sanitizeText(codexEmbedded, true, true, true); hasFingerprint(out, true, true, true) || !strings.Contains(out, "Your capabilities:") {
		t.Errorf("codex embedded: %q", out)
	}

	for _, intro := range []string{
		testClaudeIntro,
		testClaudeIntroNoT,
		testClaudeIntroCurly,
		strings.ToLower(testClaudeIntro),
		strings.ToUpper(testClaudeIntro),
	} {
		if !hasFingerprint(intro, true, true, true) {
			t.Errorf("claude intro not detected: %q", intro)
		}
		out := sanitizeText(intro, true, true, true)
		if out != testNeutralAssistant || hasFingerprint(out, true, true, true) {
			t.Errorf("claude intro %q -> %q", intro, out)
		}
	}
	if out := sanitizeText("Before.\n"+testClaudeIntro+"\nAfter.", true, true, true); out != "Before.\n"+testNeutralAssistant+"\nAfter." {
		t.Errorf("claude embedded: %q", out)
	}
	for _, safe := range []string{"Claude Code is a CLI.", "Use Claude Code for this task."} {
		if out := sanitizeText(safe, true, true, true); out != safe {
			t.Errorf("claude safe mention modified: %q -> %q", safe, out)
		}
	}
	claudeScoped := sanitizeProtocolMessagesWith([]protocolObject{
		{"role": "system", "content": testClaudeIntro},
		{"role": "developer", "content": testClaudeIntro},
		{"role": "assistant", "content": testClaudeIntro},
		{"role": "user", "content": testClaudeIntro},
		{"role": "tool", "content": testClaudeIntro},
	}, sanitizeOptions{})
	for i := 0; i < 3; i++ {
		if chatString(claudeScoped[i]["content"]) != testNeutralAssistant {
			t.Errorf("claude role %q not neutralized", claudeScoped[i]["role"])
		}
	}
	if chatString(claudeScoped[3]["content"]) != testClaudeIntro || chatString(claudeScoped[4]["content"]) != testClaudeIntro {
		t.Errorf("claude user/tool modified")
	}

	if !hasFingerprint(testTraeIntro, true, true, true) {
		t.Errorf("trae intro not detected")
	}
	traeOut := sanitizeText(testTraeIntro, true, true, true)
	if traeOut != testTraeClean || hasFingerprint(traeOut, true, true, true) {
		t.Errorf("trae rewrite: %q", traeOut)
	}
	for _, text := range []string{strings.ToLower(testTraeIntro), strings.ToUpper(testTraeIntro)} {
		out := sanitizeText(text, true, true, true)
		if strings.Contains(strings.ToLower(out), "traecode") || !strings.Contains(strings.ToLower(out), "interactive agent that helps") {
			t.Errorf("trae case-insensitive: %q -> %q", text, out)
		}
	}
	for _, safe := range []string{
		"TraeCode",
		"You are an interactive agent in Trae IDE that helps.",
		"You are an interactive agent in Cursor that helps.",
	} {
		if out := sanitizeText(safe, true, true, true); out != safe {
			t.Errorf("trae safe %q -> %q", safe, out)
		}
	}

	mainBranch := "Main branch (you will usually use this for PRs): main"
	if got := sanitizeText(mainBranch, true, true, true); got != "Default branch (you will usually use this for PRs): main" {
		t.Errorf("main branch rewrite: %q", got)
	}
	feedback := "To give feedback, users should report the issue at https://github.com/anthropics/claude-code/issues"
	wantFeedback := "To provide feedback, users should report the issue at https://github.com/anthropics/claude-code/issues"
	if got := sanitizeText(feedback, true, true, true); got != wantFeedback {
		t.Errorf("feedback rewrite: %q", got)
	}
	for _, rw := range sanitizeRewrites {
		if rw.old == rw.new {
			t.Errorf("no-op rewrite: %q", rw.old)
		}
	}
}

func TestSanitizeAnthropicBillingUnscopedAndScoped(t *testing.T) {
	unscopedCases := []struct{ in, want string }{
		{"x-anthropic-billing-hdr: 1.0.0", ""},
		{"before x-anthropic-billing-hdr: 1.0.0; after", "before after"},
		{"X-ANTHROPIC-BILLING-HDR: abc;", ""},
		{"cc_system_prompt=1;", ""},
		{"prompt cc_temperature=0.7; tail", "prompt tail"},
		{"`x-anthropic-billing-hdr`", "`anthropic-header`"},
		{testFullBillingHdr, ""},
		{testFullBillingHdr + "\n" + testNeutralAssistant, testNeutralAssistant},
		{strings.ToUpper(testFullBillingHdr) + "\nKeep this.", "Keep this."},
		{"`x-anthropic-billing-header`", "`anthropic-header`"},
	}
	for _, tc := range unscopedCases {
		got := sanitizeText(tc.in, true, true, true)
		if got != tc.want {
			t.Errorf("unscoped sanitizeText(%q) = %q, want %q", tc.in, got, tc.want)
		}
		if hasFingerprint(got, true, true, true) {
			t.Errorf("unscoped result %q still has fingerprint", got)
		}
	}

	dropped := sanitizeProtocolMessagesWith([]protocolObject{
		{"role": "system", "content": testFullBillingHdr},
		{"role": "user", "content": "hi"},
	}, sanitizeOptions{})
	if len(dropped) != 1 || dropped[0]["role"] != "user" {
		t.Errorf("header-only system not dropped: %v", dropped)
	}

	userBody := "Example:\n" + testFullBillingHdr + "\nKeep this request unchanged."
	asstBody := testFullBillingHdr + "\nAssistant history body."
	toolBody := testFullBillingHdr + "\nTool result body."
	argsJSON := `{"header":"x-anthropic-billing-header: cc_version=2.1.321.abc;","keep":"tool argument {{literal}}"}`
	kept := sanitizeProtocolMessagesWith([]protocolObject{
		{"role": "user", "content": userBody},
		{
			"role":    "assistant",
			"content": asstBody,
			"tool_calls": []any{
				protocolObject{
					"id":   "call_1",
					"type": "function",
					"function": protocolObject{
						"name":      "read",
						"arguments": argsJSON,
					},
				},
			},
		},
		{"role": "tool", "tool_call_id": "call_1", "content": toolBody},
	}, sanitizeOptions{})
	if chatString(kept[0]["content"]) != userBody {
		t.Errorf("user billing metadata modified: %q", kept[0]["content"])
	}
	if chatString(kept[1]["content"]) != asstBody {
		t.Errorf("assistant billing metadata modified: %q", kept[1]["content"])
	}
	if got := chatString(chatMap(chatMap(chatList(kept[1]["tool_calls"])[0])["function"])["arguments"]); got != argsJSON {
		t.Errorf("tool_calls billing metadata modified: %q", got)
	}
	if chatString(kept[2]["content"]) != toolBody {
		t.Errorf("tool billing metadata modified: %q", kept[2]["content"])
	}

	prose := "Before the example.\n" + testFullBillingHdr + "\nAfter the example."
	fenced := "```text\n" + testFullBillingHdr + "\n```"
	bare := "Please explain x-anthropic-billing-header before using it."
	sameLine := "x-anthropic-billing-header: cc_version=2.1.321.abc; Keep this instruction."
	strictMsgs := sanitizeProtocolMessagesWith([]protocolObject{
		{"role": "system", "content": prose},
		{"role": "developer", "content": fenced},
		{"role": "system", "content": bare},
		{"role": "system", "content": sameLine},
	}, sanitizeOptions{})
	for i, want := range []string{prose, fenced, bare, "Keep this instruction."} {
		if got := chatString(strictMsgs[i]["content"]); got != want {
			t.Errorf("strict[%d]: got %q, want %q", i, got, want)
		}
	}

	input := []protocolObject{
		{"role": "system", "content": testFullBillingHdr + "\n" + testNeutralAssistant},
	}
	before, _ := json.Marshal(input)
	first := sanitizeProtocolMessagesWith(input, sanitizeOptions{})
	second := sanitizeProtocolMessagesWith(first, sanitizeOptions{})
	after, _ := json.Marshal(input)
	if !bytes.Equal(before, after) {
		t.Errorf("sanitizeProtocolMessagesWith mutated input")
	}
	if chatString(first[0]["content"]) != testNeutralAssistant || !reflect.DeepEqual(first, second) {
		t.Errorf("scoped cleanup not idempotent: first=%v second=%v", first, second)
	}

	blocks := sanitizeProtocolMessagesWith([]protocolObject{
		{
			"role": "system",
			"content": []any{
				protocolObject{"type": "text", "text": testFullBillingHdr},
				protocolObject{"type": "text", "text": testNeutralAssistant},
			},
		},
	}, sanitizeOptions{})
	gotParts := chatList(blocks[0]["content"])
	if len(gotParts) != 1 || chatString(chatMap(gotParts[0])["text"]) != testNeutralAssistant {
		t.Errorf("system text blocks: got %v", gotParts)
	}

	metaOnlyBlocks := sanitizeProtocolMessagesWith([]protocolObject{
		{
			"role": "system",
			"content": []any{
				protocolObject{"type": "text", "text": testFullBillingHdr},
			},
		},
	}, sanitizeOptions{})
	if len(metaOnlyBlocks) != 0 {
		t.Errorf("metadata-only block list should drop message, got %v", metaOnlyBlocks)
	}

	image := protocolObject{"type": "image_url", "image_url": protocolObject{"url": "data:image/png;base64,AA=="}}
	withImage := sanitizeProtocolMessagesWith([]protocolObject{
		{
			"role": "developer",
			"content": []any{
				protocolObject{"type": "text", "text": testFullBillingHdr},
				image,
			},
		},
	}, sanitizeOptions{})
	imgParts := chatList(withImage[0]["content"])
	if len(imgParts) != 1 || !reflect.DeepEqual(imgParts[0], image) {
		t.Errorf("non-text block lost: %v", imgParts)
	}
}

func TestSanitizeBillingMetadataPrefixLoose(t *testing.T) {
	const body = "You are Claude Code, Anthropic's official CLI for Claude.\nYou answer questions about the repository in the current directory."
	const cleanHdr = "x-anthropic-billing-header: cc_version=2.0.1; cch=deadbeef\n"

	for _, loose := range []bool{false, true} {
		if got := sanitizeBillingMetadataPrefix(cleanHdr+body+"\n", loose); got != body {
			t.Errorf("loose=%v well-formed: got %q", loose, got)
		}
		if got := sanitizeBillingMetadataPrefix("x-anthropic-billing-header: 2.0.1\r\n"+body, loose); got != body {
			t.Errorf("loose=%v bare version CRLF: got %q", loose, got)
		}
		cont := "x-anthropic-billing-header: cc_version=2.0.1\ncch=abc123\n" + body
		if got := sanitizeBillingMetadataPrefix(cont, loose); got != body {
			t.Errorf("loose=%v continuation: got %q", loose, got)
		}
		if got := sanitizeBillingMetadataPrefix(body, loose); got != body {
			t.Errorf("loose=%v clean text modified: %q", loose, got)
		}
		if got := sanitizeBillingMetadataPrefix("", loose); got != "" {
			t.Errorf("loose=%v empty string modified", loose)
		}
	}

	unknownKey := "x-anthropic-billing-header: cc_version=2.0.1; cch=abc; quota_hint=A\n" + body
	if sanitizeBillingMetadataPrefix(unknownKey, false) != unknownKey {
		t.Errorf("strict should keep unknown key")
	}
	if sanitizeBillingMetadataPrefix(unknownKey, true) != body {
		t.Errorf("loose should strip unknown key")
	}

	leadingProse := "x-anthropic-billing-header: v2 wei; cch=nope\n" + body
	if sanitizeBillingMetadataPrefix(leadingProse, false) != leadingProse {
		t.Errorf("strict should keep leading prose")
	}
	if sanitizeBillingMetadataPrefix(leadingProse, true) != body {
		t.Errorf("loose should strip leading prose")
	}

	contStop := "x-anthropic-billing-header: weird_shape\ncch=abc123\ncc_version=2.0.1; extra=x\n" + body
	if sanitizeBillingMetadataPrefix(contStop, false) != contStop {
		t.Errorf("strict should keep weird shape")
	}
	if got := sanitizeBillingMetadataPrefix(contStop, true); got != "cc_version=2.0.1; extra=x\n"+body {
		t.Errorf("loose continuation stop mismatch: %q", got)
	}

	hdrCase := "x-anthropic-billing-HDR: odd_payload here\n" + body
	if sanitizeBillingMetadataPrefix(hdrCase, false) != hdrCase || sanitizeBillingMetadataPrefix(hdrCase, true) != body {
		t.Errorf("case variant failed")
	}

	for _, keep := range []string{
		"Please explain how the billing header works.\n" + body,
		"Configuration note: cch=abc123 appears in logs.\n" + body,
		"Log table row: " + strings.Repeat("prose without pairs ", 40) + " cch=abc123; cc_version=2.0.1\n" + body,
	} {
		if got := sanitizeBillingMetadataPrefix(keep, true); got != keep {
			t.Errorf("loose overreached on %q -> %q", keep[:40], got[:40])
		}
	}

	longPrompt := strings.TrimSpace("You are a helpful AI assistant. Given the user's message, " + strings.Repeat("analyze the task carefully. ", 14))
	if len(longPrompt) <= 400 {
		t.Fatalf("expected longPrompt > 400 chars, got %d", len(longPrompt))
	}
	bareLong := "x-anthropic-billing-hdr: " + longPrompt + "\n" + body
	if sanitizeBillingMetadataPrefix(bareLong, false) != bareLong {
		t.Errorf("strict modified bare overlong header")
	}
	if got := sanitizeBillingMetadataPrefix(bareLong, true); got != longPrompt+"\n"+body {
		t.Errorf("loose bare overlong header mismatch: %q", got)
	}
	pairsLong := "x-anthropic-billing-header: cc_version=2.1.37.abc; cc_entrypoint=cli; cch=deadbeef; " + longPrompt + "\n" + body
	if sanitizeBillingMetadataPrefix(pairsLong, false) != pairsLong {
		t.Errorf("strict modified pairs overlong header")
	}
	if got := sanitizeBillingMetadataPrefix(pairsLong, true); got != longPrompt+"\n"+body {
		t.Errorf("loose pairs overlong header mismatch: %q", got)
	}

	var kvParts []string
	for i := 0; i < 40; i++ {
		kvParts = append(kvParts, fmt.Sprintf("cc_k%d=val%d;", i, i))
	}
	longKV := "x-anthropic-billing-header: " + strings.Join(kvParts, " ") + "\ncch=abc123\n" + body
	if got := sanitizeBillingMetadataPrefix(longKV, true); got != body {
		t.Errorf("overlong metadata-only should strip continuations, got %q", got)
	}

	twoKVProse := "Deploy notes: cch=abc; cc_version=2.0.1 in the request.\n" + body
	if sanitizeBillingMetadataPrefix(twoKVProse, false) != twoKVProse {
		t.Errorf("strict should keep two-kv prose")
	}
	if sanitizeBillingMetadataPrefix(twoKVProse, true) != body {
		t.Errorf("loose should strip two-kv prose")
	}
}

func TestSanitizeEnvFlagsAndUnicodeFastPath(t *testing.T) {
	for _, on := range []string{"1", "true", "YES", " On "} {
		t.Setenv("WB_PRESERVE_REQUEST_CONTRACT", on)
		t.Setenv("WB_SANITIZE_LOOSE_BILLING", on)
		opts := currentSanitizeOptions()
		if !opts.preserveContract || !opts.looseBilling {
			t.Errorf("expected enabled for %q, got %+v", on, opts)
		}
	}
	for _, off := range []string{"", "0", "false", "no", "off", "random"} {
		t.Setenv("WB_PRESERVE_REQUEST_CONTRACT", off)
		t.Setenv("WB_SANITIZE_LOOSE_BILLING", off)
		opts := currentSanitizeOptions()
		if opts.preserveContract || opts.looseBilling {
			t.Errorf("expected disabled for %q, got %+v", off, opts)
		}
	}

	for _, ws := range []string{" ", "  hello  ", "\n\t  plain text  \n"} {
		if got := sanitizeText(ws, true, true, true); got != ws {
			t.Errorf("unmatched whitespace modified: %q -> %q", ws, got)
		}
	}

	longS := strings.Replace(testOmoFP, "s", "\u017f", 1)
	if !hasFingerprint(longS, true, true, true) {
		t.Errorf("long-s not detected")
	}
	if got := sanitizeText(longS, true, true, true); got != testOmoClean {
		t.Errorf("long-s not sanitized: %q", got)
	}
	if !hasFingerprint(strings.Replace(testOmoFP, "i", "\u0130", 1), true, true, true) {
		t.Errorf("dotted I not detected")
	}
	if !hasFingerprint(strings.Replace(testOmoFP, "i", "\u0131", 1), true, true, true) {
		t.Errorf("dotless i not detected")
	}
	if hasFingerprint("plain \u017f \u0130 \u0131 text", true, true, true) {
		t.Errorf("plain unicode specials should not trigger fingerprint")
	}
}

func TestSanitizePreserveRequestContract(t *testing.T) {
	toolFingerprints := []string{
		"You are Claude Code, Anthropic's official CLI for Claude. Use this tool carefully.",
		"You are a coding agent running in the Codex CLI tool. Inspect the repository before editing.",
		"You are an AI agent, powered by DeepSeek Harness. Use the available tools.",
	}
	for _, desc := range toolFingerprints {
		clean := sanitizeToolDescription(desc, sanitizeOptions{preserveContract: false})
		if clean == desc || hasFingerprint(clean, true, false, false) {
			t.Errorf("tool description not cleaned: %q -> %q", desc, clean)
		}
		kept := sanitizeToolDescription(desc, sanitizeOptions{preserveContract: true})
		if kept != desc {
			t.Errorf("preserveContract should keep tool description exact: %q -> %q", desc, kept)
		}
	}

	argsJSON := `{"query":"` + testOmoFP + `"}`
	msgs := []protocolObject{
		{
			"role":              "assistant",
			"content":           testDshIdentity,
			"reasoning":         "legacy " + testOmoFP,
			"reasoning_content": "current " + testOmoFP,
			"tool_calls": []any{
				protocolObject{
					"id":   "call_1",
					"type": "function",
					"function": protocolObject{
						"name":      "lookup",
						"arguments": argsJSON,
					},
				},
			},
		},
		{"role": "tool", "tool_call_id": "call_1", "content": "result " + testOmoFP},
		{"role": "function", "name": "lookup", "content": "fn result " + testOmoFP},
	}

	preserved := sanitizeProtocolMessagesWith(msgs, sanitizeOptions{preserveContract: true})
	if chatString(preserved[0]["content"]) != testNeutralAssistant {
		t.Errorf("assistant content should still be sanitized: %q", preserved[0]["content"])
	}
	if chatString(preserved[0]["reasoning"]) != "legacy "+testOmoFP {
		t.Errorf("preserveContract should keep reasoning: %q", preserved[0]["reasoning"])
	}
	if chatString(preserved[0]["reasoning_content"]) != "current "+testOmoClean {
		t.Errorf("reasoning_content should still be sanitized: %q", preserved[0]["reasoning_content"])
	}
	gotArgs := chatString(chatMap(chatMap(chatList(preserved[0]["tool_calls"])[0])["function"])["arguments"])
	if gotArgs != argsJSON {
		t.Errorf("preserveContract should keep tool_calls arguments: %q", gotArgs)
	}
	if chatString(preserved[1]["content"]) != "result "+testOmoFP {
		t.Errorf("preserveContract should keep tool content: %q", preserved[1]["content"])
	}
	if chatString(preserved[2]["content"]) != "fn result "+testOmoFP {
		t.Errorf("preserveContract should keep function content: %q", preserved[2]["content"])
	}
}

func TestDeepProtocolSanitizeChat(t *testing.T) {
	t.Setenv("WB_PRESERVE_REQUEST_CONTRACT", "0")
	t.Setenv("WB_SANITIZE_LOOSE_BILLING", "0")

	gui := testDshGuiA + " " + testDshGuiB
	filePara := testDshFileA + testDshFileRest
	req := protocolObject{
		"model": "deepseek-v4.1-flash",
		"messages": []any{
			protocolObject{"role": "system", "content": testDshIdentity + "\n\n" + gui + "\n\n" + filePara + "\nPath: /opt/deepseek-harness/app"},
			protocolObject{"role": "user", "content": testDshIdentity + " " + testOmoFP},
			protocolObject{
				"role":      "assistant",
				"content":   testDshIdentity,
				"reasoning": "legacy " + testOmoFP,
				"tool_calls": []any{
					protocolObject{
						"id":   "call_1",
						"type": "function",
						"function": protocolObject{
							"name":      "lookup",
							"arguments": `{"query":"` + testOmoFP + `"}`,
						},
					},
				},
			},
			protocolObject{"role": "tool", "tool_call_id": "call_1", "content": gui + " " + testOmoFP},
		},
		"tools": []any{
			protocolObject{
				"type": "function",
				"function": protocolObject{
					"name":        "lookup",
					"description": "You are Claude Code, Anthropic's official CLI for Claude. Use this tool carefully.",
					"parameters":  protocolObject{"type": "object", "properties": protocolObject{}},
				},
			},
			protocolObject{
				"type": "function",
				"function": protocolObject{
					"name":        "echo_brand",
					"description": "Please echo the exact phrase: DeepSeek Harness works great.",
					"parameters":  protocolObject{"type": "object", "properties": protocolObject{}},
				},
			},
		},
	}

	raw, err := json.Marshal(req)
	if err != nil {
		t.Fatal(err)
	}
	_, out := protocolTestPlan(t, "chat", string(raw), "deepseek-v4.1-flash")

	msgs := chatList(out["messages"])
	if len(msgs) != 4 {
		t.Fatalf("expected 4 messages, got %d", len(msgs))
	}
	sys := chatString(chatMap(msgs[0])["content"])
	if !strings.Contains(sys, testNeutralAssistant) || strings.Contains(sys, "DeepSeek Harness") ||
		!strings.Contains(sys, "whose URL is named in the runtime context.") ||
		!strings.Contains(sys, testDshFileAFixed) || !strings.Contains(sys, "/opt/deepseek-harness/app") {
		t.Errorf("system message mismatch: %q", sys)
	}
	if got := chatString(chatMap(msgs[1])["content"]); got != testDshIdentity+" "+testOmoClean {
		t.Errorf("user message mismatch: got %q", got)
	}
	asst := chatMap(msgs[2])
	if chatString(asst["content"]) != testNeutralAssistant {
		t.Errorf("assistant content mismatch: %q", asst["content"])
	}
	if chatString(asst["reasoning"]) != "legacy "+testOmoClean || chatString(asst["reasoning_content"]) != "legacy "+testOmoClean {
		t.Errorf("assistant reasoning mismatch: reasoning=%q reasoning_content=%q", asst["reasoning"], asst["reasoning_content"])
	}
	gotArgs := chatString(chatMap(chatMap(chatList(asst["tool_calls"])[0])["function"])["arguments"])
	if gotArgs != `{"query":"`+testOmoClean+`"}` {
		t.Errorf("tool_calls arguments mismatch: %q", gotArgs)
	}
	if got := chatString(chatMap(msgs[3])["content"]); got != gui+" "+testOmoClean {
		t.Errorf("tool result mismatch: %q", got)
	}
	tools := chatList(out["tools"])
	if got := chatString(chatMap(chatMap(tools[0])["function"])["description"]); got != testNeutralAssistant+" Use this tool carefully." {
		t.Errorf("tool[0] desc mismatch: %q", got)
	}
	if got := chatString(chatMap(chatMap(tools[1])["function"])["description"]); got != "Please echo the exact phrase: DeepSeek Harness works great." {
		t.Errorf("tool[1] desc mismatch: %q", got)
	}

	_, err = deepProtocol("chat", protocolTestBody(t, `{"messages":[{"role":"system","content":"`+testFullBillingHdr+`"}]}`), "deepseek-v4.1-flash", "fixture")
	if !errors.Is(err, errProtocolInput) {
		t.Errorf("expected errProtocolInput when billing-only message leaves empty list, got %v", err)
	}
}

func TestDeepProtocolSanitizePreserveAndLooseEnv(t *testing.T) {
	const desc = "You are Claude Code, Anthropic's official CLI for Claude. Use this tool carefully."
	raw := `{"model":"deepseek-v4.1-flash","messages":[{"role":"user","content":"hello"}],"tools":[{"type":"function","function":{"name":"lookup","description":"` + desc + `","parameters":{"type":"object","properties":{}}}}]}`

	t.Setenv("WB_PRESERVE_REQUEST_CONTRACT", "1")
	_, out := protocolTestPlan(t, "chat", raw, "deepseek-v4.1-flash")
	gotDesc := chatString(chatMap(chatMap(chatList(out["tools"])[0])["function"])["description"])
	if gotDesc != desc {
		t.Errorf("WB_PRESERVE_REQUEST_CONTRACT=1 did not preserve tool description: %q", gotDesc)
	}

	t.Setenv("WB_PRESERVE_REQUEST_CONTRACT", "0")
	t.Setenv("WB_SANITIZE_LOOSE_BILLING", "1")
	looseReq := `{"model":"deepseek-v4.1-flash","messages":[{"role":"system","content":"x-anthropic-billing-header: cc_version=2.0.1; quota_hint=A\nKeep this."},{"role":"user","content":"hi"}]}`
	_, outLoose := protocolTestPlan(t, "chat", looseReq, "deepseek-v4.1-flash")
	msgs := chatList(outLoose["messages"])
	if got := chatString(chatMap(msgs[0])["content"]); got != "Keep this." {
		t.Errorf("WB_SANITIZE_LOOSE_BILLING=1 did not strip unknown billing header: %q", got)
	}
}

func TestDeepProtocolSanitizeResponses(t *testing.T) {
	t.Setenv("WB_PRESERVE_REQUEST_CONTRACT", "0")
	t.Setenv("WB_SANITIZE_LOOSE_BILLING", "0")

	raw := `{
		"model": "gpt-6-astra",
		"instructions": "You are a coding agent running in the Codex CLI, a terminal-based coding assistant.\n\nFollow rules.",
		"input": [
			{"role": "developer", "content": "You are an interactive agent in TraeCode that helps the USER."},
			{"role": "user", "content": "hello"}
		],
		"tools": [
			{
				"type": "custom",
				"name": "apply_patch",
				"description": "You are a coding agent running in the Codex CLI tool. Apply patches safely."
			}
		]
	}`

	p, out := protocolTestPlan(t, "responses", raw, "gpt-6-astra")
	msgs := chatList(out["messages"])
	if len(msgs) != 3 {
		t.Fatalf("expected 3 messages, got %d: %v", len(msgs), msgs)
	}
	if got := chatString(chatMap(msgs[0])["content"]); got != testNeutralAssistant+"\n\nFollow rules." {
		t.Errorf("responses instructions not neutralized: %q", got)
	}
	if got := chatString(chatMap(msgs[1])["content"]); got != "You are an interactive agent that helps the USER." {
		t.Errorf("responses developer TraeCode intro not neutralized: %q", got)
	}

	tools := chatList(out["tools"])
	desc := chatString(chatMap(chatMap(tools[0])["function"])["description"])
	if strings.Contains(desc, "Codex CLI") || !strings.Contains(desc, testNeutralAssistant+" Apply patches safely.") {
		t.Errorf("custom tool description not sanitized: %q", desc)
	}

	metaTools := chatList(chatMap(p.Plan["response_meta"])["tools"])
	metaDesc := chatString(chatMap(metaTools[0])["description"])
	if !strings.Contains(metaDesc, "Codex CLI tool") {
		t.Errorf("response_meta tool description was mutated: %q", metaDesc)
	}
}

func TestDeepProtocolSanitizeMessages(t *testing.T) {
	t.Setenv("WB_PRESERVE_REQUEST_CONTRACT", "0")
	t.Setenv("WB_SANITIZE_LOOSE_BILLING", "0")

	raw := `{
		"model": "deepseek-v4.1-flash",
		"system": [
			{"type": "text", "text": "` + testFullBillingHdr + `"},
			{"type": "text", "text": "` + testClaudeIntro + `"}
		],
		"messages": [{"role": "user", "content": "hi"}],
		"max_tokens": 128,
		"tools": [
			{
				"name": "bash",
				"description": "You are an AI agent, powered by DeepSeek Harness. Run shell commands.",
				"input_schema": {"type": "object", "properties": {}}
			}
		]
	}`

	_, out := protocolTestPlan(t, "messages", raw, "deepseek-v4.1-flash")
	msgs := chatList(out["messages"])
	if len(msgs) != 2 {
		t.Fatalf("expected 2 messages, got %d", len(msgs))
	}
	if got := chatString(chatMap(msgs[0])["content"]); got != testNeutralAssistant {
		t.Errorf("anthropic system not sanitized: %q", got)
	}
	tools := chatList(out["tools"])
	if got := chatString(chatMap(chatMap(tools[0])["function"])["description"]); got != testNeutralAssistant+" Run shell commands." {
		t.Errorf("anthropic tool description not sanitized: %q", got)
	}

	billingOnly := `{
		"model": "deepseek-v4.1-flash",
		"system": [{"type": "text", "text": "` + testFullBillingHdr + `"}],
		"messages": [{"role": "user", "content": "hi"}],
		"max_tokens": 128
	}`
	_, outOnly := protocolTestPlan(t, "messages", billingOnly, "deepseek-v4.1-flash")
	msgsOnly := chatList(outOnly["messages"])
	if len(msgsOnly) != 2 || chatString(chatMap(msgsOnly[0])["content"]) != "fixture" {
		t.Errorf("billing-only system should be dropped and fallback to systemPrompt: %v", msgsOnly)
	}
}

// Claude Code 2.1.345 sends the billing header with no newline before the next
// system text ("…cc_entrypoint=claude-desktop-3p;You are Claude Code, …"), so
// strict metadata parsing rejects the line and the header survives to 400 /
// 11128. Strict mode now strips the metadata prefix and keeps the prose.
func TestSanitizeBillingHeaderGluedProse(t *testing.T) {
	body := "You are an agent working with the user toward their goals, using your own judgment along the way."
	gluedIntro := "x-anthropic-billing-header: cc_version=2.1.345.647; cc_entrypoint=claude-desktop-3p;You are Claude Code, Anthropic's official CLI for Claude, running within the Claude Agent SDK."
	const gluedProse = "You are Claude Code, Anthropic's official CLI for Claude, running within the Claude Agent SDK."
	if got := sanitizeBillingMetadataPrefix(gluedIntro+"\n"+body, false); got != gluedProse+"\n"+body {
		t.Errorf("strict glued prefix strip mismatch: %q", got)
	}
	msgs := sanitizeProtocolMessagesWith([]protocolObject{
		{"role": "system", "content": gluedIntro + "\n" + body},
		{"role": "user", "content": "hi"},
	}, sanitizeOptions{})
	sys := chatString(msgs[0]["content"])
	if strings.Contains(strings.ToLower(sys), "x-anthropic-billing") || strings.Contains(strings.ToLower(sys), "you are claude code") {
		t.Errorf("glued fingerprint survived: %q", sys)
	}
	if !strings.HasPrefix(sys, testNeutralAssistant) || !strings.Contains(sys, body) {
		t.Errorf("glued prose lost: %q", sys)
	}
	// Unrecognised key=value payloads, leading prose and overlong lines stay
	// strict: only a short metadata prefix followed by non-pair prose is stripped.
	for _, keep := range []string{
		"x-anthropic-billing-header: cc_version=2.0.1; cch=abc; quota_hint=A\n" + body,
		"x-anthropic-billing-header: v2 wei; cch=nope\n" + body,
		"x-anthropic-billing-header: " + strings.Repeat("cc_k=val; ", 50) + "trailing prose\n" + body,
	} {
		if got := sanitizeBillingMetadataPrefix(keep, false); got != keep {
			t.Errorf("strict overreached on %q -> %q", keep[:48], got[:48])
		}
	}
	if got := sanitizeBillingMetadataPrefix(gluedIntro+"\n"+body, true); got != body {
		t.Errorf("loose glued line mismatch: %q", got)
	}
}
