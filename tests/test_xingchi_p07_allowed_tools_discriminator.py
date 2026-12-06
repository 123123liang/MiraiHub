"""Named regression for the independently witnessed nested discriminator loss."""
import asyncio
import copy
import json
from types import SimpleNamespace

import pytest
from admin.platform.xingchi import gateway as g


def selection(mode="required", *, marker="missing"):
    nested = {"mode": mode, "tools": [{"type": "function", "function": {"name": "f"}}]}
    if marker != "missing":
        nested["type"] = marker
    return {"type": "allowed_tools", "allowed_tools": nested}


@pytest.mark.parametrize("marker", ["missing", None, "allowed_tools"])
@pytest.mark.parametrize("mode", ["auto", "required"])
def test_allowed_tools_nested_type_absent_none_or_matching_remains_accepted(marker, mode):
    body = {"messages": [{"role": "user", "content": "synthetic"}],
            "tool_choice": selection(mode, marker=marker)}
    original = copy.deepcopy(body)
    assert g.chat_to_responses(body)["tool_choice"] == {"type": "allowed_tools",
        "mode": mode, "tools": [{"type": "function", "name": "f"}]}
    assert body == original


@pytest.mark.parametrize("mode", ["auto", "required"])
def test_allowed_tools_flat_outer_discriminator_semantics_remain_accepted(mode):
    body = {"messages": [{"role": "user", "content": "synthetic"}],
        "tool_choice": {"type": "allowed_tools", "mode": mode,
            "tools": [{"type": "function", "function": {"name": "f"}}]}}
    original = copy.deepcopy(body)
    assert g.chat_to_responses(body)["tool_choice"] == {"type": "allowed_tools",
        "mode": mode, "tools": [{"type": "function", "name": "f"}]}
    assert body == original


@pytest.mark.parametrize("invalid_type", ["future", "function", "", False, 0, [], {}, ["allowed_tools"]])
@pytest.mark.parametrize("stream", [False, True])
def test_allowed_tools_nonnull_invalid_nested_type_returns_422_before_selection(monkeypatch, invalid_type, stream):
    body = {"messages": [{"role": "user", "content": "synthetic"}],
        "stream": stream, "tool_choice": selection(marker=copy.deepcopy(invalid_type))}
    original = copy.deepcopy(body)
    with pytest.raises(g._ChatConversionError) as raised:
        g.chat_to_responses(body)
    assert raised.value.param == "tool_choice.allowed_tools.type"
    assert body == original
    events = []
    monkeypatch.setattr(g, "SessionLocal", lambda: SimpleNamespace(close=lambda: events.append("db.close")))
    def forbidden(*args, **kwargs):
        events.append("forbidden-side-effect")
        raise AssertionError("invalid nested type must fail before account selection or upstream open")
    for name in ("pick", "hold", "release", "cooldown", "mark_used", "sticky_set"):
        monkeypatch.setattr(g.xaccounts, name, forbidden)
    monkeypatch.setattr(g.client, "open_stream", forbidden)
    monkeypatch.setattr(g, "_bill", forbidden)
    result = asyncio.run(g._forward(None, "/v1/chat/completions", body, mode="chat"))
    assert result.status_code == 422
    error = json.loads(result.body)["error"]
    assert error["code"] == "chat_conversion_unsupported"
    assert error["type"] == "invalid_request_error"
    assert error["param"] == "tool_choice.allowed_tools.type"
    assert events == ["db.close"]
    assert body == original
