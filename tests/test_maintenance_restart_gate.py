"""Finite ASGI restart tests with real control/router code and inert data boundaries."""
from __future__ import annotations

import ast
import asyncio
import gzip
import importlib.util
import json
import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

ROOT = Path(__file__).resolve().parents[1]


def _forbidden(*args, **kwargs):
    raise AssertionError('Data or service boundary must not run')


def _namespace(name, **values):
    module = types.ModuleType(name)
    module.__dict__.update(values)
    sys.modules[name] = module
    parent, _, leaf = name.rpartition('.')
    if parent in sys.modules:
        setattr(sys.modules[parent], leaf, module)
    return module


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    parent, _, leaf = name.rpartition('.')
    if parent in sys.modules:
        setattr(sys.modules[parent], leaf, module)
    spec.loader.exec_module(module)
    return module


def _server_boundaries(env_guard):
    # Load the exact policy and gzip bodies without importing the application startup.
    source = ast.parse((ROOT / 'admin/server.py').read_text('utf-8'))
    names = {'_prod_block_privileged_paths', 'ApiGZipMiddleware'}
    selected = [node for node in source.body if isinstance(
        node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names]
    if len(selected) != 2:
        raise AssertionError('Expected policy and compression boundaries')
    for node in selected:
        node.decorator_list = []
    namespace = {'env_guard': env_guard, 'JSONResponse': JSONResponse,
                 '_gzip': gzip, 'run_in_threadpool': run_in_threadpool}
    from fastapi import Request
    namespace['Request'] = Request
    exec(compile(ast.Module(body=selected, type_ignores=[]),
                 str(ROOT / 'admin/server.py'), 'exec'), namespace)
    return namespace


class _Exchange:
    def __init__(self, body, *, final_release=None, final_error=None):
        self.body = body
        self.reads = 0
        self.messages = []
        self.disconnect = asyncio.Event()
        self.final_entered = asyncio.Event()
        self.final_release = final_release
        self.final_error = final_error

    async def receive(self):
        self.reads += 1
        if self.reads == 1:
            return {'type': 'http.request', 'body': self.body, 'more_body': False}
        await self.disconnect.wait()
        return {'type': 'http.disconnect'}

    async def send(self, message):
        if message['type'] == 'http.response.body' and not message.get('more_body', False):
            self.final_entered.set()
            if self.final_release is not None:
                await self.final_release.wait()
            if self.final_error is not None:
                raise self.final_error
        self.messages.append(message.copy())

    @property
    def status(self):
        return next(message['status'] for message in self.messages
                    if message['type'] == 'http.response.start')

    def response(self):
        raw = b''.join(message.get('body', b'') for message in self.messages
                       if message['type'] == 'http.response.body')
        headers = dict(next(message.get('headers', []) for message in self.messages
                            if message['type'] == 'http.response.start'))
        if headers.get(b'content-encoding') == b'gzip':
            raw = gzip.decompress(raw)
        return json.loads(raw)


class _BackoffClock:
    def __init__(self):
        self.waiting = asyncio.Queue()
        self.delays = []

    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def sleep(self, delay):
        release = asyncio.Event()
        self.delays.append(delay)
        self.waiting.put_nowait(release)
        await release.wait()


def _scope(path, headers):
    return {'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.3'},
            'http_version': '1.1', 'method': 'POST', 'scheme': 'http',
            'path': path, 'raw_path': path.encode(), 'query_string': b'', 'root_path': '',
            'server': ('127.0.0.1', 1), 'client': ('127.0.0.1', 2),
            'headers': [(name.encode(), value.encode()) for name, value in headers.items()]}


class RestartHttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.env = mock.patch.dict(os.environ, {'APP_ENV': 'dev', 'ADMIN_ALLOW_FS_OPS': '1'}, clear=True)
        self.env.start()
        self.saved = {name: module for name, module in sys.modules.items()
                      if name in ('admin', 'desktop') or name.startswith(('admin.', 'desktop.'))}
        self.addCleanup(self._restore_modules)
        for name in self.saved:
            sys.modules.pop(name, None)
        _namespace('admin', __path__=[str(ROOT / 'admin')])
        _namespace('admin.routers', __path__=[str(ROOT / 'admin/routers')])
        _namespace('desktop', __path__=[])
        self.settings = types.SimpleNamespace(CSRF_ENABLED=True, SESSION_BIND_DEVICE=True)
        _namespace('admin.config', settings=self.settings)
        _namespace('admin.db', engine=types.SimpleNamespace(), get_db=_forbidden, SessionLocal=_forbidden)
        _namespace('admin.models', **{name: type(name, (), {}) for name in
                                    ('Account', 'CreditEvent', 'SystemSetting', 'ApiKey')})
        _namespace('admin.routers.releases', service=_forbidden)
        _namespace('desktop.common', VERSION='0.0.0', RELEASES_URL='https://example.invalid/releases')
        _namespace('admin.session_store', CSRF_COOKIE='csrf', CSRF_HEADER='x-csrf-token')
        self.env_guard = _load('admin.env_guard', 'admin/env_guard.py')
        self.lifecycle_module = _load('admin.lifecycle', 'admin/lifecycle.py')
        self.control = _load('admin.lifecycle_control', 'admin/lifecycle_control.py')
        self.managed = _load('admin.managed_worker', 'admin/managed_worker.py')
        self.security = _load('admin.security', 'admin/security.py')
        # This is the sole authentication boundary replacement; require_admin and csrf_ok are real.
        self.security.verify_admin_token = mock.Mock(return_value={})
        self.router = _load('admin.routers.maintenance', 'admin/routers/maintenance.py')
        self.lifecycle = self.lifecycle_module.get_lifecycle()
        self.lifecycle.reset(instance_id='instance-a')
        self.lifecycle.mark_ready()
        self.runner = self.managed.ManagedWorker(_forbidden, host='127.0.0.1', port=0,
                                                lifecycle=self.lifecycle, supervised=True)
        self.runner.server = types.SimpleNamespace(should_exit=False)
        self.runner._loop = asyncio.get_running_loop()
        self.local = self.control.LocalControl(self.lifecycle, instance_id='instance-a',
            can_restart=True, on_sealed=self.runner._on_sealed,
            on_force=self.runner._on_force, on_resume=self.runner._on_resume)
        self.local.attach_loop(asyncio.get_running_loop())
        self.runner.local = self.local
        self.managed._ACTIVE = self.runner
        self.control.set_local_control(self.local)
        boundaries = _server_boundaries(self.env_guard)
        self.app = FastAPI()
        self.app.include_router(self.router.router)
        self.app.middleware('http')(boundaries['_prod_block_privileged_paths'])
        self.app.add_middleware(self.lifecycle_module.LifecycleMiddleware, lifecycle=self.lifecycle)
        self.app.add_middleware(boundaries['ApiGZipMiddleware'], minimum_size=1)
        self.app.add_middleware(self.control.RestartResponseGateMiddleware)
        self.tasks = []
        self.patches = []

    def _restore_modules(self):
        for name in tuple(sys.modules):
            if name in ('admin', 'desktop') or name.startswith(('admin.', 'desktop.')):
                sys.modules.pop(name, None)
        sys.modules.update(self.saved)
        self.env.stop()

    async def asyncTearDown(self):
        for task in self.tasks:
            if not task.done():
                task.cancel()
        if self.tasks:
            await asyncio.wait_for(asyncio.gather(*self.tasks, return_exceptions=True), 1)
        self.runner._retire_drain(self.runner._drain_context)
        drains = tuple(self.runner._drain_tasks)
        for task in drains:
            task.cancel()
        if drains:
            await asyncio.wait_for(asyncio.gather(*drains, return_exceptions=True), 1)
        self.local._cancel_hold_lease()
        self.control.clear_local_control(self.local)
        self.assertFalse(self.runner._drain_tasks)
        self.assertFalse(self.lifecycle._waiters)
        for patcher in reversed(self.patches):
            patcher.stop()

    def _patch(self, target, name, value):
        patcher = mock.patch.object(target, name, value)
        self.patches.append(patcher)
        return patcher.start()

    async def _until(self, predicate):
        async def observe():
            while not predicate():
                await asyncio.sleep(0)
        await asyncio.wait_for(observe(), 1)

    def _request(self, *, body=b'{"confirm":true}', path='/api/maintenance/restart',
                 headers=None, final_release=None, final_error=None):
        headers = {'host': 'example.invalid', 'x-admin-token': 'test-token', **(headers or {})}
        exchange = _Exchange(body, final_release=final_release, final_error=final_error)
        task = asyncio.create_task(self.app(_scope(path, headers), exchange.receive, exchange.send))
        self.tasks.append(task)
        return task, exchange

    async def _call(self, **kwargs):
        task, exchange = self._request(**kwargs)
        await asyncio.wait_for(task, 1)
        return exchange

    def _unchanged(self):
        self.assertEqual(self.lifecycle.snapshot()['phase'], 'ready')
        self.assertIsNone(self.local._response_gate)
        self.assertEqual(self.router._restart_last, 0)
        self.assertFalse(self.runner.server.should_exit)

    async def test_prod_prefixes_reject_without_reading_or_sealing(self):
        self.env_guard.IS_PROD = True
        for phase in ('ready', 'draining'):
            if phase == 'draining':
                self.lifecycle.begin('stop', 'op-a')
            for path in ('/api/maintenance/restart', '/api/maintenance/restart/'):
                exchange = await self._call(path=path)
                self.assertEqual(exchange.status, 404)
                self.assertEqual(exchange.reads, 0)
                self.assertIsNone(self.local._response_gate)
                self.assertFalse(self.runner.server.should_exit)
        self.security.verify_admin_token.assert_not_called()

    async def test_fs_guard_rejects_without_control_side_effects(self):
        os.environ['ADMIN_ALLOW_FS_OPS'] = '0'
        exchange = await self._call()
        self.assertEqual(exchange.status, 409)
        self._unchanged()

    async def test_missing_admin_and_cookie_csrf_reject_on_real_dependency(self):
        for headers, expected in (({'x-admin-token': ''}, 401),
                ({'x-admin-token': '', 'cookie': 'admin_session=session-a'}, 403),
                ({'x-admin-token': '', 'cookie': 'admin_session=session-a; csrf=a',
                  'x-csrf-token': 'b'}, 403)):
            exchange = await self._call(headers=headers)
            self.assertEqual(exchange.status, expected)
            self._unchanged()

    async def test_confirmation_requires_object_and_exact_true(self):
        for body in (b'{}', b'{"confirm":false}', b'{"confirm":1}', b'null', b'[]', b'{'):
            exchange = await self._call(body=body)
            self.assertEqual(exchange.status, 400)
            self._unchanged()

    async def test_authorized_cookie_with_matching_csrf_accepts(self):
        exchange = await self._call(headers={'x-admin-token': '',
            'cookie': 'admin_session=session-a; csrf=a', 'x-csrf-token': 'a'})
        self.assertEqual(exchange.status, 202)
        self.assertTrue(exchange.response()['accepted'])
        self.assertTrue(self.local._response_gate.sent)

    async def test_missing_controller_and_wrong_loop_or_lifecycle_reject(self):
        for change in ('missing', 'loop', 'lifecycle', 'runner',
                       'runner-local', 'runner-lifecycle', 'runner-loop'):
            self.control.set_local_control(self.local)
            original_loop, original_lifecycle = self.local._loop, self.local._lifecycle
            original_runner = self.managed._ACTIVE
            runner_state = self.runner.local, self.runner.lifecycle, self.runner._loop
            if change == 'missing':
                self.control.set_local_control(None)
            elif change == 'loop':
                self.local._loop = None
            elif change == 'lifecycle':
                self.local._lifecycle = self.lifecycle_module.Lifecycle()
            elif change == 'runner':
                self.managed._ACTIVE = None
            elif change == 'runner-local':
                self.runner.local = None
            elif change == 'runner-lifecycle':
                self.runner.lifecycle = self.lifecycle_module.Lifecycle()
            else:
                self.runner._loop = None
            try:
                exchange = await self._call()
                self.assertEqual(exchange.status, 503)
                self.assertIs(exchange.response()['detail']['lifecycle']['can_restart'], False)
                self._unchanged()
            finally:
                self.local._loop, self.local._lifecycle = original_loop, original_lifecycle
                self.managed._ACTIVE = original_runner
                self.runner.local, self.runner.lifecycle, self.runner._loop = runner_state
        self.control.set_local_control(self.local)

    async def test_restart_requires_both_explicit_capabilities(self):
        self.local.can_restart = False
        self.assertEqual((await self._call()).status, 409)
        self._unchanged()
        self.local.can_restart = True
        self.lifecycle.set_restart_available(False)
        self.assertEqual((await self._call()).status, 409)
        self._unchanged()

    async def test_snapshot_failure_is_unavailable_and_does_not_seal(self):
        self._patch(self.local, 'snapshot', mock.Mock(side_effect=RuntimeError('unavailable')))
        exchange = await self._call()
        self.assertEqual(exchange.status, 503)
        self.assertIs(exchange.response()['detail']['lifecycle']['can_restart'], False)
        self._unchanged()

    async def test_missing_raw_lifecycle_capability_does_not_inherit_legacy_default(self):
        original = self.lifecycle.snapshot
        def incomplete():
            snapshot = original()
            snapshot.pop('can_restart')
            return snapshot
        self._patch(self.lifecycle, 'snapshot', incomplete)
        exchange = await self._call()
        self.assertEqual(exchange.status, 409)
        self.assertIs(exchange.response()['detail']['lifecycle']['can_restart'], False)
        self._unchanged()

    async def test_duplicate_responses_do_not_rearm_or_release_first_gate(self):
        release = asyncio.Event()
        task, first = self._request(final_release=release)
        await asyncio.wait_for(first.final_entered.wait(), 1)
        token = self.local._response_gate
        last = self.router._restart_last
        for _ in range(2):
            duplicate = await self._call()
            self.assertEqual(duplicate.status, 202)
            receipt = duplicate.response()
            self.assertTrue(receipt['duplicate'])
            self.assertEqual(receipt['operation_id'], token.operation_id)
            self.assertIs(self.local._response_gate, token)
            self.assertFalse(token.released)
            self.assertEqual(self.router._restart_last, last)
            self.assertFalse(self.runner.server.should_exit)
        release.set()
        await asyncio.wait_for(task, 1)
        await self._until(lambda: self.runner.server.should_exit)
        self.assertTrue(token.sent)

    async def test_final_outer_send_blocks_exit_through_real_gzip_and_basehttp(self):
        released = self._patch(self.local, 'release_response_gate',
                               mock.Mock(wraps=self.local.release_response_gate))
        release = asyncio.Event()
        task, exchange = self._request(final_release=release, headers={'accept-encoding': 'gzip'})
        await asyncio.wait_for(exchange.final_entered.wait(), 1)
        token = self.local._response_gate
        await self._until(lambda: self.lifecycle.snapshot()['phase'] == 'stopping')
        self.assertFalse(token.released)
        self.assertFalse(self.runner.server.should_exit)
        self.assertTrue(any(dict(message.get('headers', [])).get(b'content-encoding') == b'gzip'
                            for message in exchange.messages))
        release.set()
        await asyncio.wait_for(task, 1)
        await self._until(lambda: self.runner.server.should_exit)
        self.assertEqual(exchange.status, 202)
        self.assertFalse(exchange.response()['duplicate'])
        self.assertTrue(token.released)
        self.assertTrue(token.sent)
        self.assertEqual(released.call_count, 1)

    async def test_response_completion_does_not_bypass_request_and_job_leases(self):
        request_lease = self.lifecycle.try_admit('request')
        job_lease = self.lifecycle.try_admit('job')
        exchange = await self._call()
        self.assertEqual(exchange.status, 202)
        self.assertTrue(self.local._response_gate.sent)
        self.assertIsNone(self.lifecycle.try_admit('request'))
        self.assertFalse(self.runner.server.should_exit)
        self.lifecycle.finish(request_lease)
        self.assertFalse(self.runner.server.should_exit)
        self.lifecycle.finish(job_lease)
        await self._until(lambda: self.runner.server.should_exit)

    async def test_conflicting_actions_remain_unchanged(self):
        self.local.begin('upgrade_hold', 'op-hold')
        exchange = await self._call()
        self.assertEqual(exchange.status, 409)
        self.assertEqual(self.local.effective_action(), 'upgrade_hold')
        self.assertEqual(self.local.operation_id(), 'op-hold')
        self.assertIsNone(self.local._response_gate)
        self.assertEqual(self.router._restart_last, 0)
        self.assertFalse(self.runner.server.should_exit)

    async def test_rate_limit_only_applies_to_new_acceptance(self):
        self.router._restart_last = self.router.time.monotonic()
        last = self.router._restart_last
        self.assertEqual((await self._call()).status, 429)
        self.assertEqual(self.router._restart_last, last)
        self.assertIsNone(self.local._response_gate)
        self.assertEqual(self.lifecycle.snapshot()['phase'], 'ready')

    async def test_explicit_begin_refusal_releases_its_token_without_consuming_limit(self):
        refusal = {'accepted': False, 'duplicate': False, 'reason': 'conflict'}
        self._patch(self.local, 'begin_restart', mock.Mock(return_value=refusal))
        exchange = await self._call()
        self.assertEqual(exchange.status, 409)
        self.assertTrue(self.local._response_gate.released)
        self.assertFalse(self.local._response_gate.sent)
        self.assertEqual(self.router._restart_last, 0)
        self.assertEqual(self.lifecycle.snapshot()['phase'], 'ready')

    async def test_exception_after_seal_does_not_resume_or_forge_acceptance(self):
        begin = self.local.begin_restart
        def failed(*args, **kwargs):
            begin(*args, **kwargs)
            raise RuntimeError('receipt unavailable')
        self._patch(self.local, 'begin_restart', failed)
        exchange = await self._call()
        self.assertEqual(exchange.status, 503)
        self.assertNotIn('accepted', exchange.response())
        self.assertNotEqual(self.lifecycle.snapshot()['phase'], 'ready')
        self.assertTrue(self.local._response_gate.released)
        self.assertTrue(self.local._response_gate.sent)
        self.assertEqual(self.router._restart_last, 0)

    async def test_sealed_exception_waits_for_final_503_send_before_exit(self):
        begin = self.local.begin_restart
        def failed(*args, **kwargs):
            begin(*args, **kwargs)
            raise RuntimeError('receipt unavailable')
        self._patch(self.local, 'begin_restart', failed)
        release = asyncio.Event()
        task, exchange = self._request(final_release=release)
        await asyncio.wait_for(exchange.final_entered.wait(), 1)
        token = self.local._response_gate
        await self._until(lambda: self.lifecycle.snapshot()['phase'] == 'stopping')
        self.assertFalse(token.released)
        self.assertFalse(self.runner.server.should_exit)
        release.set()
        await asyncio.wait_for(task, 1)
        self.assertEqual(exchange.status, 503)
        self.assertNotIn('accepted', exchange.response())
        self.assertTrue(token.sent)
        await self._until(lambda: self.runner.server.should_exit)

    async def test_final_send_failure_propagates_without_marking_sent(self):
        task, exchange = self._request(final_error=OSError('send unavailable'))
        with self.assertRaises(OSError):
            await asyncio.wait_for(task, 1)
        self.assertTrue(self.local._response_gate.released)
        self.assertFalse(self.local._response_gate.sent)
        await self._until(lambda: self.runner.server.should_exit)

    async def test_runtime_error_at_final_send_propagates_without_marking_sent(self):
        task, exchange = self._request(final_error=RuntimeError('send unavailable'))
        with self.assertRaises(RuntimeError):
            await asyncio.wait_for(task, 1)
        self.assertTrue(self.local._response_gate.released)
        self.assertFalse(self.local._response_gate.sent)

    async def test_sent_receipt_does_not_bypass_three_drain_observation_failures(self):
        clock = _BackoffClock()
        self._patch(self.managed, 'asyncio', clock)
        wait_empty = self.lifecycle.wait_empty
        attempts = 0
        async def observed_wait():
            nonlocal attempts
            attempts += 1
            if attempts <= 3:
                raise RuntimeError('drain observation unavailable')
            await wait_empty()
        self._patch(self.lifecycle, 'wait_empty', observed_wait)
        exchange = await self._call()
        self.assertEqual(exchange.status, 202)
        self.assertTrue(self.local._response_gate.sent)
        for number in range(3):
            release = await asyncio.wait_for(clock.waiting.get(), 1)
            self.assertEqual(attempts, number + 1)
            self.assertFalse(self.runner.server.should_exit)
            self.assertEqual(self.lifecycle.snapshot()['phase'], 'draining')
            release.set()
        await self._until(lambda: self.runner.server.should_exit)
        self.assertEqual(clock.delays, [0.5, 1.0, 2.0])

    async def test_cancelled_final_send_releases_holder_and_propagates_cancellation(self):
        release = asyncio.Event()
        task, exchange = self._request(final_release=release)
        await asyncio.wait_for(exchange.final_entered.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        self.assertTrue(self.local._response_gate.released)
        self.assertFalse(self.local._response_gate.sent)

    async def test_cancellation_while_reading_confirmation_creates_no_operation(self):
        entered = asyncio.Event()
        async def receive():
            entered.set()
            await asyncio.Event().wait()
        exchange = _Exchange(b'')
        task = asyncio.create_task(self.app(_scope('/api/maintenance/restart',
            {'host': 'example.invalid', 'x-admin-token': 'test-token'}), receive, exchange.send))
        self.tasks.append(task)
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        self._unchanged()

    async def test_gate_replacement_wakes_waiter_without_releasing_current_token(self):
        self.local.begin('restart', 'op-a')
        first = self.local.arm_response_gate('op-a', 'instance-a')
        waiter = asyncio.create_task(self.local.wait_response_gate())
        self.tasks.append(waiter)
        await asyncio.sleep(0)
        second = self.local.arm_response_gate('op-a', 'instance-a')
        self.assertTrue(first.event.is_set())
        self.assertFalse(self.local.release_response_gate(first, sent=True))
        await asyncio.sleep(0)
        self.assertFalse(waiter.done())
        self.assertFalse(second.released)
        self.assertTrue(self.local.release_response_gate(second))
        await asyncio.wait_for(waiter, 1)

    async def test_late_unnamed_release_cannot_release_explicit_http_gate(self):
        legacy = self.local.arm_response_gate()
        self.assertTrue(legacy.legacy)
        self.assertTrue(self.local.release_response_gate())
        current = self.local.arm_response_gate('op-a', 'instance-a')
        self.assertFalse(current.legacy)
        self.assertFalse(self.local.release_response_gate())
        self.assertFalse(self.local.release_response_gate(legacy, sent=True))
        self.assertFalse(current.released)
        self.assertFalse(current.event.is_set())
        self.assertTrue(self.local.release_response_gate(current))

    async def test_reset_and_reused_operation_do_not_accept_old_token(self):
        self.local.begin('restart', 'op-a')
        first = self.local.arm_response_gate('op-a', 'instance-a')
        self.lifecycle.reset(instance_id='instance-a')
        self.lifecycle.mark_ready()
        self.local.begin('restart', 'op-a')
        second = self.local.arm_response_gate('op-a', 'instance-a')
        self.assertNotEqual(first.generation, second.generation)
        self.assertFalse(self.local.release_response_gate(first, sent=True))
        self.assertFalse(second.released)

    async def test_controller_replacement_retires_old_gate_only(self):
        first = self.local.arm_response_gate()
        replacement = self.control.LocalControl(self.lifecycle, can_restart=True)
        second = replacement.arm_response_gate()
        self.control.set_local_control(replacement)
        self.assertTrue(first.event.is_set())
        self.assertIsNone(self.local._response_gate)
        self.assertFalse(self.local.release_response_gate(first))
        self.assertFalse(second.released)
        self.control.clear_local_control(self.local)
        self.assertIs(self.control.get_local_control(), replacement)
        self.control.clear_local_control(replacement)
        self.assertTrue(second.event.is_set())

    async def test_reset_with_reused_ids_retires_old_drain_and_its_waiters(self):
        first = self.local.arm_response_gate('op-a', 'instance-a')
        self.local.begin('restart', 'op-a')
        old_ctx = self.runner._drain_context
        await self._until(lambda: self.lifecycle.snapshot()['phase'] == 'stopping')
        self.lifecycle.reset(instance_id='instance-a')
        self.lifecycle.mark_ready()
        lease = self.lifecycle.try_admit('request')
        second = self.local.arm_response_gate('op-a', 'instance-a')
        self.local.begin('restart', 'op-a')
        current = self.runner._drain_context
        self.assertIsNot(old_ctx, current)
        self.assertIsNot(old_ctx.token, current.token)
        self.assertNotEqual(old_ctx.epoch, current.epoch)
        self.assertFalse(old_ctx.valid)
        self.assertFalse(self.local.release_response_gate(first, sent=True))
        await asyncio.wait_for(asyncio.gather(old_ctx.task, return_exceptions=True), 1)
        self.assertFalse(self.runner.server.should_exit)
        self.local.release_response_gate(second, sent=True)
        self.assertFalse(self.runner.server.should_exit)
        self.lifecycle.finish(lease)
        await self._until(lambda: self.runner.server.should_exit)
        self.assertIs(self.runner._drain_context, current)

    async def test_same_epoch_hold_commit_and_duplicate_keep_one_current_context(self):
        lease = self.lifecycle.try_admit('request')
        self.local.begin('upgrade_hold', 'op-a')
        ctx = self.runner._drain_context
        epoch = ctx.epoch
        self.assertTrue(self.local.begin('upgrade_hold', 'op-a')['duplicate'])
        self.assertIs(self.runner._drain_context, ctx)
        self.assertTrue(self.local.begin('stop', 'op-a')['accepted'])
        self.assertIs(self.runner._drain_context, ctx)
        self.assertEqual(ctx.epoch, epoch)
        self.assertTrue(self.local.begin('stop', 'op-a')['duplicate'])
        self.assertIs(self.runner._drain_context, ctx)
        self.assertFalse(self.runner.server.should_exit)
        self.lifecycle.finish(lease)
        await self._until(lambda: self.runner.server.should_exit)
        self.assertEqual(self.local.effective_action(), 'stop')
        self.assertEqual(self.runner._exit_code(), 0)

    async def test_existing_epoch_getter_failure_never_becomes_legacy_match(self):
        lease = self.lifecycle.try_admit('request')
        self.local.begin('stop', 'op-a')
        ctx = self.runner._drain_context
        self._patch(self.lifecycle, '_readiness_token',
                    mock.Mock(side_effect=RuntimeError('epoch unavailable')))
        self.assertFalse(self.runner._owns_drain(ctx))
        self.assertIsNone(self.runner._arm_drain('op-a', 'instance-a'))
        self.assertFalse(ctx.valid)
        self.assertFalse(self.runner.server.should_exit)
        self.lifecycle.finish(lease)
        await asyncio.wait_for(asyncio.gather(ctx.task, return_exceptions=True), 1)
        self.assertFalse(self.runner.server.should_exit)

    async def test_middleware_early_return_and_runtime_failure_release_without_sent(self):
        for error in (None, RuntimeError('response unavailable'), asyncio.CancelledError()):
            token = self.local.arm_response_gate()
            async def app(scope, receive, send):
                scope[self.control._RESTART_RESPONSE_SCOPE].bind(self.local, token)
                await send({'type': 'http.response.start', 'status': 202})
                await send({'type': 'http.response.body', 'body': b'a', 'more_body': True})
                if error is not None:
                    raise error
            exchange = _Exchange(b'')
            call = self.control.RestartResponseGateMiddleware(app)(
                _scope('/api/maintenance/restart', {}), exchange.receive, exchange.send)
            if error is None:
                await call
            else:
                with self.assertRaises(type(error)):
                    await call
            self.assertTrue(token.released)
            self.assertFalse(token.sent)

    async def test_server_registration_preserves_ban_outermost_and_wraps_gzip(self):
        source = ast.parse((ROOT / 'admin/server.py').read_text('utf-8'))
        registrations = []
        for node in ast.walk(source):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == 'add_middleware' and node.args
                    and isinstance(node.args[0], ast.Name)):
                registrations.append((node.lineno, node.args[0].id))
        names = [name for _, name in sorted(registrations)]
        self.assertLess(names.index('ApiGZipMiddleware'), names.index('RestartResponseGateMiddleware'))
        self.assertLess(names.index('RestartResponseGateMiddleware'), names.index('AbuseGuardMiddleware'))
        self.assertEqual(names[-1], 'AbuseGuardMiddleware')


if __name__ == '__main__':
    unittest.main()
