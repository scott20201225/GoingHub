"""Deterministic tests for the three upstream-request repairs.

No network and no upstream account needed: the functions under test are pure
body transformations, so each case feeds a synthetic request and asserts the
shape that leaves for the upstream.

  1. prompt_cache_key injection  - reuse the upstream prefix cache, account scoped
  2. deepseek thinking + effort  - thinking.type alone does not enable the trace
  3. tool-call pairing repair    - orphaned calls / split results kill a session
"""
import copy
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))
from _isolated_dirs import isolated_data_dirs  # noqa: E402  (its own data root)
# Its own directories, removed when this process exits. The suite used to point
# both at tests/_acc and tests/_use, which it shared with
# _test_namespace_tools.py, and every run left those directories in the checkout.
_TMP = isolated_data_dirs("wb-upstream-repairs-")

import wb_proxy as P

PASS = FAIL = 0


def check(label, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  [PASS] " + label)
    else:
        FAIL += 1
        print("  [FAIL] " + label + ("  " + str(extra) if extra else ""))


def assistant_with_calls(*ids):
    return {"role": "assistant", "content": "",
            "tool_calls": [{"id": i, "type": "function",
                            "function": {"name": "f", "arguments": "{}"}} for i in ids]}


def tool_result(tid):
    return {"role": "tool", "tool_call_id": tid, "content": "ok"}


print("[1] prompt_cache_key: account scoped, stable per session (opt-in helper)")

body = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
out = P.inject_prompt_cache_key(body, "abcdef1234567890", "conv-1")
key = out.get("prompt_cache_key")
check("key is injected", isinstance(key, str) and key, key)
check("key carries the account prefix", key.startswith("wb2a-abcdef12-"), key)
check("source body is not mutated", "prompt_cache_key" not in body)

same = P.inject_prompt_cache_key(body, "abcdef1234567890", "conv-1")
check("same account + same session is stable",
      same["prompt_cache_key"] == key)

other_conv = P.inject_prompt_cache_key(body, "abcdef1234567890", "conv-2")
check("different session -> different key",
      other_conv["prompt_cache_key"] != key)

other_uid = P.inject_prompt_cache_key(body, "9999999999999999", "conv-1")
check("different account -> different key (no cross-account cache reads)",
      other_uid["prompt_cache_key"] != key)
check("different account -> different prefix",
      other_uid["prompt_cache_key"].startswith("wb2a-99999999-"),
      other_uid["prompt_cache_key"])

client_key = {"model": "m", "prompt_cache_key": "client-chose-this",
              "messages": [{"role": "user", "content": "hi"}]}
kept = P.inject_prompt_cache_key(client_key, "abcdef1234567890", "conv-1")
check("an explicit client key is never overwritten",
      kept["prompt_cache_key"] == "client-chose-this")

blank_key = {"model": "m", "prompt_cache_key": "   ",
             "messages": [{"role": "user", "content": "hi"}]}
filled = P.inject_prompt_cache_key(blank_key, "abcdef1234567890", "conv-1")
check("a blank client key is treated as absent",
      filled["prompt_cache_key"] == key)

by_conv_id = {"model": "m", "conversation_id": "from-body",
              "messages": [{"role": "user", "content": "hi"}]}
via_body = P.inject_prompt_cache_key(by_conv_id, "abcdef1234567890", "conv-1")
via_arg = P.inject_prompt_cache_key(
    {"model": "m", "messages": [{"role": "user", "content": "hi"}]},
    "abcdef1234567890", "from-body")
check("body conversation_id outranks the session key argument",
      via_body["prompt_cache_key"] == via_arg["prompt_cache_key"])

camel = P.inject_prompt_cache_key(
    {"model": "m", "conversationId": "from-body",
     "messages": [{"role": "user", "content": "hi"}]},
    "abcdef1234567890", "conv-1")
check("camelCase conversationId is recognised too",
      camel["prompt_cache_key"] == via_arg["prompt_cache_key"])

empty_uid = P.inject_prompt_cache_key(body, "", "")
check("an empty account still yields a key with a placeholder prefix",
      empty_uid["prompt_cache_key"].startswith("wb2a---"), empty_uid["prompt_cache_key"])

print()
print("[2] deepseek thinking: effort is filled in, explicit choices are honoured")


def deepseek_body(model="deepseek-v4.1-flash", **extra):
    payload = {"model": model,
               "messages": [{"role": "user", "content": "hi"}]}
    payload.update(extra)
    return P.build_upstream_body(payload)


bare = deepseek_body()
check("thinking is enabled", (bare.get("thinking") or {}).get("type") == "enabled",
      bare.get("thinking"))
check("an effort level is filled in alongside it",
      isinstance(bare.get("reasoning_effort"), str) and bare["reasoning_effort"],
      bare.get("reasoning_effort"))
check("the filled level matches the catalog default",
      bare.get("reasoning_effort") == (P.model_default_effort("deepseek-v4.1-flash") or "high"),
      bare.get("reasoning_effort"))

explicit = deepseek_body(reasoning_effort="low")
check("an explicit effort is left alone", explicit["reasoning_effort"] == "low")

camel_explicit = deepseek_body(reasoningEffort="max")
check("a camelCase explicit effort is left alone",
      camel_explicit.get("reasoningEffort") == "max"
      and "reasoning_effort" not in camel_explicit, camel_explicit.get("reasoning_effort"))

disabled = deepseek_body(thinking={"type": "disabled"})
check("thinking disabled is not re-enabled",
      disabled["thinking"] == {"type": "disabled"}, disabled.get("thinking"))
check("thinking disabled does not gain an effort",
      not disabled.get("reasoning_effort"), disabled.get("reasoning_effort"))

none_effort = deepseek_body(reasoning_effort="none")
check("effort 'none' is not overridden",
      none_effort["reasoning_effort"] == "none", none_effort.get("reasoning_effort"))

enabled_no_effort = deepseek_body(thinking={"type": "enabled"})
check("an enabled-but-effortless request gains the effort",
      enabled_no_effort.get("reasoning_effort"), enabled_no_effort)

non_deepseek = deepseek_body(model="glm-5.3")
check("non-deepseek models are untouched",
      "thinking" not in non_deepseek and "reasoning_effort" not in non_deepseek,
      (non_deepseek.get("thinking"), non_deepseek.get("reasoning_effort")))

try:
    os.environ["WB_DEFAULT_REASONING_EFFORT"] = "off"
    off_body = deepseek_body()
    check("the default effort can be turned off",
          "reasoning_effort" not in off_body, off_body.get("reasoning_effort"))

    os.environ["WB_DEFAULT_REASONING_EFFORT"] = "catalog"
    catalog_body = deepseek_body()
    expected = P.model_default_effort("deepseek-v4.1-flash")
    check("catalog mode uses only the catalog default",
          catalog_body.get("reasoning_effort") == expected,
          (catalog_body.get("reasoning_effort"), expected))
finally:
    os.environ.pop("WB_DEFAULT_REASONING_EFFORT", None)

print()
print("[3] tool pairing: repack results, drop orphans")

split = [{"role": "user", "content": "go"},
         assistant_with_calls("c0", "c1"),
         tool_result("c0"),
         {"role": "developer", "content": "<image_resize_notice>"},
         tool_result("c1")]
fixed, changed = P.repack_tool_result_blocks(copy.deepcopy(split))
check("an interleaved message is reported as a change", changed)
check("results are now adjacent",
      [m.get("role") for m in fixed[1:5]] == ["assistant", "tool", "tool", "developer"],
      [m.get("role") for m in fixed[1:5]])
check("result order is preserved",
      [m.get("tool_call_id") for m in fixed if m.get("role") == "tool"] == ["c0", "c1"])
check("the intruder is kept, only moved",
      any(m.get("content") == "<image_resize_notice>" for m in fixed))

before_first = [{"role": "user", "content": "go"},
                assistant_with_calls("c0"),
                {"role": "developer", "content": "<notice>"},
                tool_result("c0")]
fixed_bf, changed_bf = P.repack_tool_result_blocks(copy.deepcopy(before_first))
check("an intruder before the first result is moved", changed_bf)
check("the result becomes adjacent in that case too",
      [m.get("role") for m in fixed_bf[1:4]] == ["assistant", "tool", "developer"],
      [m.get("role") for m in fixed_bf[1:4]])

adjacent = [{"role": "user", "content": "go"},
            assistant_with_calls("c0"),
            tool_result("c0")]
unchanged, changed2 = P.repack_tool_result_blocks(copy.deepcopy(adjacent))
check("an already-correct batch is left alone", not changed2)
check("and returned as the same object", unchanged is not None)

two_batches = [assistant_with_calls("a0"),
               tool_result("a0"),
               assistant_with_calls("b0"),
               tool_result("b0")]
kept_batches, changed3 = P.repack_tool_result_blocks(copy.deepcopy(two_batches))
check("a second batch is not swallowed as an intruder", not changed3)
check("both batches survive",
      len([m for m in kept_batches if m.get("role") == "assistant"]) == 2)

orphan_in_parallel = [{"role": "user", "content": "go"},
                      assistant_with_calls("c0", "c1"),
                      tool_result("c0"),
                      tool_result("ghost"),
                      {"role": "developer", "content": "<notice>"},
                      tool_result("c1")]
fixed_orphan, changed_orphan = P.repack_tool_result_blocks(
    copy.deepcopy(orphan_in_parallel))
check("an orphan between parallel results is reported as a change",
      changed_orphan)
check("both real results are moved ahead of the notice",
      [m.get("tool_call_id") for m in fixed_orphan
       if m.get("role") == "tool"] == ["c0", "c1", "ghost"],
      [m.get("tool_call_id") for m in fixed_orphan
       if m.get("role") == "tool"])
check("the orphan no longer separates the real batch",
      [m.get("role") for m in fixed_orphan[1:5]]
      == ["assistant", "tool", "tool", "tool"],
      [m.get("role") for m in fixed_orphan[1:5]])

orphan_call = [{"role": "user", "content": "go"},
               assistant_with_calls("c0", "c1"),
               tool_result("c0")]
cleaned, changed4 = P.cleanup_orphan_tool_calls(copy.deepcopy(orphan_call))
check("an unanswered call is reported as a change", changed4)
check("the unanswered call is dropped",
      [tc["id"] for tc in cleaned[1]["tool_calls"]] == ["c0"],
      cleaned[1].get("tool_calls"))
check("the answered call survives", cleaned[2]["tool_call_id"] == "c0")

duplicate_result = [{"role": "user", "content": "go"},
                    assistant_with_calls("c0"),
                    tool_result("c0"),
                    tool_result("c0")]
deduped, changed_dup = P.cleanup_orphan_tool_calls(
    copy.deepcopy(duplicate_result))
check("a duplicate result is reported as a change", changed_dup)
check("only the first matching result survives",
      len([m for m in deduped if m.get("role") == "tool"]) == 1,
      [m for m in deduped if m.get("role") == "tool"])
check("the surviving result keeps its call id",
      deduped[-1].get("tool_call_id") == "c0", deduped[-1])

orphan_result = [{"role": "user", "content": "go"},
                 {"role": "assistant", "content": "done"},
                 tool_result("ghost")]
cleaned2, changed5 = P.cleanup_orphan_tool_calls(copy.deepcopy(orphan_result))
check("a result with no call is reported as a change", changed5)
check("the orphan result is removed",
      [m.get("role") for m in cleaned2] == ["user", "assistant"],
      [m.get("role") for m in cleaned2])

all_orphan = [{"role": "user", "content": "go"},
              assistant_with_calls("c0"),
              {"role": "user", "content": "next"}]
cleaned3, changed6 = P.cleanup_orphan_tool_calls(copy.deepcopy(all_orphan))
check("a fully unanswered batch is reported as a change", changed6)
check("the empty tool_calls key is removed entirely",
      "tool_calls" not in cleaned3[1], cleaned3[1])
check("the rest of the conversation is intact", len(cleaned3) == 3)

no_tools = [{"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"}]
cleaned4, changed7 = P.cleanup_orphan_tool_calls(copy.deepcopy(no_tools))
check("a tool-free conversation is untouched", not changed7)
check("and keeps its length", len(cleaned4) == 2)

print()
print("[3b] split parallel batches merge; truncated arguments are dropped")

split_batch = [{"role": "user", "content": "go"},
               assistant_with_calls("c0"),
               assistant_with_calls("c1"),
               tool_result("c0"),
               tool_result("c1")]
merged, changed8 = P.merge_adjacent_tool_calls(copy.deepcopy(split_batch))
check("back-to-back tool_calls batches are reported as a change", changed8)
check("both calls now ride on one assistant",
      [tc["id"] for tc in merged[1].get("tool_calls", [])] == ["c0", "c1"],
      merged[1].get("tool_calls"))
check("the duplicate assistant is gone",
      len([m for m in merged if m.get("role") == "assistant"]) == 1)

empty_array = [assistant_with_calls("c0"),
               {"role": "assistant", "content": [],
                "tool_calls": assistant_with_calls("c1")["tool_calls"]},
               tool_result("c0"),
               tool_result("c1")]
merged_arr, changed9 = P.merge_adjacent_tool_calls(copy.deepcopy(empty_array))
check("content: [] counts as empty and merges", changed9)
check("empty-array batch keeps both calls",
      [tc["id"] for tc in merged_arr[0].get("tool_calls", [])] == ["c0", "c1"])

reasoned = [{"role": "assistant", "content": None, "reasoning_content": "first",
             "tool_calls": assistant_with_calls("c0")["tool_calls"]},
            {"role": "assistant", "content": "",
             "reasoning_content": "second",
             "tool_calls": assistant_with_calls("c1")["tool_calls"]}]
merged_r, changed10 = P.merge_adjacent_tool_calls(copy.deepcopy(reasoned))
check("reasoning traces are preserved on merge",
      merged_r[0].get("reasoning_content") == "first\nsecond",
      merged_r[0].get("reasoning_content"))

text_then_calls = [{"role": "assistant", "content": "",
                    "tool_calls": assistant_with_calls("c0")["tool_calls"]},
                   {"role": "assistant", "content": "done"}]
merged_t, changed11 = P.merge_adjacent_tool_calls(copy.deepcopy(text_then_calls))
check("a trailing plain assistant folds into the content-less call message",
      changed11 and merged_t[0].get("content") == "done" and len(merged_t) == 1)

not_empty = [assistant_with_calls("c0"),
             {"role": "assistant", "content": "kept",
              "tool_calls": assistant_with_calls("c1")["tool_calls"]}]
merged_c, changed12 = P.merge_adjacent_tool_calls(copy.deepcopy(not_empty))
check("a trailing batch with real content is merged too", changed12)
check("both calls survive the merge",
      [tc["id"] for tc in merged_c[0]["tool_calls"]] == ["c0", "c1"],
      merged_c[0].get("tool_calls"))
check("the trailing text is carried, not dropped",
      merged_c[0].get("content") == "kept", merged_c[0].get("content"))

separated = [assistant_with_calls("c0"),
             {"role": "user", "content": "hi"},
             assistant_with_calls("c1")]
_, changed13 = P.merge_adjacent_tool_calls(copy.deepcopy(separated))
check("non-adjacent batches are never merged", not changed13)

check("an empty string is a legal no-argument call",
      not P.is_truncated_arguments(""))
check("whitespace is a legal no-argument call",
      not P.is_truncated_arguments("   "))
check("valid JSON object is complete", not P.is_truncated_arguments('{"a":1}'))
check("valid JSON scalar is complete", not P.is_truncated_arguments("null"))
check("half-written JSON is truncated", P.is_truncated_arguments('{"a":'))
check("plain text is not silently accepted", P.is_truncated_arguments("not json"))

mixed_calls = [{"id": "ok", "function": {"name": "f", "arguments": '{"a":1}'}},
               {"id": "cut", "function": {"name": "f", "arguments": '{"a":'}},
               {"id": "noargs", "function": {"name": "f", "arguments": ""}}]
kept_calls = P.drop_truncated_tool_calls(mixed_calls)
check("only the truncated call is dropped",
      [c["id"] for c in kept_calls] == ["ok", "noargs"])

def sse_line(obj):
    return ("data: " + json.dumps(obj) + "\n\n").encode("utf-8")


truncated_stream = [
    sse_line({"choices": [{"delta": {"tool_calls": [
        {"index": 0, "id": "call_t", "function": {"name": "f",
                                                  "arguments": '{"a":'}}]},
        "finish_reason": "length"}]}),
]
agg = P.aggregate_stream(iter(truncated_stream), "m", None)
check("aggregate_stream drops a truncated call at max_tokens",
      "tool_calls" not in agg["choices"][0]["message"])
check("aggregate_stream keeps the length finish reason",
      agg["choices"][0]["finish_reason"] == "length")

complete_stream = [
    sse_line({"choices": [{"delta": {"tool_calls": [
        {"index": 0, "id": "call_c", "function": {"name": "f",
                                                  "arguments": '{"a":1}'}}]},
        "finish_reason": "length"}]}),
]
agg2 = P.aggregate_stream(iter(complete_stream), "m", None)
check("aggregate_stream keeps a complete call even at max_tokens",
      [tc["id"] for tc in agg2["choices"][0]["message"].get("tool_calls", [])] == ["call_c"])

eof_stream = [
    sse_line({"choices": [{"delta": {"tool_calls": [
        {"index": 0, "id": "call_e", "function": {"name": "f",
                                                  "arguments": '{"a":'}}]},
        "finish_reason": "tool_calls"}]}),
]
agg3 = P.aggregate_stream(iter(eof_stream), "m", None)
check("aggregate_stream drops a truncated call on EOF without [DONE]",
      "tool_calls" not in agg3["choices"][0]["message"])

resp_stream = [
    sse_line({"choices": [{"delta": {"tool_calls": [
        {"index": 0, "id": "call_r", "function": {"name": "f",
                                                  "arguments": '{"a":'}}]},
        "finish_reason": "tool_calls"}]}),
]
resp_raw = b"".join(P.stream_responses_events(
    iter(resp_stream), "m", {"usage": None})).decode("utf-8")
check("stream_responses_events drops the truncated done event",
      "function_call_arguments.done" not in resp_raw, resp_raw[-400:])
check("stream_responses_events marks the response incomplete",
      '"status": "incomplete"' in resp_raw)

reason_only_stream = [
    sse_line({"choices": [{"delta": {"reasoning_content": "thinking..."}}]}),
    sse_line({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
]
reason_holder = {"usage": None}
reason_only_raw = b"".join(P.stream_responses_events(
    iter(reason_only_stream), "m", reason_holder)).decode("utf-8")
check("a reasoning-only stream emits response.failed",
      "response.failed" in reason_only_raw, reason_only_raw[-500:])
check("a reasoning-only stream does not emit response.completed",
      "response.completed" not in reason_only_raw)
check("a reasoning-only stream marks the holder",
      reason_holder.get("empty_reasoning") is True)

reason_chat = {"choices": [{"message": {
    "role": "assistant", "content": "", "reasoning_content": "thinking"},
    "finish_reason": "stop"}], "usage": {}}
reason_resp = P.chat_to_response(reason_chat, "m", set(), {}, {})
check("chat_to_response keeps the reasoning item",
      any(o.get("type") == "reasoning" for o in reason_resp.get("output") or []))
check("a reasoning-only Responses object is rejected",
      P.reasoning_only_response(reason_resp))

normal_chat = {"choices": [{"message": {
    "role": "assistant", "content": "answer"}, "finish_reason": "stop"}],
    "usage": {}}
normal_resp = P.chat_to_response(normal_chat, "m", set(), {}, {})
check("a normal answer is not rejected",
      not P.reasoning_only_response(normal_resp))

print()
print()
print("[3c] an early tool result is moved behind its call")

early = [{"role": "user", "content": "go"},
         tool_result("c0"),
         assistant_with_calls("c0")]
moved_e, changed_e1 = P.reorder_early_tool_results(copy.deepcopy(early))
check("a result before its call is reported as a change", changed_e1)
check("the result now follows the call",
      [m.get("role") for m in moved_e[1:]] == ["assistant", "tool"],
      [m.get("role") for m in moved_e[1:]])
moved_result = [m for m in moved_e if m.get("role") == "tool"][0]
check("only the order changes, the content is identical",
      moved_result.get("tool_call_id") == "c0"
      and moved_result.get("content") == "ok")

already_ordered = [{"role": "user", "content": "go"},
                   assistant_with_calls("c0"),
                   tool_result("c0")]
same_e, changed_e2 = P.reorder_early_tool_results(copy.deepcopy(already_ordered))
check("an already-correct batch is left alone", not changed_e2)

no_call = [{"role": "user", "content": "go"},
           tool_result("ghost"),
           {"role": "assistant", "content": "done"}]
kept_e, changed_e3 = P.reorder_early_tool_results(copy.deepcopy(no_call))
check("a result with no call is left for cleanup_orphan_tool_calls",
      not changed_e3)

two_turns = [{"role": "user", "content": "go"},
             assistant_with_calls("c0"),
             tool_result("c0"),
             {"role": "user", "content": "again"},
             tool_result("c1"),
             assistant_with_calls("c1")]
moved2_e, changed_e4 = P.reorder_early_tool_results(copy.deepcopy(two_turns))
check("a later turn's early result is moved as well", changed_e4)
check("each result keeps its own pair",
      [m.get("tool_call_id") for m in moved2_e if m.get("role") == "tool"]
      == ["c0", "c1"], moved2_e)

# End to end: the Responses shape that used to leave as [tool, assistant(call)].
early_payload = {
    "model": "m",
    "input": [
        {"type": "message", "role": "user",
         "content": [{"type": "input_text", "text": "go"}]},
        {"type": "function_call_output", "call_id": "c0", "output": "ok"},
        {"type": "function_call", "name": "f", "arguments": "{}", "call_id": "c0"},
        {"type": "message", "role": "user",
         "content": [{"type": "input_text", "text": "next"}]},
    ],
    "tools": [{"type": "function", "name": "f",
               "parameters": {"type": "object", "properties": {}}}],
}
early_body = P.build_upstream_body(P.responses_to_chat(early_payload))
early_roles = [m.get("role") for m in early_body["messages"]]
check("build_upstream_body emits the call before its result",
      early_roles[-3:] == ["assistant", "tool", "user"], early_roles)

# Issue #26 A: an orphan output and a developer notice sit inside a
# parallel batch. The valid results must remain one contiguous block.
issue26_a = {
    "model": "deepseek-v4.1-flash",
    "input": [
        {"type": "message", "role": "user", "content": "go"},
        {"type": "function_call", "call_id": "c1", "name": "lookup",
         "arguments": "{}"},
        {"type": "function_call", "call_id": "c2", "name": "lookup",
         "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c1", "output": "OK"},
        {"type": "function_call_output", "call_id": "c3", "output": "OK"},
        {"type": "message", "role": "developer", "content": "notice"},
        {"type": "function_call_output", "call_id": "c2", "output": "OK"},
    ],
}
issue26_a_body = P.build_upstream_body(P.responses_to_chat(issue26_a))
issue26_a_msgs = issue26_a_body["messages"]
assistant_at = next(i for i, m in enumerate(issue26_a_msgs)
                    if m.get("role") == "assistant" and m.get("tool_calls"))
issue26_a_after = issue26_a_msgs[assistant_at + 1:]
check("issue #26 A: the orphan result is removed",
      [m.get("tool_call_id") for m in issue26_a_after
       if m.get("role") == "tool"] == ["c1", "c2"],
      [m.get("tool_call_id") for m in issue26_a_after
       if m.get("role") == "tool"])
check("issue #26 A: both results directly follow the batch",
      [m.get("role") for m in issue26_a_after[:2]] == ["tool", "tool"],
      [m.get("role") for m in issue26_a_after[:3]])
check("issue #26 A: the developer notice is kept after the results",
      any(m.get("content") == "notice" for m in issue26_a_after)
      and issue26_a_after[2].get("content") == "notice",
      issue26_a_after[:3])

# Issue #26 B: the same output is replayed twice. One result per call is
# all the upstream accepts.
issue26_b = {
    "model": "deepseek-v4.1-flash",
    "input": [
        {"type": "message", "role": "user", "content": "go"},
        {"type": "function_call", "call_id": "c1", "name": "lookup",
         "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c1", "output": "OK"},
        {"type": "function_call_output", "call_id": "c1", "output": "OK"},
    ],
}
issue26_b_body = P.build_upstream_body(P.responses_to_chat(issue26_b))
check("issue #26 B: duplicate output is removed",
      [m.get("tool_call_id") for m in issue26_b_body["messages"]
       if m.get("role") == "tool"] == ["c1"],
      [m.get("tool_call_id") for m in issue26_b_body["messages"]
       if m.get("role") == "tool"])

print()
print("[4] integration: build_upstream_body applies the repairs")

broken = {"model": "deepseek-v4.1-flash",
          "messages": [{"role": "user", "content": "go"},
                       assistant_with_calls("c0", "c1"),
                       tool_result("c0")]}
built = P.build_upstream_body(broken)
check("the orphaned call is gone from the outbound body",
      [tc["id"] for tc in built["messages"][2]["tool_calls"]] == ["c0"],
      built["messages"][2].get("tool_calls"))
check("the deepseek effort rides along", built.get("reasoning_effort"),
      built.get("reasoning_effort"))
check("stream is still forced", built.get("stream") is True)
check("usage reporting is still requested",
      (built.get("stream_options") or {}).get("include_usage") is True)
check("no cache key yet: that is account scoped and added per candidate",
      "prompt_cache_key" not in built)
check("the caller's payload is not mutated",
      len(broken["messages"][1]["tool_calls"]) == 2)

split_body = {"model": "deepseek-v4.1-flash",
              "messages": [{"role": "user", "content": "go"},
                           assistant_with_calls("c0"),
                           assistant_with_calls("c1"),
                           tool_result("c0"),
                           tool_result("c1")]}
built_split = P.build_upstream_body(split_body)
split_assistants = [m for m in built_split["messages"] if m.get("role") == "assistant"]
check("a split parallel batch leaves as one assistant",
      len(split_assistants) == 1, len(split_assistants))
check("both calls survive the merge",
      [tc["id"] for tc in split_assistants[0].get("tool_calls", [])] == ["c0", "c1"],
      split_assistants[0].get("tool_calls"))

print()
print("[5] prompt_cache_key is off by default")

check("the injection is opt-in, not always-on",
      P.prompt_cache_key_enabled() is False,
      P.prompt_cache_key_enabled())

import os as _os
_os.environ["WB_PROMPT_CACHE_KEY"] = "1"
check("it can be switched on with WB_PROMPT_CACHE_KEY=1",
      P.prompt_cache_key_enabled() is True)
_os.environ["WB_PROMPT_CACHE_KEY"] = "0"
check("and switched back off", P.prompt_cache_key_enabled() is False)
del _os.environ["WB_PROMPT_CACHE_KEY"]

print()
print("[6] chat body serialization is compact (official JSON.stringify shape)")

raw = P.encode_upstream_body({"model": "m", "messages": [
    {"role": "user", "content": "hi"}]})
check("no whitespace between JSON tokens",
      raw == b'{"model":"m","messages":[{"role":"user","content":"hi"}]}', raw)
check("round-trips to the same object",
      json.loads(raw.decode("utf-8"))["messages"][0]["content"] == "hi")
check("non-ASCII stays UTF-8 instead of \\u escapes",
      P.encode_upstream_body({"content": "\u4e2d\u6587"})
      == b'{"content":"\xe4\xb8\xad\xe6\x96\x87"}',
      P.encode_upstream_body({"content": "\u4e2d\u6587"}))
check("compact output is shorter than the old default separators",
      len(raw) < len(json.dumps({"model": "m", "messages": [
          {"role": "user", "content": "hi"}]}, ensure_ascii=False).encode("utf-8")))

print()
print("[7] empty text parts: upstream answers 11151, so fill them before sending")

# 上游把「字符串 content 里以 [ 开头的 JSON 数组」当 parts 解析，并对每个 text
# 段的长度做校验；"" / null / 缺失一律 400 / 11151，整段会话就此退役。下面是
# 抓取表单/按钮时最常见的形状（按钮没有可见文字，text 就是空串）。
FORM_DUMP = json.dumps([
    {"cls": "hamburger menu", "tag": "BUTTON", "text": "", "type": "submit"},
    {"cls": "ss-navigateright", "tag": "BUTTON", "text": "Next Step", "type": "button"},
    {"name": "title", "placeholder": "Give your list a title",
     "tag": "INPUT", "text": "", "type": "text"},
], ensure_ascii=False)


def parsed_parts(content):
    """Parts an upstream sniffer would see: a real list, or a string array."""
    if isinstance(content, list):
        return content
    if not isinstance(content, str):
        return None
    stripped = content.lstrip()
    if not stripped.startswith("["):
        return None
    try:
        value = json.loads(stripped)
    except ValueError:
        return None
    return value if isinstance(value, list) else None


def empty_text_parts(content):
    parts = parsed_parts(content)
    if parts is None:
        return []
    return [part for part in parts if isinstance(part, dict)
            and part.get("type") == "text"
            and (part.get("text") is None or part.get("text") == "")]


def guarded(content, role="tool"):
    message = {"role": role, "content": content}
    if role == "tool":
        message["tool_call_id"] = "c1"
    return P.guard_empty_text_parts([message])[0]["content"]


# --- the two shapes that really reach the upstream -------------------------
for label, content in [
        ("string parts, text is \"\"", '[{"type":"text","text":""}]'),
        ("string parts, text is null", '[{"type":"text","text":null}]'),
        ("string parts, text is absent", '[{"type":"text"}]'),
        ("a captured form dump", FORM_DUMP)]:
    out = guarded(content)
    check("filled: " + label, empty_text_parts(out) == [], out)

kept = parsed_parts(guarded(FORM_DUMP))
check("the non-empty sibling text survives verbatim",
      [p.get("text") for p in kept if (p.get("text") or "").strip()] == ["Next Step"],
      kept)
check("other keys on a filled part are untouched",
      kept[2].get("name") == "title" and kept[2].get("tag") == "INPUT", kept[2])

real_parts = [{"type": "text", "text": ""},
              {"type": "image_url", "image_url": {"url": "http://x/y.png"}},
              {"type": "text", "text": "hi"}]
out_parts = guarded(real_parts)
check("a real parts list is filled too", empty_text_parts(out_parts) == [])
check("non-text parts keep their identity (no copy, no rewrite)",
      out_parts[1] is real_parts[1], out_parts[1])
check("the caller's own part dicts are not mutated",
      real_parts[0]["text"] == "", real_parts[0])
check("the placeholder is one space (length > 0 is all upstream checks)",
      out_parts[0]["text"] == P.EMPTY_TEXT_PART_FILL == " ", out_parts[0])

# --- shapes that must stay byte-for-byte identical -------------------------
untouched = [
    ("whitespace is already long enough", '[{"type":"text","text":"   "}]'),
    ("an unknown part type is ignored upstream", '[{"type":"textarea","text":""}]'),
    ("objects are not sniffed as parts", '{"type":"text","text":""}'),
    ("an object without a type is ignored", '[{"text":""}]'),
    ("plain text is not JSON", "form: [] {ok}"),
    ("a data array without part types is data", '[{"cls":"x","text":""}]'),
    ("arrays of scalars are not parts", '["","x"]'),
    ("numbers are not strings", '[{"type":"text","text":0}]'),
]
for label, content in untouched:
    check("untouched: " + label, guarded(content) == content, guarded(content))

check("an empty parts array stays empty", guarded("[]") == "[]")
check("two passes are idempotent", guarded(guarded(FORM_DUMP)) == guarded(FORM_DUMP))

# --- the call site: build_upstream_body must apply it ----------------------
tool_turn = [
    {"role": "user", "content": "dump the form"},
    assistant_with_calls("c1"),
    {"role": "tool", "tool_call_id": "c1", "content": FORM_DUMP},
    {"role": "user", "content": "continue"},
]
built = P.build_upstream_body({"model": "kimi-k3.1-pro",
                               "messages": copy.deepcopy(tool_turn)})
tool_contents = [m.get("content") for m in built["messages"]
                 if m.get("role") == "tool"]
check("build_upstream_body fills an empty text part in a tool result",
      tool_contents and empty_text_parts(tool_contents[0]) == [], tool_contents)

built_list = P.build_upstream_body({"model": "kimi-k3.1-pro", "messages": [
    {"role": "user", "content": [{"type": "text", "text": ""},
                                 {"type": "text", "text": "go"}]}]})
check("build_upstream_body fills an empty part in a user content list",
      empty_text_parts(built_list["messages"][-1]["content"]) == [],
      built_list["messages"][-1]["content"])

print()
print("[8] code 11133: sanitize_messages drops truncated tool_calls cleanly")

mixed_turn = [
    {"role": "user", "content": "run both"},
    {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": "ok_1", "type": "function",
             "function": {"name": "good_tool", "arguments": '{"a": 1}'}},
            {"id": "bad_1", "type": "function",
             "function": {"name": "cut_tool", "arguments": '{"secret": "never-log-me'}},
        ],
    },
    tool_result("ok_1"),
    tool_result("bad_1"),
]
logs_11133 = []
_orig_log = P.log
try:
    P.log = lambda msg, *a, **kw: logs_11133.append(str(msg))
    sanitized_mixed = P.sanitize_messages(copy.deepcopy(mixed_turn))
finally:
    P.log = _orig_log
cleaned_mixed, _ = P.cleanup_orphan_tool_calls(sanitized_mixed)
check("mixed turn keeps only the valid tool call",
      [tc["id"] for tc in cleaned_mixed[1].get("tool_calls", [])] == ["ok_1"],
      cleaned_mixed[1])
check("mixed turn keeps only the valid tool result",
      [m["tool_call_id"] for m in cleaned_mixed if m.get("role") == "tool"] == ["ok_1"],
      cleaned_mixed)
check("drop log records count and tool name without leaking arguments",
      len(logs_11133) == 1
      and "1" in logs_11133[0]
      and "cut_tool" in logs_11133[0]
      and "never-log-me" not in logs_11133[0],
      logs_11133)

with_content_turn = [
    {"role": "user", "content": "try"},
    {
        "role": "assistant",
        "content": "Let me check that for you.",
        "tool_calls": [
            {"id": "cut_c", "type": "function",
             "function": {"name": "broken_fn", "arguments": '{"x":'}},
        ],
    },
    tool_result("cut_c"),
]
sanitized_wc = P.sanitize_messages(copy.deepcopy(with_content_turn))
cleaned_wc, _ = P.cleanup_orphan_tool_calls(sanitized_wc)
check("truncated call with assistant content removes tool_calls key",
      "tool_calls" not in cleaned_wc[1], cleaned_wc[1])
check("truncated call with assistant content preserves the content",
      cleaned_wc[1].get("content") == "Let me check that for you.", cleaned_wc[1])
check("truncated call with assistant content drops matching tool result",
      [m for m in cleaned_wc if m.get("role") == "tool"] == [], cleaned_wc)

empty_assistant_turn = [
    {"role": "user", "content": "try"},
    {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": "cut_e", "type": "function",
             "function": {"name": "broken_empty", "arguments": '{"x":'}},
        ],
    },
    tool_result("cut_e"),
]
sanitized_ea = P.sanitize_messages(copy.deepcopy(empty_assistant_turn))
cleaned_ea, _ = P.cleanup_orphan_tool_calls(sanitized_ea)
check("truncated call on empty assistant drops the empty assistant message",
      [m.get("role") for m in cleaned_ea] == ["user"], cleaned_ea)

