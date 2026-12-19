package main

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"sort"
	"strings"
	"time"
)

type responseObject = map[string]any

func responseID(prefix string) string {
	var id [16]byte
	if _, err := rand.Read(id[:]); err != nil {
		panic(err)
	}
	id[6] = id[6]&0x0f | 0x40
	id[8] = id[8]&0x3f | 0x80
	return prefix + hex.EncodeToString(id[:])
}

func responseString(v any) string { s, _ := v.(string); return s }

func responseUsage(u responseObject) responseObject {
	completion, _ := u["completion_tokens_details"].(responseObject)
	first := func(values ...any) float64 {
		for _, v := range values {
			if n, _ := v.(float64); n != 0 {
				return n
			}
		}
		return 0
	}
	return responseObject{
		"input_tokens":          first(u["prompt_tokens"]),
		"input_tokens_details":  responseObject{"cached_tokens": chatCachedTokens(u)},
		"output_tokens":         first(u["completion_tokens"]),
		"output_tokens_details": responseObject{"reasoning_tokens": first(completion["reasoning_tokens"])},
		"total_tokens":          first(u["total_tokens"]),
	}
}

func responseCustomInput(args string) string {
	var value any
	if json.Unmarshal([]byte(args), &value) != nil {
		return args
	}
	if obj, ok := value.(responseObject); ok {
		value = obj["input"]
		if value == nil {
			return args
		}
		if s, ok := value.(string); ok {
			return s
		}
		raw, _ := json.Marshal(value)
		return string(raw)
	}
	if s, ok := value.(string); ok {
		return s
	}
	return args
}

type responseTool struct {
	index                       int
	id, callID, name, namespace string
	args                        strings.Builder
	custom                      bool
}

func (t *responseTool) item(status string, args string) responseObject {
	item := responseObject{"id": t.id, "status": status, "call_id": t.callID, "name": t.name}
	if t.namespace != "" {
		item["namespace"] = t.namespace
	}
	if t.custom {
		item["type"] = "custom_tool_call"
		item["input"] = responseCustomInput(args)
	} else {
		item["type"] = "function_call"
		item["arguments"] = args
	}
	return item
}

type responseTranslator struct {
	stream                bool
	emit                  func([]byte) error
	err                   error
	seq                   int
	body, custom          responseObject
	names                 *protocolToolNames
	output                []responseObject
	tools                 map[float64]*responseTool
	text, reason          strings.Builder
	printed               printedCallFilter
	recovered             []map[string]any
	msgID, reasonID       string
	msgIndex, reasonIndex int
	finish                string
}

func (r *responseTranslator) frame(name string, data responseObject) ([]byte, error) {
	r.seq++
	data["type"] = name
	data["sequence_number"] = r.seq
	raw, err := json.Marshal(data)
	if err != nil {
		return nil, err
	}
	frame := append([]byte("event: "+name+"\ndata: "), raw...)
	return append(frame, '\n', '\n'), nil
}

// Keep the first write failure and stop the upstream reader at this chunk.
func (r *responseTranslator) send(name string, data responseObject) {
	if !r.stream || r.err != nil {
		return
	}
	frame, err := r.frame(name, data)
	if err == nil {
		err = r.emit(frame)
	}
	r.err = err
}

func (r *responseTranslator) add(item responseObject) int {
	// Wait for a real item so an early upstream failure remains retryable.
	if r.stream && r.seq == 0 {
		r.send("response.created", responseObject{"response": r.body})
		r.send("response.in_progress", responseObject{"response": r.body})
	}
	i := len(r.output)
	r.output = append(r.output, nil)
	r.send("response.output_item.added", responseObject{"output_index": i, "item": item})
	return i
}

func (r *responseTranslator) done(i int, item responseObject) {
	r.output[i] = item
	r.send("response.output_item.done", responseObject{"output_index": i, "item": item})
}

func (r *responseTranslator) reasonPart(suffix, key string, value any) {
	r.send("response.reasoning_summary_"+suffix, responseObject{"item_id": r.reasonID, "output_index": r.reasonIndex, "summary_index": 0, key: value})
}

func (r *responseTranslator) summary() responseObject {
	return responseObject{"type": "summary_text", "text": r.reason.String()}
}

func (r *responseTranslator) reasonItem(status string) responseObject {
	return responseObject{"type": "reasoning", "status": status, "id": r.reasonID, "summary": []responseObject{r.summary()}}
}

func (r *responseTranslator) closeReason() {
	if r.reasonIndex < 0 || r.output[r.reasonIndex] != nil {
		return
	}
	r.reasonPart("text.done", "text", r.reason.String())
	r.reasonPart("part.done", "part", r.summary())
	r.done(r.reasonIndex, r.reasonItem("completed"))
}

func (r *responseTranslator) messagePart(suffix, key string, value any) {
	r.send("response."+suffix, responseObject{"item_id": r.msgID, "output_index": r.msgIndex, "content_index": 0, key: value})
}

func (r *responseTranslator) textPart() responseObject {
	return responseObject{"type": "output_text", "annotations": []any{}, "text": r.text.String()}
}

