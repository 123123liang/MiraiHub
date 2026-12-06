"""P07 pre-open boundary and explicit reasoning contracts on the complete gateway."""
import asyncio
import copy
import io
import json
from types import SimpleNamespace

import pytest
from admin.platform.xingchi import gateway as g


def request_body(mode="chat", stream=False):
    body = {"model": "gpt-6.1-sol", "stream": stream,
            "reasoning": {"summary": "auto", "vendor_extension": {"keep": [0, False, None]}}}
    if mode == "chat":
        body["messages"] = [{"role": "user", "content": "synthetic"}]
    else:
        body["input"] = [{"type": "message", "role": "user",
                          "content": [{"type": "input_text", "text": "synthetic"}]}]
    return body


@pytest.fixture
def boundary(monkeypatch):
    events, sent = [], []
    monkeypatch.setenv("XINGCHI_COMPACT_MODE", "off")
    monkeypatch.setenv("XINGCHI_COMPACT_TURNS", "0")
    monkeypatch.delenv("XINGCHI_COMPACT_MODE_FILE", raising=False)
    monkeypatch.setattr(g, "SessionLocal", lambda: SimpleNamespace(close=lambda: events.append("db.close")))
    monkeypatch.setattr(g.observe, "start", lambda *a, **kw: None)
    monkeypatch.setattr(g.xaccounts, "pick", lambda *a, **kw: events.append("pick") or SimpleNamespace(id=7))
    monkeypatch.setattr(g.xaccounts, "export_record", lambda *a: {"key": "synthetic-never-network", "round_used": 0})
    for name in ("hold", "release", "mark_used", "sticky_set", "cooldown"):
        monkeypatch.setattr(g.xaccounts, name, lambda *a, _name=name, **kw: events.append(_name))
    monkeypatch.setattr(g.xaccounts, "inflight_of", lambda *a: 1)
    monkeypatch.setattr(g, "_bill", lambda *a, **kw: events.append("bill"))
    def forbidden(*a, **kw):
        events.append("open")
        raise AssertionError("unexpected upstream open")
    monkeypatch.setattr(g.client, "open_stream", forbidden)
    return events, sent


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("patch,param", [
    ({"messages": 17}, "messages"),
    ({"tools": 17}, "tools"),
    ({"stream": "yes"}, "stream"),
    ({"reasoning_effort": "high", "reasoning": {"effort": "low"}}, "reasoning_effort"),
    ({"reasoning_effort": []}, "reasoning_effort"),
    ({"future_option": {"SECRET": 1}}, "body.future_option"),
    ({"messages": [{"role": "user", "content": [{"type": "input_audio", "input_audio": {"data": "SECRET"}}]}]},
     "messages[0].content[0].type"),
])
def test_invalid_chat_returns_frozen_422_before_selection_and_open(boundary, patch, param, stream):
    events, _ = boundary
    body = {**request_body(stream=stream), **copy.deepcopy(patch)}
    original = copy.deepcopy(body)
    response = asyncio.run(g._forward(None, "/v1/chat/completions", body, mode="chat"))
    assert response.status_code == 422
    error = json.loads(response.body)["error"]
    assert error["code"] == "chat_conversion_unsupported"
    assert error["type"] == "invalid_request_error"
    assert error["param"] == param
    assert "SECRET" not in json.dumps(error)
    assert events == ["db.close"]
    assert body == original


@pytest.mark.parametrize("mode", ["responses", "chat"])
@pytest.mark.parametrize("stream", [False, True])
def test_both_endpoints_keep_input_and_explicit_reasoning_without_default(boundary, monkeypatch, mode, stream):
    events, sent = boundary
    body = request_body(mode, stream)
    original = copy.deepcopy(body)
    terminal = {"type": "response.completed", "response": {"id": "resp_synthetic",
        "object": "response", "status": "completed", "output": [],
        "usage": {"input_tokens": 1, "output_tokens": 0, "total_tokens": 1}}}
    def opened(path, prepared, key):
        events.append("open")
        sent.append(copy.deepcopy(prepared))
        return io.BytesIO(("data: " + json.dumps(terminal) + "\n\n").encode())
    monkeypatch.setattr(g.client, "open_stream", opened)
    async def run():
        result = await g._forward(None, "/v1/" + ("chat/completions" if mode == "chat" else "responses"), body, mode=mode)
        if stream:
            assert b"".join([part async for part in result.body_iterator])
        return result
    response = asyncio.run(run())
    assert response.status_code == 200
    assert len(sent) == 1
    assert sent[0]["reasoning"] == original["reasoning"]
    assert "effort" not in sent[0]["reasoning"]
    assert "reasoning_effort" not in sent[0]
    assert sent[0]["stream"] is (True if mode == "chat" else stream)
    assert body == original
    assert events.count("open") == events.count("release") == 1


