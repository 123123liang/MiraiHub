"""Lossless supported Chat output or explicit error; synthetic/offline only."""
from __future__ import annotations

from copy import deepcopy
import json

import pytest

from tests.helpers.xingchi_protocol import gateway as g


USAGE = {"input_tokens": 8, "output_tokens": 3, "total_tokens": 11}
BAD = [None, {}, [], 1, True]


def terminal(output=None, status="completed", **extra):
    return {"type": "response." + status, "response": {"status": status,
        "output": [] if output is None else output, "usage": USAGE, **extra}}


def tool(kind="custom", value="", suffix="one", **extra):
    return {"type": "custom_tool_call" if kind == "custom" else "function_call",
            "id": "native_" + suffix, "call_id": "call_" + suffix, "name": "synthetic_" + suffix,
            "input" if kind == "custom" else "arguments": value, **extra}


def item_event(item, *, done=False, index=0):
    return {"type": "response.output_item." + ("done" if done else "added"),
            "output_index": index, "item": item}


def payload_event(kind, value, *, done=False, suffix="one", **extra):
    prefix = "response.custom_tool_call_input." if kind == "custom" else "response.function_call_arguments."
    key = ("input" if kind == "custom" else "arguments") if done else "delta"
    return {"type": prefix + ("done" if done else "delta"), "item_id": "native_" + suffix,
            key: value, **extra}


def message(value="", typ="output_text", **extra):
    return {"type": "message", "role": "assistant", "content": [
        {"type": typ, "refusal" if typ == "refusal" else "text": value}], **extra}


def decode(chunks):
    return list(g._SSEDecoder().feed(b"".join(chunks), final=True))


def streamed_message(objects):
    result, tools = {"role": "assistant", "content": ""}, {}
    for obj in objects:
        for choice in obj.get("choices", []):
            delta = choice.get("delta", {})
            for key in ("content", "refusal", "reasoning_content"):
                if key in delta:
                    assert isinstance(delta[key], str)
                    result[key] = result.get(key, "") + delta[key]
            if delta.get("annotations"):
                result.setdefault("annotations", []).extend(delta["annotations"])
            for call in delta.get("tool_calls", []):
                index = call["index"]
                if index not in tools:
                    kind = call["type"]
                    field = "input" if kind == "custom" else "arguments"
                    tools[index] = {"id": call["id"], "type": kind,
                                    kind: {"name": "", field: ""}}
                slot = tools[index]
                kind = slot["type"]
                for key, value in call.get(kind, {}).items():
                    slot[kind][key] += value
    if tools:
        assert sorted(tools) == list(range(len(tools)))
        result["tool_calls"] = [tools[key] for key in sorted(tools)]
    return result


def check(events, *, error=False, finish=None, expected=None, include_usage=False):
    original = deepcopy(events)
    state = {}
    shim = g._ChatStreamShim("synthetic", response_state=state, include_usage=include_usage)
    chunks = [chunk for event in events for chunk in shim.feed(event)]
    chunks += shim.end()
    objects = decode(chunks)
    assert b"".join(chunks).count(b"data: [DONE]") == 1
    normal = [c["finish_reason"] for obj in objects for c in obj.get("choices", [])
              if c.get("finish_reason") is not None]
    raw = b"".join(g._sse(event) for event in events) + b"data: [DONE]\n\n"
    aggregate_state = {}
    result = g._aggregate(raw, {}, "chat", "synthetic", {}, response_state=aggregate_state)
    body = json.loads(result.body)
    assert events == original
    if error:
        assert shim.error["code"] == "upstream_protocol_error"
        assert state["status"] == "error" and state["terminal_received"] is False
        assert not normal and shim.finish is None
        assert [obj["error"]["code"] for obj in objects if "error" in obj] == ["upstream_protocol_error"]
        assert result.status_code == 502 and body["error"]["code"] == "upstream_protocol_error"
        assert aggregate_state["status"] == "error"
    else:
        assert shim.error is None and result.status_code == 200
        assert normal == [finish or "stop"]
        assert body["choices"][0]["finish_reason"] == normal[0]
        streamed = streamed_message(objects)
        assert streamed == body["choices"][0]["message"]
        streamed_logprobs = [v for obj in objects for c in obj.get("choices", [])
                            for v in (c.get("logprobs") or {}).get("content", [])]
        if streamed_logprobs:
            assert body["choices"][0]["logprobs"]["content"] == streamed_logprobs
        for key, value in (expected or {}).items():
            assert streamed[key] == value
        assert body["usage"]["total_tokens"] == 11
        if include_usage:
            assert objects[-1]["choices"] == [] and objects[-1]["usage"]["total_tokens"] == 11
            assert all(obj["usage"] is None for obj in objects[:-1])
        else:
            assert all("usage" not in obj for obj in objects)
    return objects


