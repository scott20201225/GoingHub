package main

import (
	"encoding/json"
	"io"
	"strconv"
	"strings"
)

type msgObject = map[string]any

func msgInt(v any) int {
	switch n := v.(type) {
	case float64:
		return int(n)
	case int:
		return n
	case string:
		i, _ := strconv.Atoi(strings.TrimSpace(n))
		return i
	}
	return 0
}

func msgUsage(raw msgObject) msgObject {
	read := int(chatCachedTokens(raw))
	write := msgInt(raw["prompt_cache_write_tokens"])
	out := msgObject{
		"input_tokens":                max(0, msgInt(raw["prompt_tokens"])-read-write),
		"output_tokens":               msgInt(raw["completion_tokens"]),
		"cache_creation_input_tokens": write,
		"cache_read_input_tokens":     read,
	}
	if tier := chatString(raw["service_tier"]); tier != "" {
		out["service_tier"] = tier
	}
	return out
}

func msgStop(finish string) string {
	switch strings.ToLower(strings.TrimSpace(finish)) {
	case "length":
		return "max_tokens"
	case "tool_calls", "function_call":
		return "tool_use"
	case "content_filter", "refusal":
		return "refusal"
	}
	return "end_turn"
}

func msgEnvelope(id, model string) msgObject {
	if id == "" {
		id = newChatID("msg_", 16)
	} else if !strings.HasPrefix(id, "msg_") {
		id = "msg_" + id
	}
	return msgObject{
		"id":            id,
		"type":          "message",
		"role":          "assistant",
		"model":         model,
		"content":       []any{},
		"stop_reason":   nil,
		"stop_sequence": nil,
		"usage":         msgObject{"input_tokens": 0, "output_tokens": 0},
	}
}

func translateMessages(plan nativePlan, src io.Reader, emit func([]byte) error) (nativeResult, error) {
	model := plan.EchoModel
	if model == "" {
		model = plan.Model
	}
	if plan.Stream {
		s := msgStream{model: model, emit: emit, thinking: -1, text: -1, tools: make(map[int]int)}
		usage, err := readChatSSERedacted(src, plan.Redact, s.consume)
		result := nativeResult{ContentType: "text/event-stream; charset=utf-8", Usage: usage}
		if err != nil {
			return result, err
		}
		result.Final, err = s.end(usage)
		return result, err
	}
	a := msgAggregate{tools: chatTools{}, finish: "stop"}
	usage, err := readChatSSERedacted(src, plan.Redact, a.consume)
	result := nativeResult{ContentType: "application/json; charset=utf-8", Usage: usage}
	if err != nil {
		return result, err
	}
	// Match aggregate_stream before converting Chat usage to uncached input.
	if chatNumber(usage["total_tokens"]) == 0 {
		var text, reasoning chatTokenEstimate
		text.add(a.text.String())
		reasoning.add(a.thinking.String())
		usage = estimateChatUsage(usage, text, reasoning)
	}
	normalizeChatUsage(usage)
	result.Usage = usage
	result.Final, err = json.Marshal(a.message(model, usage))
	return result, err
}

// Only keep block indices while streaming. Tool arguments pass through fragment by fragment.
type msgStream struct {
	model, finish        string
	emit                 func([]byte) error
	started              bool
	next, thinking, text int
	tools                map[int]int
	order                []int
	printed              printedCallFilter
	recovered            []map[string]any
}

func msgFrame(event string, data msgObject) ([]byte, error) {
	data["type"] = event
	raw, err := json.Marshal(data)
	if err != nil {
		return nil, err
	}
	frame := append([]byte("event: "+event+"\ndata: "), raw...)
	return append(frame, '\n', '\n'), nil
}

func (s *msgStream) send(event string, data msgObject) error {
	frame, err := msgFrame(event, data)
	if err != nil {
		return err
	}
	return s.emit(frame)
}

func (s *msgStream) start(id string) error {
	if s.started {
		return nil
	}
	s.started = true
	return s.send("message_start", msgObject{"message": msgEnvelope(id, s.model)})
}

func (s *msgStream) closeBlock(index *int) error {
	if *index < 0 {
		return nil
	}
	i := *index
	*index = -1
	return s.send("content_block_stop", msgObject{"index": i})
}

func (s *msgStream) fragment(index *int, kind, value string) error {
	if value == "" {
		return nil
	}
	if *index < 0 {
		if kind == "text" {
			if err := s.closeBlock(&s.thinking); err != nil {
				return err
			}
		}
		*index = s.next
		s.next++
		if err := s.send("content_block_start", msgObject{"index": *index, "content_block": msgObject{"type": kind, kind: ""}}); err != nil {
			return err
		}
	}
	return s.send("content_block_delta", msgObject{"index": *index, "delta": msgObject{"type": kind + "_delta", kind: value}})
}

func (s *msgStream) tool(call msgObject) error {
	idx := msgInt(call["index"])
	fn := chatMap(call["function"])
	id, name, args := chatString(call["id"]), chatString(fn["name"]), chatString(fn["arguments"])
	block, opened := s.tools[idx]
	if !opened {
		if id == "" && name == "" && args == "" {
			return nil
		}
		if err := s.closeBlock(&s.thinking); err != nil {
			return err
		}
		if err := s.closeBlock(&s.text); err != nil {
			return err
		}
		block = s.next
		s.next++
		s.tools[idx] = block
		s.order = append(s.order, block)
		if id == "" {
			id = "toolu_" + strconv.Itoa(idx)
		}
		tool := msgObject{"type": "tool_use", "id": id, "name": name, "input": msgObject{}}
		if err := s.send("content_block_start", msgObject{"index": block, "content_block": tool}); err != nil {
			return err
		}
	}
	if args == "" {
		return nil
	}
	return s.send("content_block_delta", msgObject{"index": block, "delta": msgObject{"type": "input_json_delta", "partial_json": args}})
}

