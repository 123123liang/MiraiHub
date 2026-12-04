"""星驰请求观测切片：只验 `observe.py` 本身，不连网、不连库。

用例依赖模块级 `from admin.platform.xingchi import observe`：把
`admin/platform/xingchi/observe.py` 移走后本文件连收集都过不了（红），
这就是「观测代码缺失时用例会失败」的保证。
"""
from __future__ import annotations

import json

import pytest

from admin.platform.xingchi import observe


def _records(directory) -> list[dict]:
    paths = sorted(directory.glob("observe-*.jsonl"))
    assert paths, "没有落盘任何观测记录"
    lines = [line for path in paths
             for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


@pytest.fixture()
def observe_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("XINGCHI_OBSERVE", "1")
    monkeypatch.setenv("XINGCHI_OBSERVE_DIR", str(tmp_path))
    return tmp_path


def test_trace_lands_one_json_line_per_record(observe_dir):
    trace = observe.start("sk-session-abc", mode="responses", stream=True)
    assert trace is not None
    payload = {"model": "gpt-6.1-sol", "tools": 2,
               "body": observe.body_stats([
                   {"type": "message", "role": "user",
                    "content": [{"type": "input_text", "text": "hi"}]}])}
    assert observe.safe(trace, "request", payload) is None
    assert observe.safe(trace, "attempt") is None
    assert observe.safe(trace, "feed_line",
                        b'data: {"type":"response.completed","response":'
                        b'{"status":"completed","usage":{"input_tokens":3}}}\n\n') is None
    assert observe.safe(trace, "finish", "eof", http_status=200) is None
    assert observe.flush(5.0) is True

    records = _records(observe_dir)
    assert [record["kind"] for record in records] == ["request", "response"]
    request, response = records
    assert request["trace"] == response["trace"] == trace.trace_id
    assert request["mode"] == "responses" and request["stream"] is True
    assert request["schema"] == 3 and request["request_record"] == 1
    assert request["body"]["items"] == 1
    assert request["body"]["types"] == {"message": 1}
    assert "model_hash" in request and "model" not in request
    assert response["status"] == "completed" and response["close_reason"] == "eof"
    assert response["http_status"] == 200 and response["attempts"] == 1
    assert response["events"] == 1 and response["usage"] == {"input_tokens": 3}
    assert response["completed"] is True and response["terminal_received"] is True
    # 会话 key 只以 hash 出现，原文（含请求体文本）不得落盘
    assert request["session_hash"] == trace.session_hash != "sk-session-abc"
    dumped = json.dumps(records, ensure_ascii=False)
    assert "sk-session-abc" not in dumped and "gpt-6.1-sol" not in dumped


def test_safe_swallows_bad_event_names_and_oversized_fields(observe_dir):
    trace = observe.start("sk-safe", mode="responses", stream=False)
    # 非法事件名 / 空观测对象：getattr 之类的异常必须被 safe 吞掉
    assert observe.safe(trace, "no_such_event") is None
    assert observe.safe(None, "request", {}) is None
    assert observe.safe(trace, "finish", "eof", bad_keyword=1) is None  # 也不行，但不应抛

    long_value = "x" * 100000
    assert observe.safe(trace, "request", {
        "status": long_value, "error_kind": long_value,
        "http_status": 10 ** 30, "bytes": -1, "ttfb_ms": 3.5,
        "transport_stage": "bogus",
        "body": {"items": long_value, "chars": long_value,
                 "types": {"message": long_value}},
    }) is None
    observe.safe(trace, "finish", "eof", http_status=200, error_kind=long_value)
    assert observe.flush(5.0) is True

    records = _records(observe_dir)
    request = next(record for record in records if record["kind"] == "request")
    assert request["status"] == "x" * 128          # 字符串按 128 截断
    assert request["http_status"] == 10 ** 15      # 超大数值按上限截断
    assert "bytes" not in request                  # 负数非法 → 整字段丢弃
    assert request["ttfb_ms"] == 3.5               # 合法浮点保留
    assert request["transport_stage"] == "other"   # 非白名单阶段归一化
    assert request["body"]["types"] == {} and "items" not in request["body"]
    assert len(request["error_kind"]) == 128
    assert [record["kind"] for record in records] == ["request", "response"]


def test_transport_error_keeps_only_class_and_stage(observe_dir):
    trace = observe.start("sk-transport", mode="responses", stream=True)
    exc = ConnectionResetError(
        "upstream https://api.example.com/v1/responses?token=SECRET leaked body")
    exc.reason = RuntimeError("SOCKS tunnel closed; SECRET in text")
    assert observe.safe(trace, "transport_error", exc, stage="read") is None
    assert observe.safe(trace, "finish", "error", http_status=502) is None

    # 非白名单阶段归一化成 other；没有异常对象时也不补 exception 字段
    other = observe.start("sk-transport-2", mode="responses", stream=False)
    observe.safe(other, "transport_error", None, stage="weird")
    observe.safe(other, "finish", "eof", http_status=200)
    assert observe.flush(5.0) is True

    response, fallback = [record for record in _records(observe_dir)
                          if record["kind"] == "response"]
    assert response["transport_errors"] == 1
    assert response["transport_stage"] == "read"
    assert response["transport_exception"] == "ConnectionResetError"
    assert response["transport_cause"] == "RuntimeError"
    assert response["transport_after_bytes"] is False
    assert response["status"] == "error" and response["http_status"] == 502
    assert fallback["transport_stage"] == "other"
    assert "transport_exception" not in fallback

    dumped = json.dumps([response, fallback], ensure_ascii=False)
    for leaked in ("api.example.com", "SECRET", "leaked body", "token",
                   "SOCKS", "upstream "):
        assert leaked not in dumped