def chat_tool(item):
    kind = "custom" if item["type"] == "custom_tool_call" else "function"
    field = "input" if kind == "custom" else "arguments"
    return {"id": item["call_id"], "type": kind,
            kind: {"name": item["name"], field: item[field]}}


@pytest.mark.parametrize("value", ["", "opaque {not json}", "*** Begin Patch\n中文🙂\n*** End Patch", "a\r\nb\u2028c"])
@pytest.mark.parametrize("source", ["terminal", "delta_done", "item_done"])
@pytest.mark.parametrize("include_usage", [False, True])
def test_custom_input_is_exact_freeform(value, source, include_usage):
    item = tool(value=value)
    events = []
    if source != "terminal":
        events = [item_event(tool()), payload_event("custom", value[:2])]
        events.append(payload_event("custom", value, done=True) if source == "delta_done"
                      else item_event(item, done=True))
    check([*events, terminal([item])], finish="tool_calls",
          expected={"tool_calls": [chat_tool(item)]}, include_usage=include_usage)


def test_function_custom_interleaving_keeps_dense_chat_indices_and_real_call_ids():
    fn, custom = tool("function", '{"x":1}', "fn"), tool(value="opaque", suffix="raw")
    events = [item_event(tool("function", suffix="fn"), index=2),
              item_event(tool(suffix="raw"), index=7),
              payload_event("custom", "opa", suffix="raw", output_index=7),
              payload_event("function", '{"x":', suffix="fn", output_index=2),
              payload_event("function", fn["arguments"], done=True, suffix="fn"),
              payload_event("custom", custom["input"], done=True, suffix="raw"), terminal()]
    check(events, finish="tool_calls", expected={"tool_calls": [chat_tool(fn), chat_tool(custom)]})


@pytest.mark.parametrize("kind", ["custom", "function"])
@pytest.mark.parametrize("field", ["id", "call_id", "name"])
@pytest.mark.parametrize("bad", BAD + ["", " \t"])
def test_invalid_tool_identity_and_name_are_errors(kind, field, bad):
    item = tool(kind, "opaque" if kind == "custom" else "{}")
    item[field] = bad
    check([terminal([item])], error=True)


@pytest.mark.parametrize("kind", ["custom", "function"])
@pytest.mark.parametrize("field", ["call_id", "name", "payload"])
def test_missing_tool_required_fields_are_errors(kind, field):
    item = tool(kind, "opaque" if kind == "custom" else "{}")
    item.pop(("input" if kind == "custom" else "arguments") if field == "payload" else field)
    check([terminal([item])], error=True)


@pytest.mark.parametrize("kind", ["custom", "function"])
@pytest.mark.parametrize("bad", BAD)
@pytest.mark.parametrize("source", ["item", "delta", "done"])
def test_invalid_tool_payload_never_coerces(kind, bad, source):
    item = tool(kind, "opaque" if kind == "custom" else "{}")
    field = "input" if kind == "custom" else "arguments"
    if source == "item":
        item[field] = bad
        events = [terminal([item])]
    else:
        events = [item_event(tool(kind)), payload_event(kind, bad, done=source == "done"), terminal([item])]
    check(events, error=True)


@pytest.mark.parametrize("change", ["kind", "call_id", "id", "name", "payload", "unknown_delta", "duplicate_delta"])
def test_custom_conflicts_are_explicit(change):
    initial, final = tool(), tool(value="opaque")
    events = [item_event(initial), payload_event("custom", "opa")]
    if change == "kind":
        events.append(payload_event("function", "{}"))
    elif change == "unknown_delta":
        events.append(payload_event("custom", "x", suffix="unknown"))
    elif change == "duplicate_delta":
        events = [item_event(final), payload_event("custom", "opaque")]
    else:
        final["input" if change == "payload" else change] = "different"
    check([*events, terminal([final])], error=True)


