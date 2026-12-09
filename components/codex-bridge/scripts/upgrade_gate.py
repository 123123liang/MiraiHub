"""Codex-only waiting bridge with transactional buffering and retry.

Design (2026-12-09 v3):

* Scope is Codex only: ``POST /v1/responses`` and ``POST /v1/chat/completions``.
  Every other path (admin UI, management API, other platforms) is refused here;
  those clients must keep talking to the gateway directly.
* Readiness is probed by a dedicated short-lived client. Waiting requests only
  observe a shared event; they never probe on their own.
* One connection per request, no shared pool, no global dispatch lock and no
  semaphore. AsyncClient construction is kept cheap (~0.4ms) with verify=False
  for the loopback HTTP backend; otherwise httpx builds a certifi SSLContext
  synchronously (~1.2-1.6s) and blocks the event loop.
* Responses are buffered completely before anything is sent to the client.
  If the upstream dies before a terminal event, the buffer is discarded and the
  same request is retried once the gateway is ready again. The client therefore
  sees exactly one complete response (no spliced or duplicated content).
* There is no artificial concurrency limit: ``max_active`` defaults to 5000.
* Waiting requests receive protocol heartbeat frames every few seconds.
* Safe knobs can be hot-reloaded from a JSON file (``WB_UPGRADE_CONFIG_FILE``)
  without restarting or dropping the in-memory queue.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import json
import logging
import os
import tempfile
import time
from pathlib import Path
import uuid

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

logger = logging.getLogger("codex_bridge")

READY_PATH = "/api/app/ready"
SERVICE_DRAINING_CODE = "service_draining"
AUTO_PATHS = ("/v1/responses", "/v1/chat/completions")
HOP = {
    b"connection", b"keep-alive", b"proxy-authenticate", b"proxy-authorization",
    b"te", b"trailer", b"transfer-encoding", b"upgrade",
}
RESPONSES_TERMINAL_EVENTS = {
    "response.completed", "response.failed", "response.incomplete",
    "response.cancelled", "error",
}
NOTICE = "\u7cfb\u7edf\u5347\u7ea7\u66f4\u65b0\u4e2d\uff0c\u8bf7\u7a0d\u5019"


# ---------------------------------------------------------------------------
# protocol helpers
# ---------------------------------------------------------------------------


def waiting_frame(path):
    """Protocol heartbeat while the request is buffered/waiting."""
    if path.endswith("/chat/completions"):
        payload = {
            "id": "chatcmpl-bridge-keepalive",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": "keepalive",
            "choices": [{"index": 0, "delta": {}, "finish_reason": None}],
        }
        return b"data: " + json.dumps(payload, separators=(",", ":")).encode() + b"\n\n"
    payload = {"type": "miraihub.waiting", "reason": "gateway_not_ready"}
    return b"data: " + json.dumps(payload, separators=(",", ":")).encode() + b"\n\n"


def error_frame(path, payload):
    """Protocol-shaped terminal error; never emits assistant content."""
    error = payload.get("error", payload) if isinstance(payload, dict) else {}
    if not isinstance(error, dict):
        error = {"message": str(error)}
    if path.endswith("/chat/completions"):
        body = {"error": error}
        return (b"data: " + json.dumps(body, ensure_ascii=False).encode() +
                b"\n\ndata: [DONE]\n\n")
    # Match the gateway's Responses failure terminal (response.failed with a
    # complete response object). Codex already handles this shape in normal
    # production; inventing an "event: error" shape risks a silent hang.
    response = {
        "id": "resp_bridge_error",
        "object": "response",
        "created_at": int(time.time()),
        "model": "unknown",
        "status": "failed",
        "output": [],
        "usage": None,
        "error": {
            "type": error.get("type") or "server_error",
            "code": error.get("code") or error.get("type") or "server_error",
            "message": error.get("message") or "Request failed",
        },
    }
    event = {"type": "response.failed", "response": response}
    return (b"event: response.failed\ndata: " +
            json.dumps(event, ensure_ascii=False).encode() + b"\n\n")


def _is_loopback(request):
    client = request.client
    host = getattr(client, "host", None) or ""
    return host in ("127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost")


def _json_error(message, code, status=503):
    return JSONResponse({"error": {"message": message, "code": code}},
                        status_code=status)


def _header_value(headers, name):
    wanted = name.lower()
    for key, value in headers:
        if key.lower() == wanted:
            return value
    return None


# ---------------------------------------------------------------------------
# readiness
# ---------------------------------------------------------------------------


class Readiness:
    """Dedicated readiness probe; never shares the forwarding path."""

    def __init__(self, backend, transport=None, interval=5.0, timeout=3.0):
        self.backend = backend.rstrip("/")
        self.transport = transport
        self.interval = max(1.0, float(interval))
        self.timeout = max(0.5, min(10.0, float(timeout)))
        self.ready = False
        self.probe_at = 0.0
        self.last_error = None
        self.probe_count = 0
        self.client = None
        self._event = asyncio.Event()
        self._force = asyncio.Event()
        self._probe_lock = asyncio.Lock()

    def health_fields(self):
        return {
            "gateway_ready": bool(self.ready),
            "probe_age_seconds": (max(0.0, time.monotonic() - self.probe_at)
                                  if self.probe_at else None),
            "probe_error": self.last_error,
            "probe_count": self.probe_count,
        }

    def invalidate(self):
        self.ready = False
        self._event.clear()
        self._force.set()

    def _new_client(self):
        # verify=False avoids httpx building a certifi SSLContext synchronously
        # (~1.2-1.6s on this host). The production backend is loopback HTTP;
        # HTTPS backends keep normal verification.
        return httpx.AsyncClient(
            transport=self.transport, trust_env=False,
            verify=self.backend.startswith("https://"),
            timeout=httpx.Timeout(self.timeout, connect=2.0),
            limits=httpx.Limits(max_connections=1,
                                max_keepalive_connections=0))

    async def start(self):
        return None

    async def aclose(self):
        return None

    async def probe_once(self, *, force=False):
        now = time.monotonic()
        if self.ready and self.probe_at and now - self.probe_at < (0.25 if force else 1.0):
            return self.ready
        # Single-flight: a gateway restart must not turn N waiting requests
        # into N simultaneous readiness probes against the starting gateway.
        async with self._probe_lock:
            now = time.monotonic()
            if self.ready and self.probe_at and now - self.probe_at < (0.25 if force else 1.0):
                return self.ready
            try:
                async with self._new_client() as client:
                    response = await client.get(self.backend + READY_PATH)
                payload = response.json()
                self.ready = (response.status_code == 200
                              and isinstance(payload, dict)
                              and payload.get("ready") is True)
                self.last_error = None if self.ready else "gateway_not_ready"
            except (httpx.HTTPError, ValueError, RuntimeError) as exc:
                self.ready = False
                self.last_error = type(exc).__name__ + ": " + str(exc)[:120]
            self.probe_at = time.monotonic()
            self.probe_count += 1
            if self.ready:
                self._event.set()
            else:
                self._event.clear()
            return self.ready

    async def probe_loop(self, stop_event):
        self.probe_loop_alive = True
        try:
            while not stop_event.is_set():
                try:
                    await self.probe_once(force=True)
                except Exception:  # noqa: BLE001 - never let the loop die silently
                    logger.exception("readiness probe loop error")
                    await asyncio.sleep(min(5.0, self.interval))
                try:
                    await asyncio.wait_for(self._force.wait(), timeout=self.interval)
                except asyncio.TimeoutError:
                    pass
                self._force.clear()
        finally:
            self.probe_loop_alive = False

    async def wait_ready(self, deadline):
        while not self._event.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(NOTICE)
            try:
                await asyncio.wait_for(self._event.wait(),
                                       timeout=min(0.5, remaining))
            except asyncio.TimeoutError:
                continue


# ---------------------------------------------------------------------------
# forwarding attempts
# ---------------------------------------------------------------------------


class RetryableFailure(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class FatalFailure(Exception):
    pass


class BodyTooLarge(Exception):
    pass


class UploadTimeout(Exception):
    pass


class BufferBudgetExceeded(Exception):
    pass


class BufferBudget:
    def __init__(self, limit):
        self.limit = max(64 * 1024 * 1024, int(limit))
        self.used = 0

    def reserve(self, size):
        if self.used + size > self.limit:
            raise BufferBudgetExceeded
        self.used += size

    def release(self, size):
        self.used = max(0, self.used - size)


class BufferedSpool(tempfile.SpooledTemporaryFile):
    """Spool whose bytes count against a bridge-wide budget."""

    def __init__(self, budget, max_size=1024 * 1024):
        super().__init__(max_size=max_size)
        self.budget = budget
        self.reserved = 0

    def write(self, data):
        self.budget.reserve(len(data))
        self.reserved += len(data)
        try:
            return super().write(data)
        except BaseException:
            self.budget.release(len(data))
            self.reserved -= len(data)
            raise

    def close(self):
        if self.reserved:
            self.budget.release(self.reserved)
            self.reserved = 0
        super().close()


@dataclass
class Attempt:
    status: int
    content_type: str
    body: object          # SpooledTemporaryFile positioned at 0
    sse: bool

    def close(self):
        try:
            self.body.close()
        except Exception:  # noqa: BLE001 - best effort
            pass


class StreamState:
    """Owns cleanup independently of whether the async generator ever started.

    Starlette does not aclose a StreamingResponse generator when the client
    disconnects before/while it is iterated. Release must therefore be owned by
    the response object and be idempotent.
    """

    def __init__(self, bridge, body, token=None):
        self.bridge = bridge
        self.body = body
        self.token = token
        self.task = None
        self.result = None
        self.released = False

    def release(self):
        if self.released:
            return
        self.released = True
        self.bridge.active = max(0, self.bridge.active - 1)
        if self.token is not None:
            self.bridge.active_started.pop(self.token, None)
        try:
            self.body.close()
        except Exception:  # noqa: BLE001
            pass
        task = self.task
        if task is None:
            return
        if not task.done():
            task.cancel()

        def close_result(done):
            try:
                result = done.result()
            except BaseException:  # noqa: BLE001 - cancelled/failed task
                return
            try:
                result.close()
            except Exception:  # noqa: BLE001
                pass

        if task.done():
            close_result(task)
        else:
            task.add_done_callback(close_result)


class SafeStreamingResponse(StreamingResponse):
    def __init__(self, *args, cleanup=None, **kwargs):
        self._cleanup = cleanup
        super().__init__(*args, **kwargs)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            if self._cleanup is not None:
                try:
                    self._cleanup()
                except Exception:  # noqa: BLE001
                    logger.exception("stream cleanup failed")


class Bridge:
    def __init__(self, backend, *, transport=None, heartbeat=3.0, max_wait=900.0,
                 max_active=5000, max_body=64 * 1024 * 1024,
                 max_response=512 * 1024 * 1024, max_attempts=3,
                 max_upload_idle=120.0, max_buffered_bytes=1024 ** 3,
                 probe_interval=5.0, probe_timeout=3.0, passthrough=None,
                 fast_fail_grace=1.5):
        self.backend = backend.rstrip("/")
        self.transport = transport
        self.heartbeat = max(1.0, float(heartbeat))
        self.max_wait = max(30.0, min(900.0, float(max_wait)))
        self.max_active = max(1, int(max_active))
        self.max_body = max(1024 * 1024, int(max_body))
        self.max_response = max(1024 * 1024, int(max_response))
        self.max_attempts = max(1, min(10, int(max_attempts)))
        self.max_upload_idle = max(5.0, min(300.0, float(max_upload_idle)))
        self.buffer_budget = BufferBudget(max_buffered_bytes)
        # Before the first SSE byte is sent we can still return the gateway's
        # real HTTP status (401/429/400). Give a fast gateway this long to
        # answer before we commit to a 200 SSE response.
        self.fast_fail_grace = max(0.2, min(10.0, float(fast_fail_grace)))
        # Release gate: while sealed, Codex requests keep waiting even when the
        # gateway is ready, so an operator can verify a new generation first.
        self.sealed = False
        self.sealed_at = None
        self.max_seal_seconds = 1800.0
        self.last_release_at = None
        self._retry_after = None
        self.readiness = Readiness(self.backend, transport,
                                   interval=probe_interval,
                                   timeout=probe_timeout)
        self.active = 0
        self.retrying = 0
        self.requests = 0
        self.last_error = None
        self.started_at = time.time()
        self.client = None
        self.client_generation = 0
        self.pool_resets = 0
        self.pool_failures = 0
        self.last_pool_reset_reason = None
        self.config_path = Path(os.getenv("WB_UPGRADE_CONFIG_FILE", ""))             if os.getenv("WB_UPGRADE_CONFIG_FILE") else None
        self.config_mtime = None
        self.config_generation = 0
        self.last_config_error = None
        self.active_started = {}
        self.last_dispatch_ok_at = None
        self.probe_loop_alive = False
        self.version = os.getenv("WB_UPGRADE_VERSION", "v3-dev-20261209")
        if passthrough is None:
            passthrough = os.getenv("WB_UPGRADE_PASSTHROUGH", "0").strip().lower() in (
                "1", "true", "yes", "on")
        self.passthrough = bool(passthrough)

    def reload_config(self):
        """Apply safe knobs from a JSON file; one stat per request, no restart."""
        if self.config_path is None:
            return
        try:
            mtime = self.config_path.stat().st_mtime
        except OSError:
            return
        if mtime == self.config_mtime:
            return
        self.config_mtime = mtime
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("config root must be an object")
        except (OSError, ValueError, UnicodeError) as exc:
            self.last_config_error = type(exc).__name__ + ": " + str(exc)[:120]
            logger.warning("config reload failed: %s", self.last_config_error)
            return
        changed = {}
        limits = {
            "max_active": (1, 5000), "max_attempts": (1, 10),
            "max_body": (1024 * 1024, 256 * 1024 * 1024),
            "max_response": (1024 * 1024, 512 * 1024 * 1024),
            "max_upload_idle": (5, 300),
            "max_wait": (30, 900), "heartbeat": (1, 30),
            "probe_interval": (1, 60),
        }
        for key, (low, high) in limits.items():
            if key not in data:
                continue
            try:
                value = float(data[key])
            except (TypeError, ValueError):
                continue
            if key in ("max_active", "max_attempts", "max_body", "max_response"):
                value = int(value)
            if key == "max_wait":
                value = max(low, min(high, value))
            else:
                value = max(low, min(high, value))
            if key == "probe_interval":
                self.readiness.interval = float(value)
            elif key == "max_active":
                self.max_active = int(value)
            else:
                setattr(self, key, value)
            changed[key] = value
        if changed:
            self.config_generation += 1
            self.last_config_error = None
            logger.info("config reloaded generation=%d values=%s",
                        self.config_generation, changed)

    def _new_forward_client(self):
        # Per-request connection: no shared pool to wedge (the 07:19 incident).
        # verify=False keeps construction at ~0.4ms instead of ~1.2-1.6s; the
        # production backend is loopback HTTP.
        return httpx.AsyncClient(
            transport=self.transport, trust_env=False,
            verify=self.backend.startswith("https://"),
            timeout=httpx.Timeout(connect=5.0, read=600.0, write=60.0,
                                  pool=10.0),
            limits=httpx.Limits(max_connections=1,
                                max_keepalive_connections=0))

    async def start(self):
        await self.readiness.start()

    async def aclose(self):
        await self.readiness.aclose()

    def pool_stats(self):
        return {"pool_connections": None, "pool_waiting": None}

    # -- request body -----------------------------------------------------

    async def _read_body(self, request):
        body = BufferedSpool(self.buffer_budget)
        total = 0
        iterator = request.stream().__aiter__()
        try:
            while True:
                try:
                    chunk = await asyncio.wait_for(
                        iterator.__anext__(), timeout=self.max_upload_idle)
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError as exc:
                    raise UploadTimeout("upload idle timeout") from exc
                total += len(chunk)
                if total > self.max_body:
                    raise BodyTooLarge(str(total))
                body.write(chunk)
        except BaseException:
            body.close()
            raise
        body.seek(0)
        return body

    # -- upstream ---------------------------------------------------------

    def _request_headers(self, request):
        headers = [(k, v) for k, v in request.headers.raw
                   if k.lower() not in HOP and k.lower() != b"accept-encoding"]
        headers.append((b"accept-encoding", b"identity"))
        return headers

    async def _forward_once(self, request, body, path, want_sse):
        headers = self._request_headers(request)
        url = self.backend + request.scope.get(
            "raw_path", request.url.path.encode("ascii")).decode("ascii")
        query = request.scope.get("query_string") or b""
        if query:
            url += "?" + query.decode("ascii")

        async def chunks():
            body.seek(0)
            while True:
                chunk = body.read(65536)
                if not chunk:
                    return
                yield chunk

        response = None
        spool = BufferedSpool(self.buffer_budget)
        total = 0
        try:
            async with self._new_forward_client() as client:
                outbound = client.build_request(
                    "POST", url, headers=headers, content=chunks())
                response = await client.send(outbound, stream=True)
                async for chunk in response.aiter_raw():
                    total += len(chunk)
                    if total > self.max_response:
                        raise FatalFailure("buffered response too large")
                    spool.write(chunk)
            spool.seek(0)
            status = response.status_code
            content_type = response.headers.get("content-type", "")
            sse = (want_sse and "text/event-stream" in content_type.lower())
            if status in (429, 502, 503, 504):
                head = spool.read(256 * 1024)
                spool.seek(0)
                self._retry_after = response.headers.get("retry-after")
                if status == 503 and self._is_service_draining(head, path):
                    raise RetryableFailure("service_draining")
                if status in (502, 503, 504):
                    # Gateway-side unavailability before generation; safe to
                    # replay because nothing was produced for the client.
                    raise RetryableFailure("gateway_%d" % status)
            if sse and not self._has_terminal(spool, path):
                raise RetryableFailure("incomplete_stream")
            return Attempt(status=status, content_type=content_type,
                           body=spool, sse=sse)
        except RetryableFailure:
            spool.close()
            raise
        except BufferBudgetExceeded:
            spool.close()
            raise FatalFailure("bridge buffer budget exceeded")
        except FatalFailure:
            spool.close()
            raise
        except httpx.HTTPError as exc:
            spool.close()
            raise RetryableFailure(type(exc).__name__) from exc
        except BaseException:
            spool.close()
            raise
        finally:
            if response is not None:
                try:
                    await response.aclose()
                except Exception:  # noqa: BLE001 - best effort
                    pass

    @staticmethod
    def _is_service_draining(raw, path):
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeError):
            return False
        error = value.get("error") if isinstance(value, dict) else None
        if not isinstance(error, dict):
            return False
        if (error.get("code") == SERVICE_DRAINING_CODE
                and error.get("type") == SERVICE_DRAINING_CODE):
            return True
        return (path.startswith("/v1/messages") and value.get("type") == "error"
                and error.get("type") == SERVICE_DRAINING_CODE)

    @staticmethod
    def _has_terminal(spool, path):
        """Inspect only the tail; a terminal event must be the last event.

        Scanning a whole 512MiB response line-by-line on the event loop was
        measured at seconds of stall, which is itself a bridge wedge. The tail
        contains the terminal if the stream is well-formed.
        """
        spool.seek(0, 2)
        size = spool.tell()
        spool.seek(max(0, size - 256 * 1024))
        data = spool.read()
        spool.seek(0)
        if path.endswith("/chat/completions"):
            lines = [line.strip() for line in data.splitlines() if line.strip()]
            return bool(lines) and lines[-1] == b"data: [DONE]"
        last_event = None
        for line in data.splitlines():
            if line.startswith(b"event:"):
                last_event = line[6:].strip().decode("ascii", "ignore")
            elif line.startswith(b"data:"):
                try:
                    value = json.loads(line[5:].strip())
                except (ValueError, UnicodeError):
                    continue
                if isinstance(value, dict) and isinstance(value.get("type"), str):
                    last_event = value["type"]
        return last_event in RESPONSES_TERMINAL_EVENTS

    async def wait_gate(self, deadline):
        """Block while the operator holds the release gate (bounded)."""
        while self.sealed:
            if (self.sealed_at is not None
                    and time.monotonic() - self.sealed_at > self.max_seal_seconds):
                logger.warning("release gate exceeded %.0fs; auto-releasing",
                               self.max_seal_seconds)
                self.release_gate(reason="auto-timeout")
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(NOTICE)
            await asyncio.sleep(min(0.5, remaining))

    def seal_gate(self, reason="operator"):
        self.sealed = True
        self.sealed_at = time.monotonic()
        logger.info("release gate sealed reason=%s", reason)

    def release_gate(self, reason="operator"):
        self.sealed = False
        self.sealed_at = None
        self.last_release_at = time.time()
        logger.info("release gate released reason=%s", reason)

    async def _forward_with_retry(self, request, body, path, deadline, want_sse):
        attempt = 0
        while True:
            await self.wait_gate(deadline)
            await self.readiness.wait_ready(deadline)
            attempt += 1
            try:
                result = await self._forward_once(request, body, path, want_sse)
                self.last_dispatch_ok_at = time.time()
                logger.info("dispatch ok path=%s attempt=%d status=%d",
                            path, attempt, result.status)
                return result
            except RetryableFailure as exc:
                self.retrying += 1
                self.last_error = "%s attempt=%d" % (exc.reason, attempt)
                logger.warning("dispatch retry path=%s attempt=%d reason=%s",
                               path, attempt, exc.reason)
                self.readiness.invalidate()
                self.pool_failures = 0
                # Probe immediately; the periodic loop may be up to
                # ``probe_interval`` away and a retry should not wait for it.
                await self.readiness.probe_once(force=True)
                # Connect-level failures are cheap and safe to retry: the
                # gateway never saw the request. Allow a deeper budget for
                # them so a recovery burst does not surface as a request
                # failure.
                limit = self.max_attempts
                if exc.reason.startswith(("Connect", "ReadTimeout", "gateway_")):
                    limit = max(limit, 8)
                if attempt >= limit:
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(NOTICE)
                # Exponential backoff with jitter, so a freshly recovered
                # gateway is not hit by the whole queue at once. The time
                # budget (not the attempt count) is the real bound.
                delay = min(5.0, 0.25 * (2 ** (attempt - 1)))
                delay += await self._retry_after_hint(exc.reason)
                delay = min(delay, remaining)
                await asyncio.sleep(delay * (1 + 0.25 * (attempt % 3)))

    async def _retry_after_hint(self, reason):
        value = self._retry_after
        self._retry_after = None
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            return 0.0
        return max(0.0, min(30.0, seconds))

    # -- response paths ---------------------------------------------------

    async def _stream(self, request, body, path, deadline, state, task=None):
        if task is None:
            task = asyncio.create_task(
                self._forward_with_retry(request, body, path, deadline, True))
        state.task = task
        result = None
        try:
            while not task.done():
                yield waiting_frame(path)
                await asyncio.wait({task}, timeout=self.heartbeat)
            try:
                result = await task
            except TimeoutError:
                yield error_frame(path, {"error": {
                    "message": NOTICE + "\uff0c\u7b49\u5f85\u8d85\u65f6\uff0c\u8bf7\u91cd\u8bd5",
                    "type": "system_upgrading", "code": "system_upgrading"}})
                return
            except RetryableFailure as exc:
                yield error_frame(path, {"error": {
                    "message": "gateway connection failed: %s" % exc.reason,
                    "type": "backend_connection_error",
                    "code": "backend_connection_error"}})
                return
            except FatalFailure as exc:
                yield error_frame(path, {"error": {
                    "message": str(exc), "type": "server_error",
                    "code": "bridge_error"}})
                return
            except Exception as exc:  # noqa: BLE001 - never leak internals
                yield error_frame(path, {"error": {
                    "message": "bridge error: %s" % type(exc).__name__,
                    "type": "server_error", "code": "bridge_error"}})
                return
            if result.status >= 400 or not result.sse:
                raw = result.body.read(256 * 1024)
                try:
                    payload = json.loads(raw)
                except (ValueError, UnicodeError):
                    payload = {"error": {"message": "backend returned HTTP %d" % result.status,
                                         "code": "backend_error"}}
                yield error_frame(path, payload if isinstance(payload, dict)
                                  else {"error": {"message": str(payload)}})
                return
            while True:
                chunk = result.body.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            state.result = result
            state.release()

    async def _non_stream(self, request, body, path, deadline):
        result = await self._forward_with_retry(request, body, path, deadline, False)
        try:
            content = result.body.read()
        finally:
            result.close()
        headers = {}
        if result.content_type:
            headers["content-type"] = result.content_type
        return Response(content=content, status_code=result.status,
                        headers=headers)

    async def _passthrough(self, request):
        """Transparent non-Codex proxy: no buffering, no readiness waiting."""
        body = await request.body()
        headers = [(k, v) for k, v in request.headers.raw
                   if k.lower() not in HOP and k.lower() != b"accept-encoding"]
        url = self.backend + request.scope.get(
            "raw_path", request.url.path.encode("ascii")).decode("ascii")
        query = request.scope.get("query_string") or b""
        if query:
            url += "?" + query.decode("ascii")
        client = self._new_forward_client()
        try:
            outbound = client.build_request(request.method, url, headers=headers,
                                            content=body)
            response = await client.send(outbound, stream=True)
        except BaseException:
            await client.aclose()
            raise

        async def stream():
            try:
                async for chunk in response.aiter_raw():
                    yield chunk
            finally:
                try:
                    await response.aclose()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    await client.aclose()
                except Exception:  # noqa: BLE001
                    pass
        response_headers = {
            k.decode("latin-1"): v.decode("latin-1")
            for k, v in response.headers.raw if k.lower() not in HOP
        }
        return StreamingResponse(stream(), status_code=response.status_code,
                                 headers=response_headers)

    # -- entry ------------------------------------------------------------

    async def handle(self, request):
        self.reload_config()
        path = request.url.path
        if path == "/__upgrade_health":
            age = (time.monotonic() - self.readiness.probe_at
                   if self.readiness.probe_at else None)
            payload = {
                "ok": bool(self.readiness.probe_loop_alive and age is not None
                            and age < max(15.0, 3 * self.readiness.interval)),
                "version": self.version,
                "active": self.active,
                "pending": self.active,
                "dispatch_active": self.active,
                "active_oldest_seconds": (round(time.monotonic() -
                                                 min(self.active_started.values()), 1)
                                          if self.active_started else 0.0),
                "last_dispatch_ok_at": self.last_dispatch_ok_at,
                "retry_total": self.retrying,
                "probe_loop_alive": self.readiness.probe_loop_alive,
                "max_active": self.max_active,
                "retrying": self.retrying,
                "requests": self.requests,
                "last_error": self.last_error,
                "uptime_seconds": round(time.time() - self.started_at, 1),
                "scope": list(AUTO_PATHS),
                "client_generation": self.client_generation,
                "pool_resets": self.pool_resets,
                "pool_failures": self.pool_failures,
                "last_pool_reset_reason": self.last_pool_reset_reason,
                "config_generation": self.config_generation,
                "config_path": str(self.config_path) if self.config_path else None,
                "last_config_error": self.last_config_error,
                "buffered_bytes": self.buffer_budget.used,
                "buffered_limit": self.buffer_budget.limit,
                "passthrough": self.passthrough,
                "sealed": self.sealed,
                "sealed_seconds": (round(time.monotonic() - self.sealed_at, 1)
                                   if self.sealed_at else 0.0),
                "last_release_at": self.last_release_at,
            }
            payload.update(self.pool_stats())
            payload.update(self.readiness.health_fields())
            return JSONResponse(payload)
        if path in ("/__bridge/seal", "/__bridge/release", "/__bridge/drain"):
            if not _is_loopback(request):
                return _json_error("loopback only", "forbidden", 403)
            if request.method != "POST":
                return _json_error("method not allowed", "method_not_allowed", 405)
            if path == "/__bridge/seal":
                self.seal_gate("http")
                return JSONResponse({"sealed": True})
            if path == "/__bridge/release":
                self.release_gate("http")
                return JSONResponse({"sealed": False})
            # drain: seal, then wait (bounded) for all in-flight work to finish
            self.seal_gate("drain")
            body = await request.body()
            try:
                timeout = float(json.loads(body).get("timeout", 60)) if body else 60.0
            except (ValueError, TypeError, AttributeError):
                timeout = 60.0
            timeout = max(1.0, min(300.0, timeout))
            deadline = time.monotonic() + timeout
            while self.active > 0 and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            drained = self.active == 0
            logger.info("drain requested drained=%s active=%d", drained, self.active)
            return JSONResponse({"sealed": True, "drained": drained,
                                 "active": self.active},
                                status_code=200 if drained else 409)
        if path == READY_PATH and request.method in ("GET", "HEAD"):
            ready = self.readiness.ready
            return JSONResponse({"ready": ready},
                                status_code=200 if ready else 503,
                                headers={"Cache-Control": "no-store"})
        if path not in AUTO_PATHS:
            if self.passthrough:
                return await self._passthrough(request)
            return _json_error("not bridged", "not_bridged", 404)
        if request.method != "POST":
            return _json_error("method not allowed", "method_not_allowed", 405)
        if self.active >= self.max_active:
            return _json_error("bridge active limit reached", "bridge_busy", 503)

        self.active += 1
        self.requests += 1
        token = object()
        self.active_started[token] = time.monotonic()
        streaming = False
        body = None
        try:
            body = await self._read_body(request)
        except BufferBudgetExceeded:
            self.active_started.pop(token, None)
            self.active = max(0, self.active - 1)
            return _json_error("bridge buffer budget exceeded", "bridge_busy", 503)
        except BodyTooLarge:
            self.active_started.pop(token, None)
            self.active = max(0, self.active - 1)
            return _json_error("request body too large", "request_too_large", 413)
        except UploadTimeout:
            self.active_started.pop(token, None)
            self.active = max(0, self.active - 1)
            return JSONResponse(
                {"error": {"message": "upload idle timeout",
                           "code": "upload_timeout"}},
                status_code=408, headers={"Connection": "close"})
        except BaseException:
            self.active_started.pop(token, None)
            self.active = max(0, self.active - 1)
            raise
        try:
            body.seek(0)
            try:
                payload = json.load(body)
            except (ValueError, UnicodeError):
                payload = {}
            body.seek(0)
            stream = bool(payload.get("stream")) if isinstance(payload, dict) else False
            deadline = time.monotonic() + self.max_wait
            if stream:
                streaming = True
                state = StreamState(self, body, token)
                task = asyncio.create_task(
                    self._forward_with_retry(request, body, path, deadline, True))
                state.task = task
                try:
                    early = await asyncio.wait_for(asyncio.shield(task),
                                                   timeout=self.fast_fail_grace)
                except asyncio.TimeoutError:
                    early = None
                except (TimeoutError, RetryableFailure, FatalFailure):
                    early = None
                if early is not None and early.status >= 400:
                    # No byte of the response was sent yet: preserve the real
                    # status code so clients can act on 401/429/4xx properly.
                    try:
                        payload = early.body.read(256 * 1024)
                    finally:
                        early.close()
                    state.release()
                    headers = {}
                    if early.content_type:
                        headers["content-type"] = early.content_type
                    return Response(content=payload, status_code=early.status,
                                    headers=headers)
                return SafeStreamingResponse(
                    self._stream(request, body, path, deadline, state, task=task),
                    cleanup=state.release,
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache",
                             "X-Accel-Buffering": "no"})
            try:
                return await self._non_stream(request, body, path, deadline)
            except TimeoutError:
                return _json_error(NOTICE, "system_upgrading", 503)
            except RetryableFailure as exc:
                return _json_error("gateway connection failed: %s" % exc.reason,
                                   "backend_connection_error", 502)
            except FatalFailure as exc:
                return _json_error(str(exc), "bridge_error", 502)
        finally:
            if not streaming:
                self.active_started.pop(token, None)
                try:
                    body.close()
                except Exception:  # noqa: BLE001
                    pass
                self.active = max(0, self.active - 1)


# ---------------------------------------------------------------------------
# application factory
# ---------------------------------------------------------------------------


def _env_float(name, default):
    try:
        return float(os.getenv(name, "") or default)
    except (TypeError, ValueError):
        return default


def _env_int(name, default):
    try:
        return int(os.getenv(name, "") or default)
    except (TypeError, ValueError):
        return default


def create_app(backend=None, *, transport=None, **options):
    backend = backend or os.getenv("WB_UPGRADE_BACKEND", "http://127.0.0.1:8791")
    options.setdefault("max_wait", _env_float("WB_UPGRADE_MAX_WAIT_SECONDS", 900))
    options.setdefault("heartbeat", _env_float("WB_UPGRADE_HEARTBEAT_SECONDS", 3))
    options.setdefault("max_active", _env_int("WB_UPGRADE_MAX_ACTIVE", 5000))
    options.setdefault("max_attempts", _env_int("WB_UPGRADE_MAX_ATTEMPTS", 3))
    options.setdefault("probe_interval",
                       _env_float("WB_UPGRADE_PROBE_INTERVAL_SECONDS", 5))
    options.setdefault("probe_timeout",
                       _env_float("WB_UPGRADE_PROBE_TIMEOUT_SECONDS", 3))
    options.setdefault("max_body",
                       _env_int("WB_UPGRADE_MAX_BODY_BYTES", 64 * 1024 * 1024))
    options.setdefault("max_upload_idle",
                       _env_float("WB_UPGRADE_UPLOAD_IDLE_SECONDS", 120))
    options.setdefault("max_response",
                       _env_int("WB_UPGRADE_MAX_RESPONSE_BYTES", 64 * 1024 * 1024))
    options.setdefault("max_buffered_bytes",
                       _env_int("WB_UPGRADE_MAX_BUFFERED_BYTES", 1024 ** 3))
    bridge = Bridge(backend, transport=transport, **options)

    @asynccontextmanager
    async def lifespan(app):
        await bridge.start()
        stop_event = asyncio.Event()
        probe_task = asyncio.create_task(bridge.readiness.probe_loop(stop_event))
        try:
            yield
        finally:
            stop_event.set()
            probe_task.cancel()
            await asyncio.gather(probe_task, return_exceptions=True)
            await bridge.aclose()

    app = Starlette(
        routes=[Route("/{path:path}", bridge.handle,
                      methods=["GET", "HEAD", "POST"])],
        lifespan=lifespan,
    )
    app.state.bridge = bridge
    return app


app = create_app()
