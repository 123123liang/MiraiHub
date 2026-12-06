"""Native protocol tests: synthetic streams, no app config, DB, accounts or network."""
from __future__ import annotations

import asyncio
import http.client
import importlib.util
import inspect
import json
import os
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest


@pytest.fixture(scope="module")
def modules():
    from tests.helpers.xingchi_protocol import load_gateway
    gateway = load_gateway()
    return gateway, gateway.observe


@pytest.fixture
def g(modules):
    return modules[0]


@pytest.fixture
def obs(modules):
    return modules[1]


def terminal(status="completed", **extra):
    return {"type": "response." + status, "sequence_number": 17,
            "response": {"id": "resp_synthetic", "object": "response", "status": status,
                         "output": [], "usage": {"input_tokens": 11, "output_tokens": 3, "total_tokens": 14},
                         "native_extra": {"unchanged": [0, False, None, "中文"]}, **extra}}


def wire(event, ending=b"\n\n"):
    return b"data: " + json.dumps(event, ensure_ascii=False).encode() + ending


def objects(raw):
    result = []
    for frame in raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n\n"):
        data = b"\n".join(line[5:].lstrip(b" ") for line in frame.splitlines() if line.startswith(b"data:"))
        if not data or data == b"[DONE]":
            continue
        try:
            result.append(json.loads(data))
        except (ValueError, UnicodeError):
            pass
    return result


def errors(raw):
    return [obj.get("error") or obj["response"]["error"] for obj in objects(raw)
            if isinstance(obj, dict) and (isinstance(obj.get("error"), dict)
            or (obj.get("type") == "response.failed"
            and isinstance(obj.get("response", {}).get("error"), dict)))]


class Source:
    def __init__(self, parts):
        self.parts = iter(parts)
        self.reads = self.closes = 0
    def read1(self, _size=65536):
        self.reads += 1
        value = next(self.parts, b"")
        if isinstance(value, BaseException):
            raise value
        return value
    def readline(self):
        return self.read1()
    def read(self, _size=-1):
        if _size >= 0:
            return self.read1(_size)
        chunks = []
        while True:
            chunk = self.read1()
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
    def close(self):
        self.closes += 1


def collect(g, source, mode="responses", state=None, observation=None):
    state = {} if state is None else state
    sink, closed = {}, []
    kw = {"response_state": state} if "response_state" in inspect.signature(g._relay).parameters else {}
    async def run():
        return b"".join([chunk async for chunk in g._relay(source, mode=mode, model="synthetic",
            usage_sink=sink, on_close=lambda: closed.append(1), observation=observation, **kw)])
    return asyncio.run(run()), state, sink, closed


@pytest.mark.parametrize("status", ["completed", "incomplete", "failed", "cancelled"])
def test_native_terminal_keeps_all_fields_and_stops_before_next_read(g, status):
    raw = wire(terminal(status, incomplete_details={"reason": "max_output_tokens"}))
    source = Source([raw, AssertionError("read after semantic terminal")])
    out, state, sink, closed = collect(g, source)
    assert out == raw
    assert state["status"] == status and state["terminal_received"] is True
    assert state["response_has_error"] is False
    assert sink["total_tokens"] == 14
    assert source.reads == source.closes == 1 and closed == [1]


