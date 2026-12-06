"""Admin SSE of process-local Xingchi counts; no SQL or upstream work here."""
from __future__ import annotations

import asyncio
import json
import time

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from admin.platform.xingchi.inflight_events import INFLIGHT_EVENTS
from admin.platform.xingchi.services import accounts
from admin.security import require_admin

router = APIRouter(prefix="/inflight")
COALESCE_SECONDS = 0.05
CHECK_SECONDS = 1.0
HEARTBEAT_SECONDS = 15.0
MAX_SECONDS = 30 * 60
SEND_TIMEOUT_SECONDS = 2.0


class InflightResponse(StreamingResponse):
    async def stream_response(self, send):
        async def bounded_send(message):
            await asyncio.wait_for(send(message), SEND_TIMEOUT_SECONDS)

        try:
            await super().stream_response(bounded_send)
        finally:
            await self.body_iterator.aclose()


def _draining():
    from admin.lifecycle import get_lifecycle
    return get_lifecycle().snapshot()["phase"] not in ("starting", "ready")


def _frame(event, payload):
    return "event: " + event + "\ndata: " + json.dumps(
        payload, separators=(",", ":")) + "\n\n"


async def inflight_frames(request):
    # The first iteration reserves a subscriber, not response construction.
    # Only the latest atomic snapshot is sampled; no delta history is retained.
    subscription = INFLIGHT_EVENTS.subscribe()
    if subscription is None:
        yield _frame("unavailable", {"retry": True})
        return
    started = last_sent = time.monotonic()
    revision = None
    try:
        while True:
            if _draining():
                yield _frame("draining", {"retry": False})
                return
            if await request.is_disconnected():
                return
            if time.monotonic() - started >= MAX_SECONDS:
                yield _frame("reauth", {})
                return
            subscription.arm()
            snapshot = accounts.inflight_snapshot()
            if snapshot["revision"] != revision:
                revision = snapshot["revision"]
                last_sent = time.monotonic()
                yield _frame("inflight", snapshot)
            elif time.monotonic() - last_sent >= HEARTBEAT_SECONDS:
                last_sent = time.monotonic()
                yield ": keepalive\n\n"
            try:
                await asyncio.wait_for(subscription.event.wait(), CHECK_SECONDS)
                await asyncio.sleep(COALESCE_SECONDS)
            except asyncio.TimeoutError:
                pass
    finally:
        subscription.close()


@router.get("/stream")
async def inflight_stream(request: Request, _: bool = Depends(require_admin)):
    return InflightResponse(inflight_frames(request), media_type="text/event-stream",
                            headers={"Cache-Control": "no-store",
                                     "X-Accel-Buffering": "no"})