func (r *responseTranslator) message(status string) responseObject {
	content := []responseObject{}
	if status == "completed" && r.text.Len() != 0 {
		content = append(content, r.textPart())
	}
	return responseObject{"type": "message", "status": status, "id": r.msgID, "role": "assistant", "content": content}
}

func (r *responseTranslator) openMessage() {
	r.closeReason()
	r.msgIndex = r.add(r.message("in_progress"))
	r.messagePart("content_part.added", "part", r.textPart())
}

func (r *responseTranslator) toolPart(t *responseTool, suffix, key, value string) {
	kind := "function_call_arguments"
	if t.custom {
		kind = "custom_tool_call_input"
	}
	r.send("response."+kind+"."+suffix, responseObject{"output_index": t.index, "item_id": t.id, "call_id": t.callID, key: value})
}

func (r *responseTranslator) tool(tc responseObject) {
	idx, ok := tc["index"].(float64)
	if !ok && !r.stream {
		idx = float64(len(r.tools))
	}
	fn, _ := tc["function"].(responseObject)
	name, args := responseString(fn["name"]), responseString(fn["arguments"])
	callID := responseString(tc["id"])
	t := r.tools[idx]
	if t == nil {
		if callID == "" {
			callID = responseID("call_")
		}
		t = &responseTool{callID: callID}
		r.tools[idx] = t
	} else if (!r.stream || t.id == "") && callID != "" {
		t.callID = callID
	}
	if !r.stream || t.name == "" {
		t.name += name
	}
	if r.stream && t.id == "" && t.name != "" {
		t.open(r)
		if t.args.Len() > 0 {
			r.toolPart(t, "delta", "delta", t.args.String())
		}
	}
	if args != "" {
		t.args.WriteString(args)
		if r.stream && t.id != "" {
			r.toolPart(t, "delta", "delta", args)
		}
	}
}

func (t *responseTool) open(r *responseTranslator) {
	wire, tool := r.names.resolve(t.name, "")
	t.name, t.namespace = tool.name, tool.namespace
	_, t.custom = r.custom[wire]
	prefix := "fc_"
	if t.custom {
		prefix = "ctc_"
	}
	t.id = responseID(prefix)
	t.index = r.add(t.item("in_progress", ""))
}

func (r *responseTranslator) appendText(piece string) error {
	r.text.WriteString(piece)
	if r.stream {
		r.messagePart("output_text.delta", "delta", piece)
	}
	return r.err
}

func (r *responseTranslator) rememberCall(call map[string]any) error {
	r.recovered = append(r.recovered, call)
	return nil
}

func (r *responseTranslator) consume(chunk responseObject) error {
	choices, _ := chunk["choices"].([]any)
	for _, v := range choices {
		choice, _ := v.(responseObject)
		delta, _ := choice["delta"].(responseObject)
		if piece := responseString(delta["reasoning_content"]); piece != "" {
			if r.reasonIndex < 0 {
				r.reasonIndex = r.add(r.reasonItem("in_progress"))
				r.reasonPart("part.added", "part", r.summary())
			}
			r.reason.WriteString(piece)
			if r.stream {
				r.reasonPart("text.delta", "delta", piece)
			}
		}
		calls, _ := delta["tool_calls"].([]any)
		for _, raw := range calls {
			if tc, ok := raw.(responseObject); ok {
				r.tool(tc)
			}
		}
		if fn, ok := delta["function_call"].(responseObject); ok && (responseString(fn["name"]) != "" || responseString(fn["arguments"]) != "") {
			// Legacy function_call may repeat its name on subsequent argument fragments
			// or send arguments-only continuation deltas.
			if t := r.tools[0]; t != nil && t.name != "" {
				fn = responseObject{"arguments": fn["arguments"]}
			}
			r.tool(responseObject{"index": float64(0), "function": fn})
		}
		if piece := responseString(delta["content"]); piece != "" {
			if r.stream && r.msgIndex < 0 {
				r.openMessage()
			}
			if !r.stream {
				r.text.WriteString(piece)
			} else if err := r.printed.feed(piece, r.appendText, r.rememberCall); err != nil {
				return err
			}
		}
		if finish := responseString(choice["finish_reason"]); finish != "" {
			r.finish = finish
		}
		if r.err != nil {
			return r.err
		}
	}
	return nil
}