@pytest.mark.parametrize("ending", [b"\n\n", b"\r\n\r\n", b"\r\r"])
@pytest.mark.parametrize("size", [1, 2, 7, 65536])
@pytest.mark.parametrize("mode", ["responses", "chat"])
def test_unicode_multiline_and_all_sse_endings(g, ending, size, mode):
    delta = {"type": "response.output_text.delta", "delta": "中文🎯"}
    first = wire(delta, ending)
    final = wire(terminal(), ending)
    sep = ending[:len(ending)//2]
    final = final.replace(b", \"response\":", b"," + sep + b"data: \"response\":", 1)
    raw = first + final
    source = Source([raw[i:i+size] for i in range(0, len(raw), size)] + [AssertionError("late read")])
    out, state, sink, _ = collect(g, source, mode)
    assert state.get("terminal_received") and state.get("status") == "completed"
    assert sink["total_tokens"] == 14 and source.closes == 1
    if mode == "responses":
        # A bare CR is already a complete line ending; an optional LF may remain unread.
        assert raw.startswith(out) and len(raw) - len(out) <= 1
    else:
        text = "".join(c.get("delta", {}).get("content", "") for obj in objects(out) for c in obj.get("choices", []))
        assert text == "中文🎯" and out.endswith(b"data: [DONE]\n\n")


def test_native_first_terminal_trims_same_chunk_tail_without_rewriting(g):
    first = wire(terminal(native_marker="first"))
    source = Source([first + wire(terminal("failed", error={"code": "ignored"})) + b"private tail"])
    out, state, _, _ = collect(g, source)
    assert out == first and state["status"] == "completed"
    assert source.reads == source.closes == 1


@pytest.mark.parametrize("bad", [b"data: not-json\n\n", b"data: []\n\n", b"data: \xff\n\n",
    wire({"type": 3}), wire({"type": "response.completed"}),
    wire({"type": "response.completed", "response": {"status": "failed"}}),
    wire(terminal(error={"code": "contradictory"}))])
@pytest.mark.parametrize("mode", ["responses", "chat"])
def test_invalid_protocol_is_one_failure_never_success(g, bad, mode):
    source = Source([bad, AssertionError("read after protocol rejection")])
    out, state, _, closed = collect(g, source, mode)
    assert [e["code"] for e in errors(out)] == ["upstream_protocol_error"]
    assert not state.get("terminal_received") and state["error_kind"] == "upstream_protocol_error"
    assert source.reads == source.closes == 1 and closed == [1]


@pytest.mark.parametrize("raw", [b"", b"data: [DONE]\n\n", wire({"type": "response.output_text.delta", "delta": "partial"})])
@pytest.mark.parametrize("mode", ["responses", "chat"])
def test_eof_without_terminal_is_explicit_failure(g, raw, mode):
    out, state, _, _ = collect(g, Source([raw]), mode)
    assert [e["code"] for e in errors(out)] == ["upstream_incomplete_stream"]
    assert not state.get("terminal_received") and state["status"] != "completed"


@pytest.mark.parametrize("fault", [http.client.IncompleteRead(b""), ConnectionResetError("synthetic-private"), TimeoutError("synthetic-private")])
@pytest.mark.parametrize("mode", ["responses", "chat"])
def test_transport_after_output_has_one_failure_no_replay(g, fault, mode):
    source = Source([wire({"type": "response.output_text.delta", "delta": "partial"}), fault])
    out, state, _, closed = collect(g, source, mode)
    assert [e["code"] for e in errors(out)] == ["upstream_transport_error"]
    assert b"synthetic-private" not in out
    assert state["error_kind"] == "upstream_transport_error"
    assert source.reads == 2 and source.closes == 1 and closed == [1]


@pytest.mark.parametrize("ending", [b"\n\n", b"\r\n\r\n", b"\r\r", b""])
@pytest.mark.parametrize("split", [0, 31])
@pytest.mark.parametrize("mode", ["responses", "chat"])
def test_complete_terminal_in_partial_is_authoritative(g, ending, split, mode):
    raw = wire(terminal(), ending)
    parts = ([raw[:split]] if split else []) + [http.client.IncompleteRead(raw[split:])]
    source = Source(parts)
    out, state, sink, _ = collect(g, source, mode)
    assert state.get("terminal_received") and state.get("status") == "completed"
    assert not state.get("error_kind") and not errors(out) and sink["total_tokens"] == 14
    assert source.reads == 1 + bool(split) and source.closes == 1


@pytest.mark.parametrize("partial,code", [(b"data: {\"type\":", "upstream_protocol_error"),
    (wire({"type": "response.output_text.delta", "delta": "partial"}), "upstream_transport_error")])
def test_partial_without_terminal_does_not_become_eof_success(g, partial, code):
    out, state, _, _ = collect(g, Source([http.client.IncompleteRead(partial)]))
    assert [e["code"] for e in errors(out)] == [code]
    assert not state.get("terminal_received")


def test_client_cancel_is_not_an_upstream_error_and_releases(g):
    source, state, closed = Source([asyncio.CancelledError()]), {}, []
    async def run():
        async for _ in g._relay(source, mode="responses", model="synthetic",
                                response_state=state, on_close=lambda: closed.append(1)):
            pass
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run())
    assert state.get("client_closed") and state.get("status") == "client_closed"
    assert not state.get("error_kind") and source.closes == 1 and closed == [1]