@pytest.mark.parametrize("value", ["", "{", "null", "[]", "true", '{"x":NaN}', '{"x":Infinity}'])
def test_only_functions_require_completed_json_object(value):
    check([terminal([tool("function", value)])], error=True)
    check([terminal([tool(value=value)])], finish="tool_calls", expected={"tool_calls": [chat_tool(tool(value=value))]})


@pytest.mark.parametrize("kind,value", [("custom", "opaque {"), ("function", '{"x":')])
def test_incomplete_partial_tool_is_length(kind, value):
    item = tool(kind, value, status="incomplete")
    check([terminal([item], "incomplete", incomplete_details={"reason": "max_output_tokens"})],
          finish="length", expected={"tool_calls": [chat_tool(item)]})


CHANNELS = [("output_text", "content"), ("refusal", "refusal"),
            ("reasoning_text", "reasoning_content"), ("reasoning_summary_text", "reasoning_content")]


def text_item(kind, value):
    if kind in {"output_text", "refusal"}:
        return message(value, kind)
    summary = kind == "reasoning_summary_text"
    return {"type": "reasoning", "summary" if summary else "content": [
        {"type": "summary_text" if summary else "reasoning_text", "text": value}]}


@pytest.mark.parametrize("kind,channel", CHANNELS)
@pytest.mark.parametrize("source", ["delta_done", "done", "item_done", "part_done", "terminal"])
@pytest.mark.parametrize("value", ["", "exact 中文🙂\r\nline\u2028end"])
def test_text_channels_reconcile_exactly(kind, channel, source, value):
    identity = {"output_index": 0, "item_id": "native_text",
                "summary_index" if kind == "reasoning_summary_text" else "content_index": 0}
    item = {**text_item(kind, value), "id": "native_text"}
    events = []
    if source == "delta_done":
        events += [{"type": "response." + kind + ".delta", "delta": value[:4], **identity}]
    if source in {"delta_done", "done"}:
        events += [{"type": "response." + kind + ".done",
                    "refusal" if kind == "refusal" else "text": value, **identity}]
    elif source == "item_done":
        events += [item_event(item, done=True)]
    elif source == "part_done":
        if kind == "reasoning_text":
            events += [item_event(item, done=True)]
        else:
            summary = kind == "reasoning_summary_text"
            part = item["summary" if summary else "content"][0]
            events += [{"type": "response.reasoning_summary_part.done" if summary else "response.content_part.done",
                        "part": part, **identity}]
    expected = {channel: value} if value else {"content": ""}
    check([*events, terminal([item])], expected=expected)


@pytest.mark.parametrize("kind,channel", CHANNELS)
@pytest.mark.parametrize("bad", BAD)
@pytest.mark.parametrize("source", ["delta", "done", "item", "terminal"])
def test_invalid_text_values_are_protocol_errors(kind, channel, bad, source):
    if source in {"delta", "done"}:
        key = "delta" if source == "delta" else "refusal" if kind == "refusal" else "text"
        events = [{"type": "response." + kind + "." + source, key: bad}]
    else:
        item = text_item(kind, bad)
        events = [terminal([item])] if source == "terminal" else [item_event(item, done=True)]
    check([*events, terminal()], error=True)


def test_unidentified_text_adopts_one_item_without_claiming_later_distinct_item():
    a, b = {**message("first"), "id": "msg_a"}, {**message("second"), "id": "msg_b"}
    check([{"type": "response.output_text.delta", "delta": "fir"},
           item_event(a, done=True), item_event(b, done=True, index=1), terminal([a, b])],
          expected={"content": "firstsecond"})


def test_multiple_parts_and_text_refusal_reasoning_keep_separate_buffers():
    item = message("one", id="msg")
    item["content"] += [{"type": "output_text", "text": "two"}, {"type": "refusal", "refusal": "no"}]
    reasoning = {"type": "reasoning", "id": "reason",
                 "summary": [{"type": "summary_text", "text": "summary"}],
                 "content": [{"type": "reasoning_text", "text": "raw"}]}
    check([item_event(item, done=True), item_event(reasoning, done=True, index=1), terminal([item, reasoning])],
          expected={"content": "onetwo", "refusal": "no", "reasoning_content": "summaryraw"})


