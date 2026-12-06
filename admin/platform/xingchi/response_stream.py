"""Strict, configuration-free Responses stream framing and terminal validation."""
from __future__ import annotations

import json

RESPONSE_TERMINALS = frozenset({
    "response.completed", "response.incomplete", "response.failed", "response.cancelled",
})
MAX_EVENT_BYTES = 1024 * 1024


class SSEProtocolError(ValueError):
    pass


def terminal_status(event: dict) -> str | None:
    """Return a validated terminal status; unknown string event types are native."""
    if not isinstance(event, dict) or not isinstance(event.get("type"), str):
        raise SSEProtocolError("upstream event type must be a string")
    kind = event["type"]
    if kind == "error":
        return "error"
    if kind not in RESPONSE_TERMINALS:
        return None
    response = event.get("response")
    expected = kind.removeprefix("response.")
    if not isinstance(response, dict) or response.get("status") != expected:
        raise SSEProtocolError("upstream terminal event and response status disagree")
    if expected in {"completed", "incomplete"} and response.get("error"):
        raise SSEProtocolError("upstream successful terminal contains an error")
    return expected


class SSEDecoder:
    """Incrementally decode data objects across UTF-8, CR/LF and read boundaries."""

    def __init__(self, *, max_event_bytes: int = MAX_EVENT_BYTES):
        self.buffer = bytearray()
        self.data: list[bytes] = []
        self.event_bytes = 0
        self.scan_from = 0
        self.skip_lf = False
        self.received_bytes = 0
        self.consumed_bytes = 0
        self.max_event_bytes = max_event_bytes

    def _dispatch(self):
        payload = b"\n".join(self.data)
        self.data.clear()
        self.event_bytes = 0
        if not payload.strip() or payload.strip() == b"[DONE]":
            return None
        try:
            event = json.loads(payload.decode("utf-8"))
        except (ValueError, UnicodeError) as exc:
            raise SSEProtocolError("upstream SSE contains invalid JSON/UTF-8") from exc
        if not isinstance(event, dict):
            raise SSEProtocolError("upstream SSE data must be an object")
        return event

    def _line(self, line: bytes):
        if not line:
            return self._dispatch()
        self.event_bytes += len(line) + 1
        if self.event_bytes > self.max_event_bytes:
            raise SSEProtocolError("upstream SSE event exceeds the size limit")
        try:
            line.decode("utf-8")
        except UnicodeError as exc:
            raise SSEProtocolError("upstream SSE contains invalid UTF-8") from exc
        if line.startswith(b"data:"):
            value = line[5:]
            self.data.append(value[1:] if value.startswith(b" ") else value)
        elif line == b"data":
            self.data.append(b"")
        return None

    def feed(self, chunk: bytes = b"", *, final: bool = False):
        for event, _end in self.feed_with_offsets(chunk, final=final):
            yield event

    def feed_with_offsets(self, chunk: bytes = b"", *, final: bool = False):
        """Yield objects with absolute wire ends, allowing first-terminal trimming."""
        self.buffer.extend(chunk)
        self.received_bytes += len(chunk)
        while self.buffer:
            if self.skip_lf:
                if self.buffer.startswith(b"\n"):
                    del self.buffer[:1]
                    self.consumed_bytes += 1
                self.skip_lf = False
                self.scan_from = 0
                if not self.buffer:
                    break
            lf = self.buffer.find(b"\n", self.scan_from)
            cr = self.buffer.find(b"\r", self.scan_from)
            ends = [i for i in (lf, cr) if i >= 0]
            if not ends:
                self.scan_from = len(self.buffer)
                break
            end = min(ends)
            is_cr = self.buffer[end] == 13
            line = bytes(self.buffer[:end])
            del self.buffer[:end + 1]
            self.consumed_bytes += end + 1
            self.skip_lf = is_cr
            self.scan_from = 0
            event = self._line(line)
            if event is not None:
                if is_cr and self.buffer.startswith(b"\n"):
                    del self.buffer[:1]
                    self.consumed_bytes += 1
                    self.skip_lf = False
                yield event, self.consumed_bytes
        if len(self.buffer) + self.event_bytes > self.max_event_bytes:
            raise SSEProtocolError("upstream SSE event exceeds the size limit")
        if final:
            if self.buffer:
                line = bytes(self.buffer)
                self.buffer.clear()
                self.consumed_bytes += len(line)
                event = self._line(line)
                if event is not None:
                    yield event, self.consumed_bytes
            event = self._dispatch()
            if event is not None:
                yield event, self.consumed_bytes