@pytest.mark.parametrize("effort", ["HIGH", " high ", "xhigh"])
def test_explicit_effort_mapping_preserves_all_reasoning_fields_and_detaches(effort):
    body = request_body()
    body["reasoning_effort"] = effort
    original = copy.deepcopy(body)
    out = g.chat_to_responses(body)
    assert out["reasoning"] == {**original["reasoning"], "effort": effort.strip().lower()}
    out["reasoning"]["vendor_extension"]["keep"].append("changed")
    assert body == original


@pytest.mark.parametrize("reasoning", [{"effort": "high", "summary": "auto"},
    {"effort": "", "summary": "auto"}, "existing opaque choice", 0, []])
def test_frozen_reasoning_passthrough_without_top_effort_is_exact(reasoning):
    body = request_body()
    body["reasoning"] = copy.deepcopy(reasoning)
    original = copy.deepcopy(body)
    assert g.chat_to_responses(body)["reasoning"] == reasoning
    assert body == original


@pytest.mark.parametrize("reasoning", [{"effort": "HIGH"}, "high", [], 0])
def test_frozen_top_effort_conflict_uses_exact_existing_value(reasoning):
    body = {**request_body(), "reasoning": reasoning, "reasoning_effort": "HIGH"}
    original = copy.deepcopy(body)
    with pytest.raises(g._ChatConversionError) as raised:
        g.chat_to_responses(body)
    assert raised.value.param == "reasoning_effort"
    assert body == original


def test_chat_attempts_are_detached_from_prepared_input_and_each_other(boundary, monkeypatch):
    events, sent = boundary
    body = request_body()
    original = copy.deepcopy(body)
    def opened(path, prepared, key):
        sent.append(copy.deepcopy(prepared))
        if len(sent) == 1:
            prepared["reasoning"]["vendor_extension"]["keep"].append("first-attempt-only")
            prepared["input"][0]["content"][0]["text"] = "first-attempt-only"
            raise g.client.UpstreamError(401, "synthetic expired key")
        raise g.client.UpstreamError(400, "synthetic stop after inspection")
    monkeypatch.setattr(g.client, "open_stream", opened)
    response = asyncio.run(g._forward(None, "/v1/chat/completions", body, mode="chat"))
    assert response.status_code == 400
    assert len(sent) == 2 and sent[0] == sent[1]
    assert body == original
    assert events.count("hold") == events.count("release") == 2
    assert events.count("cooldown") == 1
    assert "mark_used" not in events and "sticky_set" not in events


@pytest.mark.parametrize("status,code,typ", [(400, "invalid_request", "invalid_request_error"),
    (503, "no_account", "api_error"), (502, "upstream_error", "api_error")])
def test_existing_error_shapes_are_unchanged_when_param_is_none(status, code, typ):
    response = g._err(status, code, "synthetic", typ=typ)
    assert response.status_code == status
    assert json.loads(response.body) == {"error": {"message": "synthetic", "type": typ, "code": code}}
    assert set(response.headers) == {"content-length", "content-type"}


def test_unknown_none_fields_follow_frozen_ignore_contract_and_unknown_values_fail():
    body = {**request_body(), "future_option": None}
    assert "future_option" not in g.chat_to_responses(body)
    body["future_option"] = False
    with pytest.raises(g._ChatConversionError) as raised:
        g.chat_to_responses(body)
    assert raised.value.param == "body.future_option"