@pytest.mark.parametrize("kind,channel", CHANNELS)
@pytest.mark.parametrize("source", ["done", "item_done", "terminal"])
def test_text_prefix_conflicts_are_errors(kind, channel, source):
    events = [{"type": "response." + kind + ".delta", "delta": "first", "output_index": 0}]
    if source == "done":
        events.append({"type": "response." + kind + ".done", "output_index": 0,
                       "refusal" if kind == "refusal" else "text": "second"})
    elif source == "item_done":
        events.append(item_event(text_item(kind, "second"), done=True))
    check([*events, terminal([text_item(kind, "second")])], error=True)


@pytest.mark.parametrize("metadata", ["annotations", "logprobs"])
@pytest.mark.parametrize("source", ["delta", "done", "part", "terminal"])
@pytest.mark.parametrize("value", [[], None, [{"type": "synthetic_meaningful_data"}], {}, "x", False])
def test_unmapped_text_metadata_is_empty_or_explicit_error(metadata, source, value):
    item = message("x")
    if source in {"delta", "done"}:
        key = "delta" if source == "delta" else "text"
        events = [{"type": "response.output_text." + source, key: "x", metadata: value}]
    else:
        item["content"][0][metadata] = value
        events = [terminal([item])] if source == "terminal" else [
            {"type": "response.content_part.done", "part": item["content"][0]}]
    check([*events, terminal()], error=value is not None and value != [], expected={"content": "x"})


@pytest.mark.parametrize("typ", ["output_image", "output_audio", "future_visible_part"])
def test_unsupported_content_parts_are_errors(typ):
    check([terminal([{"type": "message", "role": "assistant",
                      "content": [{"type": typ, "data": "meaningful"}]}])], error=True)


@pytest.mark.parametrize("typ", ["web_search_call", "file_search_call", "image_generation_call",
    "computer_call", "code_interpreter_call", "local_shell_call", "shell_call", "shell_call_output",
    "apply_patch_call", "apply_patch_call_output", "mcp_call", "mcp_list_tools",
    "mcp_approval_request", "mcp_approval_response", "compaction", "future_visible_item"])
def test_unsupported_output_items_are_errors(typ):
    check([terminal([{"type": typ, "result": "meaningful"}])], error=True)


@pytest.mark.parametrize("event", [{"type": "response.future_visible_event", "result": "x"},
    {"type": "response.reasoning_future.delta", "delta": "x"},
    {"type": "response.output_text.annotation.added", "annotation": {"type": "url_citation"}},
    {"type": None}, {"type": []}, {"type": {}}, {}])
def test_unknown_or_malformed_event_types_are_errors(event):
    check([event, terminal()], error=True)


@pytest.mark.parametrize("item", [message("x", role="user"), message("x", role=None),
    {"type": "message", "role": "assistant", "content": {}},
    {"type": "message", "role": "assistant", "content": [None]},
    {"type": "reasoning", "summary": {}}, {"type": "reasoning", "content": None},
    {"type": "reasoning", "encrypted_content": "meaningful"},
    {**tool(value="opaque"), "future_payload": "meaningful"},
    {**message("x"), "content": [{"type": "output_text", "text": "x", "future_payload": "meaningful"}]},
    None, [], "text", {"type": []}])
def test_malformed_or_unmapped_output_fields_are_errors(item):
    check([terminal([item])], error=True)


@pytest.mark.parametrize("status", ["in_progress", "incomplete", "failed", "cancelled", "unknown", None, [], True])
def test_completed_response_rejects_invalid_or_unfinished_item_status(status):
    check([terminal([tool(value="opaque", status=status)])], error=True)


def test_added_in_progress_is_replaced_by_completed_item_metadata():
    initial, final = tool(status="in_progress"), tool(value="opaque", status="completed")
    check([item_event(initial), terminal([final])], finish="tool_calls")
    final.pop("status")
    check([item_event(initial), terminal([final])], finish="tool_calls")


@pytest.mark.parametrize("status", ["incomplete", "failed", "cancelled"])
def test_missing_final_item_status_does_not_erase_explicit_unsuccessful_status(status):
    initial, final = tool(value="opaque", status=status), tool(value="opaque")
    check([item_event(initial, done=True), terminal([final])], error=True)


def test_text_delta_cannot_reuse_a_tool_output_identity():
    check([item_event(tool()), {"type": "response.output_text.delta",
        "output_index": 0, "delta": "wrong type"}, terminal()], error=True)


