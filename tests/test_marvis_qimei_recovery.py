"""Synthetic request identities and temporary state; no live endpoints or SDK."""
from __future__ import annotations

import ast
import asyncio
import importlib
import importlib.util
import io
import json
import logging
from pathlib import Path
import secrets
import sys
import threading
import time
import types
import urllib.error

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
CORE = ROOT / "admin/platform/marvis/core"
A, B = "A" * 32, "B" * 32
Q1, Q2, Q3 = (value * 24 + "3000" + value * 8 for value in "abc")
STAMP = "2026-01-01T00:00:00Z"


def entry(*owners):
    return {"owners": list(owners), "real": True, "source": "synthetic",
            "created_at": STAMP, "last_rotated": STAMP, "last_used_at": None}


@pytest.fixture
def env(tmp_path, monkeypatch):
    for key in ("QIMEI_SNAPSHOT_PATH", "QIMEI_TABLE_PATH", "QIMEI_POOL_PATH",
                "QIMEI_GEN_URL", "QIMEI_GEN_CMD", "QIMEI_GEN_INPROCESS",
                "QIMEI_PYTHON_GENERATOR_ENABLED", "MARVIS_QIMEI36",
                "MARVIS_USKEY_FORCE_SIDECAR", "QIMEI_MANAGED_IDENTITY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("QIMEI_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("MIRAIHUB_QIMEI_AUTOROTATE", "1")
    monkeypatch.setenv("MARVIS_USKEY_BACKEND", "mint")
    name = "qimei_recovery_test_" + secrets.token_hex(8)
    package = types.ModuleType(name)
    package.__path__ = [str(CORE)]
    monkeypatch.setitem(sys.modules, name, package)
    qa = importlib.import_module(name + ".qimei_assign")
    recovery = importlib.import_module(name + ".qimei_recovery")
    endpoints = importlib.import_module(name + ".endpoints")
    client = importlib.import_module(name + ".client")
    cache = importlib.import_module(name + ".uskey_cache")
    monkeypatch.setattr(cache, "_CACHE_PATH", str(tmp_path / "signing-observation.json"))
    monkeypatch.setattr(cache, "_ensure_flusher", lambda: None)
    service = recovery.Recovery(clock=lambda: 1800000000.0, generator=lambda: Q2, autostart=False)
    monkeypatch.setattr(recovery, "_DEFAULT", service)
    monkeypatch.setattr(client, "conversation_id_for", lambda *_args: "synthetic-conversation")
    monkeypatch.setattr(client, "note_sentinel", lambda *_args, **_kwargs: None)
    admin = types.ModuleType("admin")
    admin.__path__ = [str(ROOT / "admin")]
    monkeypatch.setitem(sys.modules, "admin", admin)
    dispatch = types.ModuleType("admin.upstream_dispatch")
    dispatch.before_send_sync = lambda *_: None
    monkeypatch.setitem(sys.modules, "admin.upstream_dispatch", dispatch)
    lifecycle = importlib.import_module("admin.lifecycle").Lifecycle()
    lifecycle.mark_ready()
    service.lifecycle = lifecycle
    (tmp_path / "qimei_table.json").write_text(json.dumps({A: Q1, B: Q1}), encoding="utf-8")
    (tmp_path / "qimei_pool.json").write_text(json.dumps({Q1: entry(A, B)}), encoding="utf-8")
    value = types.SimpleNamespace(qa=qa, recovery=recovery, endpoints=endpoints, client=client,
                                  service=service, lifecycle=lifecycle, root=tmp_path, name=name)
    yield value
    cache.flush_pending()


def token(env, uid=A):
    acct = {"openid": uid, "guid": "synthetic-guid"}
    started = env.service.begin(acct)
    headers = env.endpoints.llm_headers(acct, conversation_id="synthetic-conversation",
                                        response_id="synthetic-response", model="main-auto")
    bound = env.service.bind(started, headers)
    assert bound is not None
    return bound, headers


def queue(env):
    for _ in range(3):
        observed, _ = token(env)
        env.service.failure(observed, '{"error":{"code":4100404}}')
    assert len(env.service.jobs) == 1


def test_legacy_recovery_commits_one_binding_and_next_signature_reads_it(env):
    before = env.qa.load_state()
    queue(env)
    assert env.service.run_next()
    assert env.service.last_result == "rotated"
    after = env.qa.load_state()
    assert after.table == {A: Q2, B: Q1}
    assert after.pool[Q1] == {**before.pool[Q1], "owners": [B]}
    _, headers = token(env)
    extension = json.loads(headers["Ual-Access-MarvisExt"])
    local = importlib.import_module(env.name + ".uskey_local")
    signed = local.decode_uskey(extension["uskey"])["tlv"]
    assert extension["qimei36"] == Q2
    assert signed[local.OFF_QIMEI1:local.OFF_QIMEI1 + 18].hex() == Q2
    assert signed[local.OFF_QIMEI2:local.OFF_QIMEI2 + 18].hex() == Q2
    ledger = env.recovery._load_ledger(after, 1800000000.0)
    assert ledger["attempts"] == 1 and ledger["pending"] is None
    assert ledger["cooldowns"][A]["qimei"] == Q2


@pytest.mark.parametrize("payload", ["risk control", "<html>4100404</html>",
    '{"message":"4100404"}', '{"code":4100406}', '{"code":4100403}',
    '{"code":true}', '{"code":4100404.0}', '{"code":4100404,"code":403}',
    '<html>{"code":4100404}</html>'])
def test_only_exact_structured_recovery_code_counts(env, payload):
    for _ in range(4):
        observed, _ = token(env)
        env.service.failure(observed, payload)
    assert env.service.jobs == [] and env.service.hits == {}


def test_duplicate_request_and_old_generation_cannot_trigger_new_rotation(env):
    observed, _ = token(env)
    for _ in range(4):
        env.service.failure(observed, {"code": "4100404"})
    assert env.service.jobs == []
    queue(env)
    env.service.run_next()
    env.service.failure(observed, {"code": 4100404})
    assert env.service.jobs == []


@pytest.mark.parametrize("value", ["", Q1, "invalid", None])
def test_failed_generation_keeps_binding_and_uses_retry_budget(env, value):
    env.service.generator = lambda: value
    before = (env.root / "qimei_table.json").read_bytes()
    queue(env)
    env.service.run_next()
    assert env.service.last_result == "failed"
    assert (env.root / "qimei_table.json").read_bytes() == before
    ledger = env.recovery._load_ledger(env.qa.load_state(), 1800000000.0)
    assert ledger["attempts"] == 1 and A not in ledger["cooldowns"]
    restarted = env.recovery.Recovery(clock=env.service.clock, generator=lambda: Q2,
                                     autostart=False, lifecycle=env.lifecycle)
    observed, _ = token(env)
    assert restarted.recover(observed) == "retry_backoff"


def test_snapshot_recovery_preserves_metadata_and_other_owner(env, monkeypatch):
    path = env.root / "snapshot.json"
    monkeypatch.setenv("QIMEI_SNAPSHOT_PATH", str(path))
    support = env.qa._snapshot_support()
    original_sync = support._fsync_directory
    def sync_owned(directory):
        if Path(directory).is_relative_to(env.root):
            original_sync(directory)
    # Existing ancestors outside this test's owned tree are not mutable test inputs.
    monkeypatch.setattr(support, "_fsync_directory", sync_owned)
    env.qa._snapshot_support().write_snapshot(path, table={A: Q1, B: Q1},
        pool={Q1: entry(A, B)}, expected_revision=0, metadata={"synthetic": {"keep": True}})
    queue(env)
    env.service.run_next()
    assert env.service.last_result == "rotated"
    state = env.qa.load_state()
    assert state.table == {A: Q2, B: Q1} and state.pool[Q1]["owners"] == [B]
    assert state.metadata["synthetic"] == {"keep": True}
    assert state.metadata[env.recovery.METADATA_KEY]["attempts"] == 1


def _generator_helpers():
    spec = importlib.util.spec_from_file_location("qimei_recovery_generator_helpers",
        ROOT / "tests/test_marvis_qimei_generate.py")
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    return helper


def test_default_python_route_runs_real_protocol_with_only_http_transport_replaced(env, monkeypatch):
    helper = _generator_helpers()
    config = env.root / "generator.json"
    config.write_text(json.dumps(helper._config()), encoding="utf-8")
    monkeypatch.setenv("QIMEI_PYTHON_GENERATOR_CONFIG", str(config))
    requests = []
    async def send(_client, request, **_kwargs):
        decoded = helper._decode_request(request)
        requests.append(decoded)
        return httpx.Response(200, stream=helper.RawStream(helper._response(decoded[1], decoded[2], Q2)), request=request)
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    env.service.generator = None
    queue(env)
    env.service.run_next()
    assert env.service.last_result == "rotated" and len(requests) == 1
    _, headers = token(env)
    assert json.loads(headers["Ual-Access-MarvisExt"])["qimei36"] == Q2


def test_explicit_routes_and_disable_are_preserved(env, monkeypatch):
    calls = []
    monkeypatch.setattr(env.qa, "_http_generate", lambda *_: calls.append("http") or Q2)
    monkeypatch.setattr(env.qa, "_inprocess_generate", lambda *_: calls.append("python") or Q2)
    monkeypatch.setenv("QIMEI_GEN_URL", "https://generator.example.invalid/qimei")
    assert env.qa.generate_real_qimei() == Q2 and calls == ["http"]
    monkeypatch.delenv("QIMEI_GEN_URL")
    assert env.qa.generate_real_qimei() == Q2 and calls == ["http", "python"]
    monkeypatch.setenv("QIMEI_GEN_INPROCESS", "0")
    with pytest.raises(env.qa.QimeiGenError):
        env.qa.generate_real_qimei()
    monkeypatch.setenv("MIRAIHUB_QIMEI_AUTOROTATE", "0")
    assert env.service.begin({"openid": A}) is None


def test_explicit_command_preserves_the_subprocess_contract(env, monkeypatch):
    command = env.root / "generator.sh"
    command.write_text("synthetic", encoding="utf-8")
    monkeypatch.setenv("QIMEI_GEN_CMD", str(command))
    monkeypatch.setenv("QIMEI_GEN_SHELL", "synthetic-shell")
    monkeypatch.setenv("QIMEI_GEN_SUDO", "0")
    calls = []
    class Process:
        returncode = 0
        def communicate(self, *, timeout):
            calls.append(timeout)
            return Q2, ""
    def popen(argv, **kwargs):
        calls.append((argv, kwargs))
        return Process()
    monkeypatch.setattr(env.qa.subprocess, "Popen", popen)
    mac = "02:11:22:33:44:55"
    assert env.qa.generate_real_qimei(mac=mac) == Q2
    argv, kwargs = calls[0]
    assert argv[:4] == ["synthetic-shell", str(command), mac, "4455"]
    assert 8801 <= int(argv[4]) < 8900 and 60 <= int(argv[5]) < 120
    assert kwargs == {"stdout": env.qa.subprocess.PIPE, "stderr": env.qa.subprocess.PIPE,
                      "text": True, "start_new_session": True}
    assert calls[1] == env.qa._gen_timeout()


@pytest.mark.parametrize("key,value", [("QIMEI_MANAGED_IDENTITY", "1"),
    ("MARVIS_USKEY_BACKEND", "remote"), ("MARVIS_USKEY_FORCE_SIDECAR", "1"),
    ("MARVIS_QIMEI36", Q3)])
def test_incompatible_signing_modes_do_not_begin_recovery(env, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    assert env.service.begin({"openid": A}) is None
    assert env.service.jobs == [] and env.lifecycle.snapshot()["active_jobs"] == 0


@pytest.mark.parametrize("snapshot", [False, True])
def test_writer_lock_timeout_and_recovery_budget_are_bounded(env, monkeypatch, snapshot):
    if snapshot:
        path = env.root / "snapshot.json"
        support = env.qa._snapshot_support()
        original_sync = support._fsync_directory
        monkeypatch.setattr(support, "_fsync_directory", lambda directory:
            original_sync(directory) if Path(directory).is_relative_to(env.root) else None)
        support.write_snapshot(path, table={A: Q1, B: Q1}, pool={Q1: entry(A, B)},
                               expected_revision=0)
        monkeypatch.setenv("QIMEI_SNAPSHOT_PATH", str(path))
    original = env.qa._locked
    entered, release = threading.Event(), threading.Event()
    errors = []
    def hold():
        try:
            with original(env.root):
                entered.set()
                release.wait(2)
        except Exception as exc:
            errors.append(type(exc).__name__)
    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert entered.wait(1)
        started = time.monotonic()
        with pytest.raises(env.qa.QimeiPoolError, match="lock timed out"):
            with original(env.root, timeout=0.03):
                pytest.fail("contended writer lock acquired")
        assert time.monotonic() - started < 1
    finally:
        release.set()
        holder.join(2)
    assert not errors and not holder.is_alive()
    lock_path = (env.root / ".snapshot.json.lock") if snapshot else (env.root / env.qa.STATE_LOCK_NAME)
    fd = env.qa.os.open(lock_path, env.qa.os.O_CREAT | env.qa.os.O_RDWR, 0o600)
    try:
        if env.qa.msvcrt is not None:
            env.qa.msvcrt.locking(fd, env.qa.msvcrt.LK_NBLCK, 1)
        else:
            env.qa.fcntl.flock(fd, env.qa.fcntl.LOCK_EX | env.qa.fcntl.LOCK_NB)
        started = time.monotonic()
        with pytest.raises(env.qa.QimeiPoolError, match="lock timed out"):
            with original(env.root, timeout=0.03):
                pytest.fail("contended OS writer lock acquired")
        assert time.monotonic() - started < 1
    finally:
        if env.qa.msvcrt is not None:
            env.qa.os.lseek(fd, 0, env.qa.os.SEEK_SET)
            env.qa.msvcrt.locking(fd, env.qa.msvcrt.LK_UNLCK, 1)
        else:
            env.qa.fcntl.flock(fd, env.qa.fcntl.LOCK_UN)
        env.qa.os.close(fd)
    observed, _ = token(env)
    budgets = []
    def bounded(directory, *, timeout=None):
        budgets.append(timeout)
        return original(directory, timeout=timeout)
    monkeypatch.setattr(env.qa, "_locked", bounded)
    assert env.service.recover(observed) == "rotated"
    assert budgets == [5]


@pytest.mark.parametrize("succeeds", [False, True])
def test_success_cooldown_and_failure_retry_start_at_completion(env, succeeds):
    clock = [1800000000.0]
    env.service.clock = lambda: clock[0]
    def generate():
        clock[0] += 50
        if not succeeds:
            raise RuntimeError("synthetic failure")
        return Q2
    env.service.generator = generate
    queue(env)
    env.service.run_next()
    ledger = env.recovery._load_ledger(env.qa.load_state(), clock[0])
    if succeeds:
        assert ledger["cooldowns"][A]["at"] == clock[0]
    else:
        assert ledger["retry_after"][A] == clock[0] + env.service._retry_seconds()


def test_timed_out_generator_blocks_every_identity_until_worker_really_exits(env, monkeypatch):
    helper = _generator_helpers()
    config = env.root / "generator.json"
    config.write_text(json.dumps(helper._config()), encoding="utf-8")
    monkeypatch.setenv("QIMEI_PYTHON_GENERATOR_CONFIG", str(config))
    monkeypatch.setattr(env.qa, "_gen_timeout", lambda: 0.02)
    entered, release = threading.Event(), threading.Event()
    requests = []
    async def send(_client, request, **_kwargs):
        decoded = helper._decode_request(request)
        requests.append(decoded)
        entered.set()
        await asyncio.to_thread(release.wait, 2)
        return httpx.Response(200, stream=helper.RawStream(helper._response(decoded[1], decoded[2], Q2)), request=request)
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    try:
        with pytest.raises(env.qa.QimeiGenPending):
            env.qa.generate_real_qimei()
        assert entered.wait(5) and env.qa.generation_pending()
        observed, _ = token(env, B)
        assert env.service.recover(observed) == "generator_pending"
        with pytest.raises(env.qa.QimeiGenPending):
            env.qa.generate_real_qimei()
        assert len(requests) == 1 and env.qa.load_state().table == {A: Q1, B: Q1}
    finally:
        release.set()
        if env.qa._PENDING_GENERATION is not None:
            env.qa._PENDING_GENERATION.join(5)
    assert not env.qa.generation_pending()


@pytest.mark.parametrize("mode", ["http", "nonstream_json"])
def test_http_and_nonstream_json_failures_reach_real_queue_without_replay(env, monkeypatch, mode):
    calls = []
    class Opener:
        def open(self, request, **_kwargs):
            calls.append(request)
            if mode == "nonstream_json":
                return types.SimpleNamespace(headers={"content-type": "application/json"},
                    read=lambda: b'{"code":4100404}', close=lambda: None)
            raise urllib.error.HTTPError(request.full_url, 403, "synthetic", {},
                                         io.BytesIO(b'{"code":4100404}'))
    monkeypatch.setattr(env.client, "_opener", lambda: Opener())
    credential = {"openid": A, "guid": "synthetic-guid", "access_token": "synthetic-token"}
    for _ in range(3):
        if mode == "http":
            with pytest.raises(env.client.UpstreamError):
                env.client.open_chat_stream(credential, "cn", {"model": "main-auto", "stream": True})
        else:
            assert env.client.chat_completions(credential, "cn", {"model": "main-auto"}) == {"code": 4100404}
    assert len(calls) == 3 and len(env.service.jobs) == 1
    assert env.qa.load_state().table[A] == Q1


def test_nonstream_duplicate_code_does_not_queue_recovery(env, monkeypatch):
    payload = b'{"code":403,"code":4100404}'
    calls = []
    class Opener:
        def open(self, request, **_kwargs):
            calls.append(request)
            return types.SimpleNamespace(headers={"content-type": "application/json"},
                read=lambda: payload, close=lambda: None)
    monkeypatch.setattr(env.client, "_opener", lambda: Opener())
    credential = {"openid": A, "guid": "synthetic-guid", "access_token": "synthetic-token"}
    for _ in range(3):
        result = env.client.chat_completions(credential, "cn", {"model": "main-auto"})
        assert result == {"code": 4100404}
    assert len(calls) == 3 and env.service.jobs == [] and env.service.hits == {}


def test_sse_scanner_keeps_only_structured_code_for_the_captured_response(env):
    source = (ROOT / "admin/platform/marvis/gateway.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    selected = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                and node.name in ("_scan_stream", "_inband_error")]
    namespace = {"json": json, "client": env.client}
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(ROOT / "admin/platform/marvis/gateway.py"), "exec"), namespace)
    state = {}
    frame = b'data: {"error":{"code":4100404,"message":"synthetic"}}\n\n'
    namespace["_scan_stream"](b"", frame[:18], state)
    pending = namespace["_scan_stream"](b"", frame[:18], {})
    namespace["_scan_stream"](pending, frame[18:], state)
    assert state["qimei_recovery_code"] == "4100404"
    rejected = {}
    namespace["_scan_stream"](b"", b'data: {"error":{"message":"4100404"}}\n\n', rejected)
    assert "qimei_recovery_code" not in rejected
    duplicate = {}
    namespace["_scan_stream"](b"",
        b'data: {"error":{"code":403,"code":4100404,"message":"synthetic"}}\n\n', duplicate)
    assert duplicate["error"] and "qimei_recovery_code" not in duplicate


def test_stream_finalizer_reaches_recovery_and_preserves_request_lease_release(env, monkeypatch):
    from starlette.responses import StreamingResponse
    source = (ROOT / "admin/platform/marvis/gateway.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    selected = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name in ("chat_completions", "_scan_stream", "_inband_error", "_terminal_frame")]
    frame = b'data: {"error":{"code":4100404,"message":"synthetic"}}\n\ndata: [DONE]\n\n'
    calls = {"acquire": 0, "release": 0, "bill": 0, "open": 0}
    class Opener:
        def open(self, _request, **_kwargs):
            calls["open"] += 1
            return types.SimpleNamespace(headers={"content-type": "text/event-stream"}, close=lambda: None)
    monkeypatch.setattr(env.client, "_opener", lambda: Opener())
    credential = {"openid": A, "guid": "synthetic-guid", "access_token": "synthetic-token"}
    account = types.SimpleNamespace(id=1)
    def acquire(_request, body, realm, **_kwargs):
        calls["acquire"] += 1
        return None, env.client.open_chat_stream(credential, realm, body), account, time.perf_counter()
    async def no_reject(_request):
        return None
    async def body(_request):
        return {"model": "main-auto", "stream": True}
    async def chunks(_response):
        yield frame[:23]
        yield frame[23:]
    async def bill(*_args, **_kwargs):
        calls["bill"] += 1
    def release(_account):
        calls["release"] += 1
    platform = types.ModuleType("admin.platform")
    platform.protocol_bridge = types.SimpleNamespace(CHAT_PING=b"")
    monkeypatch.setitem(sys.modules, "admin.platform", platform)
    namespace = {"json": json, "asyncio": asyncio, "time": time, "Request": object,
        "client": env.client, "logger": logging.getLogger("qimei-synthetic-stream"),
        "StreamingResponse": StreamingResponse, "_FRAME_SEP": b"\n\n",
        "_reject_oversized": no_reject, "_body_of": body, "_realm": lambda _: "cn",
        "_validate_model": lambda _: "main-auto", "_prepare_body": lambda value, _: value,
        "_billing_model": lambda value: value, "_acquire": acquire, "_bill_async": bill,
        "_iter_upstream": chunks, "_wrap_keepalive": lambda response, _: response,
        "shared": types.SimpleNamespace(release=release, note_success=lambda _: None)}
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(ROOT / "admin/platform/marvis/gateway.py"), "exec"), namespace)
    async def scenario():
        for _ in range(3):
            response = await namespace["chat_completions"](object())
            forwarded = [chunk async for chunk in response.body_iterator]
            assert b"".join(forwarded) == frame
    asyncio.run(scenario())
    assert calls == {"acquire": 3, "release": 3, "bill": 3, "open": 3}
    assert len(env.service.jobs) == 1 and env.lifecycle.snapshot()["active_jobs"] == 1
    env.service.run_next()
    assert env.service.last_result == "rotated" and env.lifecycle.snapshot()["active_jobs"] == 0


def test_daily_attempt_budget_survives_service_recreation(env):
    clock, attempts = [1800000000.0], []
    env.service.clock = lambda: clock[0]
    def failed():
        attempts.append(1)
        raise RuntimeError("synthetic failure")
    env.service.generator = failed
    for _ in range(3):
        queue(env)
        env.service.run_next()
        assert env.service.last_result == "failed"
        clock[0] += 121
    observed, _ = token(env)
    recreated = env.recovery.Recovery(clock=env.service.clock, generator=failed,
                                     lifecycle=env.lifecycle, autostart=False)
    assert recreated.recover(observed) == "daily_limit" and len(attempts) == 3
