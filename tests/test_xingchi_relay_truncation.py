"""上游分块尾缺失时，已经收到的字节必须照常下发。

`resp.readline()` 在 chunked 编码缺尾部时会抛 `http.client.IncompleteRead`
（携带已经读到的 `.partial`）。`_relay()` 原来没有接这个异常，于是：

* 部分响应已经发给客户端；
* 生成器抛出异常 → ASGI 中断连接；
* 客户端拿到的是「连接被重置」，而不是已解析出来的内容。

修复后：把 `.partial` 交给原有的透传/翻译路径处理一次，然后按 EOF 收尾。
"""
from __future__ import annotations

import asyncio
import http.client

from admin.platform.xingchi.gateway import _relay

_HEAD = b'data: {"type": "response.output_text.delta", "delta": "hi"}\n\n'
_TAIL = (b'data: {"type": "response.completed", '
         b'"response": {"status": "completed", "output": []}}\n\n')


class _TruncatedResponse:
    """第一次正常给一行，第二次抛 IncompleteRead（带 partial），之后 EOF。"""

    def __init__(self, partial: bytes = _TAIL) -> None:
        self.partial = partial
        self.calls = 0
        self.closed = False

    def readline(self) -> bytes:
        self.calls += 1
        if self.calls == 1:
            return _HEAD
        if self.calls == 2:
            raise http.client.IncompleteRead(self.partial, 4096)
        return b""

    def close(self) -> None:
        self.closed = True


def _collect(mode: str) -> tuple[bytes, _TruncatedResponse]:
    response = _TruncatedResponse()

    async def run() -> bytes:
        chunks = [chunk async for chunk in _relay(response, mode=mode, model="gpt-test")]
        return b"".join(chunks)

    return asyncio.run(run()), response


def test_incomplete_read_keeps_bytes_already_received():
    data, response = _collect("responses")
    assert b"response.output_text.delta" in data
    # partial 里的内容也要透传，而不是丢掉
    assert b"response.completed" in data
    assert response.closed is True


def test_incomplete_read_does_not_raise_in_chat_mode():
    data, response = _collect("chat")
    assert isinstance(data, bytes)
    assert response.closed is True