def test_reasoning_and_message_cannot_share_output_identity():
    check([{"type": "response.reasoning_text.delta", "output_index": 0, "delta": "raw"},
           {"type": "response.output_text.delta", "output_index": 0, "delta": "visible"}, terminal()], error=True)


@pytest.mark.parametrize("status", ["completed", "incomplete"])
@pytest.mark.parametrize("error", [{"message": "upstream failed"}, "bad", ["bad"], None])
def test_successful_terminal_cannot_contain_nonempty_error(status, error):
    event = terminal(error=error, status=status, incomplete_details={"reason": "max_output_tokens"})
    check([event], error=error is not None, finish="length" if status == "incomplete" else "stop")
    state = {}
    g._capture_response_event(event, {}, state)
    assert bool(state.get("error")) == (error is not None)
    if error is not None:
        assert state["error_kind"] == "upstream_protocol_error" and state["terminal_received"] is False


@pytest.mark.parametrize("reason", [None, {}, [], True])
def test_malformed_incomplete_reason_is_protocol_error(reason):
    check([terminal(status="incomplete", incomplete_details={"reason": reason})], error=True)


def test_lifecycle_metadata_events_and_empty_terminal_are_supported():
    check([{"type": "response." + kind, "response": {"id": "resp", "status": "in_progress"}}
           for kind in ("created", "queued", "in_progress")] + [terminal(error=None)])


CITATION = {"type": "url_citation", "start_index": 0, "end_index": 4,
            "title": "Synthetic 中文", "url": "https://synthetic.invalid/a"}
LOGPROBS = [{"token": value, "logprob": -0.5, "bytes": list(value.encode()),
             "top_logprobs": [{"token": value, "logprob": -0.5, "bytes": list(value.encode())}]}
            for value in ("exact", " 中文")]


@pytest.mark.parametrize("source", ["delta_done", "done", "item_done", "terminal"])
def test_url_citation_and_token_logprobs_map_exactly_and_do_not_repeat(source):
    part = {"type": "output_text", "text": "exact 中文", "annotations": [CITATION], "logprobs": LOGPROBS}
    item = {**message(), "id": "msg", "content": [part]}
    identity = {"item_id": "msg", "output_index": 0, "content_index": 0}
    events = []
    if source == "delta_done":
        events = [{"type": "response.output_text.delta", "delta": "exact", "logprobs": LOGPROBS[:1], **identity},
                  {"type": "response.output_text.annotation.added", "annotation_index": 0, "annotation": CITATION, **identity},
                  {"type": "response.output_text.annotation.added", "annotation_index": 0, "annotation": CITATION, **identity}]
    if source in {"delta_done", "done"}:
        events += [{"type": "response.output_text.done", **part, **identity}]
        events[-1]["type"] = "response.output_text.done"
    elif source == "item_done":
        events += [item_event(item, done=True)]
    expected = {"content": part["text"], "annotations": [
        {"type": "url_citation", "url_citation": {k: v for k, v in CITATION.items() if k != "type"}}]}
    objects = check([*events, terminal([item])], expected=expected)
    assert [v for obj in objects for c in obj.get("choices", [])
            for v in (c.get("logprobs") or {}).get("content", [])] == LOGPROBS


@pytest.mark.parametrize("metadata", ["annotations", "logprobs"])
def test_terminal_metadata_conflict_is_protocol_error(metadata):
    value = [CITATION] if metadata == "annotations" else LOGPROBS
    events = [{"type": "response.output_text.done", "text": "exact", metadata: value, "output_index": 0}]
    item = message("exact")
    item["content"][0][metadata] = []
    check([*events, terminal([item])], error=True)


@pytest.mark.parametrize("field,value", [("start_index", True), ("end_index", -1),
    ("title", {}), ("url", None), ("type", "file_citation")])
def test_malformed_or_unmapped_citation_is_error(field, value):
    item = message("exact")
    item["content"][0]["annotations"] = [{**CITATION, field: value}]
    check([terminal([item])], error=True)


@pytest.mark.parametrize("field,value", [("token", {}), ("logprob", True),
    ("logprob", float("nan")), ("bytes", [256]), ("bytes", [True]), ("top_logprobs", {})])
def test_malformed_logprob_is_error(field, value):
    item = message("exact")
    item["content"][0]["logprobs"] = [{**LOGPROBS[0], field: value}]
    check([terminal([item])], error=True)