@pytest.mark.parametrize("status", ["completed", "incomplete", "failed", "cancelled"])
@pytest.mark.parametrize("as_json", [False, True])
def test_native_aggregation_preserves_terminal_response_object(g, status, as_json):
    event = terminal(status, incomplete_details={"reason": "native_future_reason"})
    raw = json.dumps(event["response"]).encode() if as_json else wire(event)
    sink, state = {}, {}
    out = g._aggregate(raw, {}, "responses", "synthetic", sink, response_state=state)
    assert out.status_code == 200 and json.loads(out.body) == event["response"]
    assert sink["total_tokens"] == 14 and state["status"] == status


@pytest.mark.parametrize("mode", ["responses", "chat"])
@pytest.mark.parametrize("raw", [b"", wire({"type": "response.output_text.delta", "delta": "partial"}),
    b"data: {bad", json.dumps({"id": "resp_synthetic", "status": "in_progress", "output": []}).encode()])
def test_aggregation_without_terminal_is_not_raw_or_stop(g, mode, raw):
    out = g._aggregate(raw, {}, mode, "synthetic")
    assert out.status_code == 502 and "error" in json.loads(out.body)


@pytest.mark.parametrize("reason,finish", [("max_output_tokens", "length"), ("max_messages", "length"), ("content_filter", "content_filter")])
def test_chat_incomplete_reason_is_explicit(g, reason, finish):
    out, state, _, _ = collect(g, Source([wire(terminal("incomplete", incomplete_details={"reason": reason}))]), "chat")
    assert any(c.get("finish_reason") == finish for obj in objects(out) for c in obj.get("choices", []))
    assert state["status"] == "incomplete" and not state.get("error_kind")


def test_unknown_chat_incomplete_reason_fails_without_invented_stop(g):
    out, state, _, _ = collect(g, Source([wire(terminal("incomplete", incomplete_details={"reason": "future_reason"}))]), "chat")
    assert [e["code"] for e in errors(out)] == ["upstream_incomplete_response"]
    assert state["error_kind"] == "upstream_incomplete_response"