func (s *msgStream) consume(chunk msgObject) error {
	if err := s.start(chatString(chunk["id"])); err != nil {
		return err
	}
	choices := chatList(chunk["choices"])
	if len(choices) == 0 {
		return nil
	}
	choice := chatMap(choices[0])
	delta := chatMap(choice["delta"])
	if err := s.fragment(&s.thinking, "thinking", chatString(delta["reasoning_content"])); err != nil {
		return err
	}
	if piece := chatString(delta["content"]); piece != "" {
		if err := s.printed.feed(piece,
			func(t string) error { return s.fragment(&s.text, "text", t) },
			func(call map[string]any) error { s.recovered = append(s.recovered, call); return nil },
		); err != nil {
			return err
		}
	}
	for _, call := range chatList(delta["tool_calls"]) {
		if err := s.tool(chatMap(call)); err != nil {
			return err
		}
	}
	if fn := chatMap(delta["function_call"]); chatString(fn["name"]) != "" || chatString(fn["arguments"]) != "" {
		callFn := fn
		if _, opened := s.tools[0]; opened {
			callFn = msgObject{"arguments": fn["arguments"]}
		}
		if err := s.tool(msgObject{"index": 0, "function": callFn}); err != nil {
			return err
		}
	}
	if f := chatString(choice["finish_reason"]); f != "" {
		s.finish = f
	}
	return nil
}

func (s *msgStream) end(usage msgObject) ([]byte, error) {
	if err := s.start(""); err != nil {
		return nil, err
	}
	if err := s.printed.flush(func(t string) error { return s.fragment(&s.text, "text", t) }); err != nil {
		return nil, err
	}
	if err := s.closeBlock(&s.thinking); err != nil {
		return nil, err
	}
	if err := s.closeBlock(&s.text); err != nil {
		return nil, err
	}
	if len(s.order) == 0 && len(s.recovered) > 0 {
		for idx, call := range s.recovered {
			call["index"] = idx
			if err := s.tool(call); err != nil {
				return nil, err
			}
		}
	}
	for _, i := range s.order {
		if err := s.closeBlock(&i); err != nil {
			return nil, err
		}
	}
	finish := s.finish
	if len(s.order) > 0 && (finish == "" || finish == "stop") {
		finish = "tool_calls"
	}
	// The transport releases both terminal events only after finish commits.
	delta, err := msgFrame("message_delta", msgObject{"delta": msgObject{"stop_reason": msgStop(finish), "stop_sequence": nil}, "usage": msgUsage(usage)})
	if err != nil {
		return nil, err
	}
	stop, err := msgFrame("message_stop", msgObject{})
	if err != nil {
		return nil, err
	}
	return append(delta, stop...), nil
}

type msgAggregate struct {
	id, finish     string
	thinking, text strings.Builder
	tools          chatTools
}

func (a *msgAggregate) consume(chunk msgObject) error {
	if id := chatString(chunk["id"]); id != "" {
		a.id = id
	}
	for _, v := range chatList(chunk["choices"]) {
		choice := chatMap(v)
		delta := chatMap(choice["delta"])
		a.thinking.WriteString(chatString(delta["reasoning_content"]))
		a.text.WriteString(chatString(delta["content"]))
		for _, v := range chatList(delta["tool_calls"]) {
			call := chatMap(v)
			if call == nil {
				continue
			}
			idx := msgInt(call["index"])
			if call["index"] == nil {
				idx = len(a.tools)
			}
			a.tools.merge(idx, call, chatMap(call["function"]), false)
		}
		if fn := chatMap(delta["function_call"]); chatString(fn["name"]) != "" || chatString(fn["arguments"]) != "" {
			a.tools.merge(0, nil, fn, true)
		}
		if f := chatString(choice["finish_reason"]); f != "" {
			a.finish = f
		}
	}
	return nil
}

func msgToolInput(args string) msgObject {
	if args == "" {
		return msgObject{}
	}
	var value any
	if json.Unmarshal([]byte(args), &value) != nil {
		return msgObject{"raw": args}
	}
	if m := chatMap(value); m != nil {
		return m
	}
	return msgObject{"value": value}
}

func (a *msgAggregate) message(model string, usage msgObject) msgObject {
	out := msgEnvelope(a.id, model)
	content := []any{}
	if a.thinking.Len() > 0 {
		content = append(content, msgObject{"type": "thinking", "thinking": a.thinking.String()})
	}
	text := recoverPrintedCalls(a.text.String(), a.tools)
	if text != a.text.String() {
		a.finish = "tool_calls"
	}
	if text != "" {
		content = append(content, msgObject{"type": "text", "text": text})
	}
	calls := a.tools.ordered(a.finish)
	for _, v := range calls {
		call := chatMap(v)
		fn := chatMap(call["function"])
		content = append(content, msgObject{
			"type": "tool_use", "id": call["id"], "name": fn["name"],
			"input": msgToolInput(chatString(fn["arguments"])),
		})
	}
	finish := a.finish
	if len(calls) > 0 && finish == "stop" {
		finish = "tool_calls"
	} else if len(calls) == 0 && finish == "tool_calls" {
		finish = "stop"
	}
	out["content"] = content
	out["usage"] = msgUsage(usage)
	out["stop_reason"] = msgStop(finish)
	return out
}