@pytest.mark.parametrize("prefix", ["prefix ", "中文前缀 ", "🙂prefix "])
@pytest.mark.parametrize("stream", [False, True])
def test_citation_base_across_messages_is_shifted_only_when_units_are_known(prefix, stream):
    first, second = message(prefix, id="first"), message("cited", id="second")
    citation = {**CITATION, "end_index": 5}
    second["content"][0]["annotations"] = [citation]
    identity = {"output_index": 1, "item_id": "second", "content_index": 0}
    events = []
    if stream:
        events = [item_event(first, done=True),
                  {"type": "response.output_text.annotation.added", "annotation_index": 0, "annotation": citation, **identity},
                  {"type": "response.output_text.delta", "delta": "cited", **identity}]
    expected = {"content": prefix + "cited", "annotations": [{"type": "url_citation", "url_citation": {
        **{k: v for k, v in citation.items() if k != "type"}, "start_index": len(prefix), "end_index": len(prefix) + 5}}]}
    check([*events, terminal([first, second])], error="🙂" in prefix, expected=expected)


@pytest.mark.parametrize("text,end", [("中文", 2), ("🙂", 1), ("🙂", 2)])
@pytest.mark.parametrize("stream", [False, True])
def test_zero_base_unicode_citation_preserves_raw_units(text, end, stream):
    citation = {**CITATION, "end_index": end}
    item = message(text)
    item["content"][0]["annotations"] = [citation]
    events = []
    if stream:
        events = [{"type": "response.output_text.delta", "delta": text, "output_index": 0},
                  {"type": "response.output_text.annotation.added", "annotation_index": 0,
                   "annotation": citation, "output_index": 0}]
    check([*events, terminal([item])], expected={"annotations": [
        {"type": "url_citation", "url_citation": {k: v for k, v in citation.items() if k != "type"}}]})


@pytest.mark.parametrize("annotated_part", [0, 1])
@pytest.mark.parametrize("source", ["item_done", "terminal"])
def test_ambiguous_multipart_citation_fails_explicitly(annotated_part, source):
    item = message("prefix ")
    item["content"].append({"type": "output_text", "text": "cited"})
    item["content"][annotated_part]["annotations"] = [{**CITATION, "end_index": 5}]
    events = [item_event(item, done=True)] if source == "item_done" else []
    check([*events, terminal([item])], error=True)


@pytest.mark.parametrize("source", ["annotation_event", "terminal"])
def test_citation_beyond_both_codepoint_and_utf16_bounds_is_error(source):
    citation = {**CITATION, "end_index": 999}
    item = message("cited🙂")
    item["content"][0]["annotations"] = [citation]
    events = []
    if source == "annotation_event":
        events = [{"type": "response.output_text.delta", "delta": "cited🙂", "output_index": 0},
                  {"type": "response.output_text.annotation.added", "annotation_index": 0,
                   "annotation": citation, "output_index": 0}]
    check([*events, terminal([item])], error=True)


@pytest.mark.parametrize("encrypted", [None, ""])
def test_empty_encrypted_reasoning_metadata_has_no_payload_to_drop(encrypted):
    item = {**text_item("reasoning_summary_text", "summary"), "encrypted_content": encrypted}
    check([terminal([item])], expected={"reasoning_content": "summary"})


@pytest.mark.parametrize("kind", ["custom", "function"])
@pytest.mark.parametrize("metadata", [
    {"caller": {"type": "direct"}, "async": False, "namespace": None},
    {"caller": None, "async": None, "namespace": ""}])
def test_default_tool_execution_metadata_is_supported(kind, metadata):
    item = tool(kind, "opaque" if kind == "custom" else "{}", **metadata)
    check([terminal([item])], finish="tool_calls", expected={"tool_calls": [chat_tool(item)]})


@pytest.mark.parametrize("metadata", [{"caller": {"type": "program", "tool_id": "program"}},
    {"caller": {}}, {"async": True}, {"async": 0}, {"namespace": "meaningful"}])
def test_meaningful_or_malformed_execution_metadata_is_error(metadata):
    check([terminal([tool(value="opaque", **metadata)])], error=True)


def test_malformed_error_response_status_does_not_raise_typeerror():
    shim = g._ChatStreamShim("synthetic")
    chunks = shim.feed({"type": "error", "response": {"status": []},
                        "error": {"code": "synthetic_error"}})
    assert shim.error["code"] == "synthetic_error" and b"[DONE]" in b"".join(chunks)