def test_existing_chat_text_reasoning_and_function_chunks_are_preserved(g):
    events = [{"type": "response.output_text.delta", "delta": "answer"},
              {"type": "response.reasoning_text.delta", "delta": "thought"},
              {"type": "response.output_item.added", "output_index": 0,
               "item": {"type": "function_call", "id": "synthetic-function",
                        "call_id": "c1", "name": "tool", "arguments": ""}},
              {"type": "response.function_call_arguments.delta", "output_index": 0,
               "item_id": "synthetic-function", "delta": "{}"}, terminal()]
    result = g._aggregate(b"".join(wire(event) for event in events), {}, "chat", "synthetic")
    choice = json.loads(result.body)["choices"][0]
    assert choice["message"] == {"role": "assistant", "content": "answer", "reasoning_content": "thought",
        "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "tool", "arguments": "{}"}}]}
    assert choice["finish_reason"] == "tool_calls"


def test_drain_stops_at_terminal_and_closes_without_waiting_for_eof(g):
    raw = wire(terminal())
    source = Source([raw, AssertionError("drain waited after terminal")])
    assert g._drain(source) == raw
    assert source.reads == source.closes == 1


def test_drain_partial_terminal_recovers_but_partial_delta_is_transport_failure(g):
    raw = wire(terminal())
    state = {}
    source = Source([http.client.IncompleteRead(raw)])
    assert g._drain(source, response_state=state) == raw
    assert state.get("terminal_received") and source.closes == 1
    source = Source([http.client.IncompleteRead(wire({"type": "response.output_text.delta", "delta": "partial"}))])
    state = {}
    drained = g._drain(source, response_state=state)
    out = g._aggregate(drained, {}, "responses", "synthetic", response_state=state)
    assert out.status_code == 502 and json.loads(out.body)["error"]["code"] == "upstream_transport_error"


@pytest.mark.parametrize("event", [{"type": "response.completed"},
    {"type": "response.completed", "response": {"status": "failed"}},
    terminal(error={"code": "contradictory"})])
def test_observation_cannot_certify_rejected_terminal(obs, monkeypatch, event):
    records = []
    monkeypatch.setattr(obs, "record", lambda kind, value: records.append((kind, value)))
    trace = obs.RequestTrace("synthetic", mode="responses", stream=True)
    trace.feed_response(wire(event))
    trace.finish("error", error_kind="upstream_protocol_error")
    result = records[-1][1]
    assert result["completed"] is False and result["terminal_received"] is False
    assert result["status"] == "error" and result["parse_errors"] >= 1


def test_observation_first_valid_terminal_wins(obs, monkeypatch):
    records = []
    monkeypatch.setattr(obs, "record", lambda kind, value: records.append((kind, value)))
    trace = obs.RequestTrace("synthetic", mode="responses", stream=True)
    trace.feed_response(wire(terminal()) + wire(terminal("failed")))
    trace.finish("eof")
    assert records[-1][1]["status"] == "completed"


@pytest.mark.parametrize("status", ["failed", "cancelled"])
@pytest.mark.parametrize("as_json", [False, True])
def test_native_failure_error_fields_remain_original(g, status, as_json):
    event = terminal(status, error={"message": "synthetic failure", "type": "server_error",
        "code": "native_code", "param": "input", "native_error_extra": {"untouched": True}})
    raw = json.dumps(event["response"]).encode() if as_json else wire(event)
    state = {}
    result = g._aggregate(raw, {}, "responses", "synthetic", response_state=state)
    assert result.status_code == 200 and json.loads(result.body) == event["response"]
    assert state["terminal_received"] and state["status"] == status
    assert state["error_kind"] == "native_code" and state["response_has_error"] is True


@pytest.mark.parametrize("mode", ["responses", "chat"])
def test_top_level_error_machine_fields_are_preserved(g, mode):
    error = {"type": "error", "code": "session_limit", "message": "synthetic", "param": "input"}
    out, state, _, _ = collect(g, Source([wire(error)]), mode)
    assert state["terminal_received"] and state["status"] == "error"
    assert state["error_kind"] == "session_limit"
    if mode == "responses":
        assert out == wire(error)
    else:
        assert errors(out)[0]["code"] == "session_limit" and errors(out)[0]["param"] == "input"
        assert out.endswith(b"data: [DONE]\n\n")


@pytest.mark.parametrize("mode", ["responses", "chat"])
def test_large_event_is_bounded_and_no_further_read_occurs(g, mode, monkeypatch):
    monkeypatch.setattr(g, "_SSE_MAX_EVENT_BYTES", 128)
    source = Source([wire({"type": "response.output_text.delta", "delta": "x" * 256}), AssertionError("late read")])
    out, state, _, _ = collect(g, source, mode)
    assert [e["code"] for e in errors(out)] == ["upstream_protocol_error"]
    assert state["terminal_received"] is False and source.reads == 1 and source.closes == 1


def test_normal_eof_with_complete_unterminated_terminal_gets_frame_boundary(g):
    raw = wire(terminal(), b"")
    out, state, _, _ = collect(g, Source([raw]))
    assert out == raw + b"\n\n" and state["status"] == "completed"


def test_observer_invalid_utf8_cannot_be_completed(obs, monkeypatch):
    records = []
    monkeypatch.setattr(obs, "record", lambda kind, value: records.append((kind, value)))
    trace = obs.RequestTrace("synthetic", mode="responses", stream=True)
    trace.feed_response(wire(terminal()).replace(b"resp_synthetic", b"resp_\xff"))
    trace.finish("error", error_kind="upstream_protocol_error")
    assert records[-1][1]["terminal_received"] is False and records[-1][1]["parse_errors"] >= 1


@pytest.mark.parametrize("status", ["completed", "failed", "incomplete", "cancelled"])
def test_drain_json_terminal_uses_the_same_native_status(g, status):
    event = terminal(status, error={"code": "native_failure"} if status in {"failed", "cancelled"} else None)
    raw = json.dumps(event["response"]).encode()
    source, state, sink = Source([http.client.IncompleteRead(raw)]), {}, {}
    assert g._drain(source, response_state=state, usage_sink=sink) == raw
    out = g._aggregate(raw, {}, "responses", "synthetic", sink, response_state=state)
    assert out.status_code == 200 and state["status"] == status and sink["total_tokens"] == 14


def test_drain_can_delegate_source_ownership(g):
    source = Source([wire(terminal())])
    g._drain(source, close_source=False)
    assert source.closes == 0
    source.close()
    assert source.closes == 1


@pytest.mark.parametrize("stream", [False, True])
def test_forward_read_failure_is_not_reopened_and_bills_error_state(g, monkeypatch, stream):
    actions, bills = [], []
    db = SimpleNamespace(close=lambda: actions.append("db-close"))
    account = SimpleNamespace(id=7)
    source = Source([wire({"type": "response.output_text.delta", "delta": "partial"}),
                     ConnectionResetError("synthetic-private")])
    monkeypatch.setattr(g, "SessionLocal", lambda: db)
    for name, fn in {
        "pick": lambda *_a, **_k: account,
        "hold": lambda *_a: actions.append("hold"),
        "release": lambda *_a: actions.append("release"),
        "export_record": lambda *_a: {"key": "synthetic-only", "round_used": 0},
        "mark_used": lambda *_a: None, "sticky_set": lambda *_a: None,
        "inflight_of": lambda *_a: 1, "account_inflight_limit": lambda: 1,
    }.items():
        monkeypatch.setattr(g.xaccounts, name, fn)
    async def opened(_key, body):
        actions.append("open")
        return source, body
    monkeypatch.setattr(g, "_open_upstream", opened)
    monkeypatch.setattr(g, "_bill", lambda *_a, **kw: bills.append(kw))
    monkeypatch.setattr(g.observe, "start", lambda *_a, **_k: None)
    async def run():
        out = await g._forward(SimpleNamespace(headers={}, client=None), "/v1/responses",
            {"model": "synthetic", "stream": stream, "input": "synthetic task"}, mode="responses")
        if stream:
            raw = b"".join([part async for part in out.body_iterator])
            assert [error["code"] for error in errors(raw)] == ["upstream_transport_error"]
        else:
            assert out.status_code == 502 and json.loads(out.body)["error"]["code"] == "upstream_transport_error"
    asyncio.run(run())
    assert actions.count("open") == 1 and actions.count("release") == 1
    assert source.closes == 1 and bills[-1]["error"] == "upstream_transport_error"


REJECTED_PREFIXES = [
    wire({"type": "response.completed", "response": {"status": "failed"}}),
    b"data: not-json\n\n", b"data: []\n\n", b"data: \xff\n\n",
]


@pytest.mark.parametrize("prefix", REJECTED_PREFIXES)
def test_redteam_rejected_prefix_cannot_be_laundered_by_later_terminal(g, obs, monkeypatch, prefix):
    raw = prefix + wire(terminal())
    state = {}
    drained = g._drain(Source([raw]), response_state=state)
    result = g._aggregate(drained, {}, "responses", "synthetic", response_state=state)
    assert result.status_code == 502 and state["error_kind"] == "upstream_protocol_error"
    records = []
    monkeypatch.setattr(obs, "record", lambda kind, value: records.append((kind, value)))
    trace = obs.RequestTrace("synthetic redteam drain", mode="responses", stream=False)
    trace.feed_response(drained)
    trace.finish("http_error", http_status=502, error_kind=state["error_kind"])
    assert records[-1][1]["completed"] is False and records[-1][1]["terminal_received"] is False


@pytest.mark.parametrize("prefix", REJECTED_PREFIXES)
def test_redteam_observer_latches_protocol_rejection(obs, monkeypatch, prefix):
    records = []
    monkeypatch.setattr(obs, "record", lambda kind, value: records.append((kind, value)))
    trace = obs.RequestTrace("synthetic redteam direct", mode="responses", stream=True)
    trace.feed_response(prefix + wire(terminal()))
    trace.finish("error", error_kind="upstream_protocol_error")
    assert records[-1][1]["terminal_received"] is False and records[-1][1]["completed"] is False
    assert records[-1][1]["parse_errors"] >= 1


@pytest.mark.parametrize("prefix", [b": bad-utf8-\xff\n\n", b"unknown-field: bad-utf8-\xff\n\n"])
@pytest.mark.parametrize("mode", ["responses", "chat"])
def test_redteam_invalid_utf8_outside_data_is_still_a_protocol_failure(g, obs, monkeypatch, prefix, mode):
    records = []
    monkeypatch.setattr(obs, "record", lambda kind, value: records.append((kind, value)))
    trace = obs.RequestTrace("synthetic redteam line", mode=mode, stream=True)
    out, state, _, _ = collect(g, Source([prefix + wire(terminal())]), mode, observation=trace)
    assert [error["code"] for error in errors(out)] == ["upstream_protocol_error"]
    assert state.get("terminal_received") is False and records[-1][1]["completed"] is False


def test_redteam_legal_first_terminal_ignores_later_invalid_tail(obs, monkeypatch):
    records = []
    monkeypatch.setattr(obs, "record", lambda kind, value: records.append((kind, value)))
    trace = obs.RequestTrace("synthetic redteam first wins", mode="responses", stream=True)
    trace.feed_response(wire(terminal()) + b"data: not-json\n\n: bad-utf8-\xff\n\n")
    trace.finish("eof")
    assert records[-1][1]["completed"] is True and records[-1][1]["parse_errors"] == 0


@pytest.mark.parametrize("line", [b": synthetic\n", b"unknown-field: x\n"])
def test_redteam_comment_event_size_uses_the_same_bound(g, obs, monkeypatch, line):
    raw = line * 60 + b"\n" + wire(terminal())
    with pytest.raises(g._SSEProtocolError, match="size limit"):
        list(g._SSEDecoder(max_event_bytes=512).feed(raw, final=True))
    monkeypatch.setattr(obs, "MAX_EVENT_BYTES", 512)
    records = []
    monkeypatch.setattr(obs, "record", lambda kind, value: records.append((kind, value)))
    trace = obs.RequestTrace("synthetic redteam comment bound", mode="responses", stream=True)
    trace.feed_response(raw)
    trace.finish("error", error_kind="upstream_protocol_error")
    assert records[-1][1]["completed"] is False and records[-1][1]["terminal_received"] is False
    assert records[-1][1]["oversized_events"] >= 1