// Streaming reserves output slots in arrival order. Nonstream Responses
// always place reasoning first, then sorted calls, then the assistant message.
func (r *responseTranslator) completeItems() {
	r.closeReason()
	if r.stream {
		if err := r.printed.flush(r.appendText); err != nil {
			return
		}
	} else if len(r.tools) == 0 {
		calls := chatTools{}
		clean := recoverPrintedCalls(r.text.String(), calls)
		if len(calls) > 0 {
			r.text.Reset()
			r.text.WriteString(clean)
			r.finish = "tool_calls"
			for _, v := range calls.ordered(r.finish) {
				r.recovered = append(r.recovered, chatMap(v))
			}
		}
	}
	if len(r.tools) == 0 {
		for idx, call := range r.recovered {
			call["index"] = float64(idx)
			r.tool(call)
		}
	}
	indices := make([]float64, 0, len(r.tools))
	for idx := range r.tools {
		indices = append(indices, idx)
	}
	sort.Float64s(indices)
	for _, idx := range indices {
		t := r.tools[idx]
		args := t.args.String()
		if t.name == "" || (r.finish == "length" && strings.TrimSpace(args) != "" && !json.Valid([]byte(args))) {
			delete(r.tools, idx)
			continue
		}
		if !r.stream {
			t.open(r)
			if !t.custom && args == "" {
				args = "{}"
			}
		}
		item := t.item("completed", args)
		if t.custom {
			r.toolPart(t, "done", "input", responseString(item["input"]))
		} else {
			r.toolPart(t, "done", "arguments", args)
		}
		r.done(t.index, item)
	}
	if r.msgIndex >= 0 || r.text.Len() > 0 || (r.reason.Len() == 0 && len(r.tools) == 0) {
		if r.msgIndex < 0 {
			r.openMessage()
		}
		r.messagePart("output_text.done", "text", r.text.String())
		r.messagePart("content_part.done", "part", r.textPart())
		r.done(r.msgIndex, r.message("completed"))
	}
	out := make([]responseObject, 0, len(r.output))
	for _, item := range r.output {
		if item != nil {
			out = append(out, item)
		}
	}
	r.body["output"] = out
	r.body["output_text"] = r.text.String()
}

func translateResponses(plan nativePlan, src io.Reader, emit func([]byte) error) (nativeResult, error) {
	model := plan.EchoModel
	if model == "" {
		model = plan.Model
	}
	meta, _ := plan.Plan["response_meta"].(responseObject)
	custom, _ := plan.Plan["custom_names"].(responseObject)
	body := responseObject{"id": responseID("resp_"), "object": "response", "created_at": time.Now().Unix(), "model": model,
		"status": "in_progress", "output": []any{}, "output_text": "", "parallel_tool_calls": true, "tool_choice": "auto", "tools": []any{}, "metadata": responseObject{}}
	for _, key := range []string{"parallel_tool_calls", "tool_choice", "tools"} {
		if v, ok := meta[key]; ok && (key != "tools" || v != nil) {
			body[key] = v
		}
	}
	names, _ := plan.Plan["tool_names"].(*protocolToolNames)
	r := responseTranslator{stream: plan.Stream, emit: emit, body: body, custom: custom, names: names, tools: make(map[float64]*responseTool),
		msgID: responseID("msg_"), reasonID: responseID("rs_"), msgIndex: -1, reasonIndex: -1}
	usage, err := readChatSSERedacted(src, plan.Redact, r.consume)
	result := nativeResult{Usage: usage}
	if err != nil {
		return result, err
	}
	// Python estimates nonstream usage before repairing printed calls.
	originalText := r.text.String()
	r.completeItems()
	if r.err != nil {
		return result, r.err
	}
	// Reuse Chat's fallback only after a clean [DONE]. Responses streams
	// estimate the prompt from request metadata instead of half the output.
	if plan.Stream {
		originalText = r.text.String()
	}
	if chatNumber(usage["total_tokens"]) == 0 && (originalText != "" || r.reason.Len() != 0) {
		var content, reasoning chatTokenEstimate
		content.add(originalText)
		reasoning.add(r.reason.String())
		estimateInput := plan.Stream && chatNumber(usage["prompt_tokens"]) == 0
		usage = estimateChatUsage(usage, content, reasoning)
		if estimateInput {
			var input chatTokenEstimate
			input.add(responseString(meta["input"]))
			usage["prompt_tokens"] = float64(max(1, input.count()))
			usage["total_tokens"] = chatNumber(usage["prompt_tokens"]) + chatNumber(usage["completion_tokens"])
		}
	}
	if !plan.Stream {
		normalizeChatUsage(usage)
	}
	result.Usage = usage
	if len(usage) > 0 {
		body["usage"] = responseUsage(usage)
	}
	body["status"] = "completed"
	terminal := "response.completed"
	if r.finish == "length" {
		body["status"] = "incomplete"
		body["incomplete_details"] = responseObject{"reason": "max_output_tokens"}
	} else if strings.TrimSpace(r.text.String()) == "" && strings.TrimSpace(r.reason.String()) != "" && len(r.tools) == 0 {
		const message = "upstream returned reasoning without output text; retry"
		if !plan.Stream {
			return result, errors.New(message)
		}
		terminal = "response.failed"
		body["status"] = "failed"
		body["error"] = responseObject{"code": "empty_reasoning_only", "message": message}
	}
	// Only the transport releases the terminal bytes after finish commits.
	if plan.Stream {
		result.ContentType = "text/event-stream; charset=utf-8"
		result.Final, err = r.frame(terminal, responseObject{"response": body})
	} else {
		result.ContentType = "application/json; charset=utf-8"
		result.Final, err = json.Marshal(body)
	}
	return result, err
}