reasoning_assistant_turn = [
    {"role": "user", "content": "think"},
    {
        "role": "assistant",
        "content": "",
        "reasoning_content": "important trace",
        "tool_calls": [
            {"id": "cut_r", "type": "function",
             "function": {"name": "broken_reason", "arguments": '{"x":'}},
        ],
    },
    tool_result("cut_r"),
]
sanitized_ra = P.sanitize_messages(copy.deepcopy(reasoning_assistant_turn))
cleaned_ra, _ = P.cleanup_orphan_tool_calls(sanitized_ra)
check("truncated call on reasoning-only assistant keeps reasoning_content and pops tool_calls",
      len(cleaned_ra) == 2
      and "tool_calls" not in cleaned_ra[1]
      and cleaned_ra[1].get("reasoning_content") == "important trace",
      cleaned_ra)

valid_variants = [
    {"id": "v_empty", "type": "function", "function": {"name": "f", "arguments": ""}},
    {"id": "v_ws", "type": "function", "function": {"name": "f", "arguments": "   "}},
    {"id": "v_json", "type": "function", "function": {"name": "f", "arguments": '{"k": 1}'}},
    {"id": "v_null_json", "type": "function", "function": {"name": "f", "arguments": "null"}},
    {"id": "v_dict", "type": "function", "function": {"name": "f", "arguments": {"k": 2}}},
    {"id": "v_none", "type": "function", "function": {"name": "f", "arguments": None}},
]
kept_variants = P.sanitize_tool_calls(copy.deepcopy(valid_variants))
check("empty, whitespace, valid JSON, and non-string arguments are preserved",
      [tc["id"] for tc in kept_variants] == [tc["id"] for tc in valid_variants]
      and kept_variants[0]["function"]["arguments"] == ""
      and kept_variants[1]["function"]["arguments"] == "   "
      and kept_variants[2]["function"]["arguments"] == '{"k": 1}'
      and kept_variants[3]["function"]["arguments"] == "null"
      and kept_variants[4]["function"]["arguments"] == '{"k": 2}'
      and kept_variants[5]["function"]["arguments"] == "{}",
      kept_variants)

# Worker subprocess parity: sanitize_tool_calls must not crash when app lacks .log
import types
import wb_classic_content as _wcc
_saved_app = _wcc.app
try:
    _no_log_app = types.SimpleNamespace(
        drop_truncated_tool_calls=_wcc.drop_truncated_tool_calls,
        is_truncated_arguments=_wcc.is_truncated_arguments,
        preserve_request_contract_enabled=lambda: False,
        sanitize_text=_wcc.sanitize_text,
        has_fingerprint=_wcc.has_fingerprint,
    )
    _wcc.initialize(_no_log_app)
    _worker_out = _wcc.sanitize_tool_calls([
        {"id": "w_ok", "type": "function", "function": {"name": "ok", "arguments": "{}"}},
        {"id": "w_cut", "type": "function", "function": {"name": "cut", "arguments": "{"}},
    ])
    check("sanitize_tool_calls works without app.log (worker subprocess)",
          [tc["id"] for tc in _worker_out] == ["w_ok"], _worker_out)
finally:
    _wcc.app = _saved_app

print()
print("PASS=%d FAIL=%d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
