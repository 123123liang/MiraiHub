"""真实 Lifecycle/LocalControl 的有限交错测试；server 与退避时钟使用闩。"""
from __future__ import annotations

import asyncio
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.helpers.managed_imports import managed_imports

with managed_imports():
    from admin import lifecycle_control as control  # noqa: E402
    from admin import managed_worker  # noqa: E402
    from admin.lifecycle import Lifecycle  # noqa: E402


async def _app(scope, receive, send):
    raise AssertionError('ASGI app must not run in this test module')


class _Server:
    def __init__(self):
        self._should_exit = False
        self.exit_requested = asyncio.Event()
        self.started = asyncio.Event()
        self.writes = []

    @property
    def should_exit(self):
        return self._should_exit

    @should_exit.setter
    def should_exit(self, value):
        self.writes.append(value)
        self._should_exit = value
        if value:
            self.exit_requested.set()

    async def serve(self):
        self.started.set()
        await self.exit_requested.wait()


class _BackoffClock:
    def __init__(self):
        self.delays = []
        self.waiting = asyncio.Queue()

    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def sleep(self, delay):
        release, closed = asyncio.Event(), asyncio.Event()
        self.delays.append(delay)
        self.waiting.put_nowait((release, closed))
        try:
            await release.wait()
        finally:
            closed.set()


class ManagedDrainTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.runners = []
        self.locals = []
        self.serve_tasks = []
        self.patches = []
        self.clock = _BackoffClock()
        self._patch(managed_worker, 'asyncio', self.clock)
        self._patch(managed_worker, '_ACTIVE', None)
        self.env_patch = mock.patch.dict(os.environ, {}, clear=False)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.runner, self.lifecycle, self.local = self._new_runner()

    async def asyncTearDown(self):
        for task in self.serve_tasks:
            if not task.done():
                task.cancel()
        if self.serve_tasks:
            await asyncio.wait_for(asyncio.gather(*self.serve_tasks, return_exceptions=True), 1)
        for local in self.locals:
            local._cancel_hold_lease()
        for runner in self.runners:
            runner._retire_drain(runner._drain_context)
            tasks = tuple(runner._drain_tasks)
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 1)
            self.assertFalse(runner._drain_tasks)

    def _patch(self, target, name, value):
        patcher = mock.patch.object(target, name, value)
        self.patches.append(patcher)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _new_runner(self, instance='instance-a'):
        lifecycle = Lifecycle()
        lifecycle.reset(instance_id=instance)
        lifecycle.mark_ready()
        runner = managed_worker.ManagedWorker(
            _app, host='127.0.0.1', port=0, lifecycle=lifecycle,
            instance_id='runner-alias', supervised=True)
        runner.server = _Server()
        runner._loop = asyncio.get_running_loop()
        local = control.LocalControl(
            lifecycle, instance_id='runner-alias', can_restart=True,
            on_sealed=runner._on_sealed, on_force=runner._on_force, on_resume=runner._on_resume)
        local.attach_loop(runner._loop)
        runner.local = local
        self.runners.append(runner)
        self.locals.append(local)
        return runner, lifecycle, local

    async def _next(self, queue):
        return await asyncio.wait_for(queue.get(), 1)

    async def _exited(self, runner=None):
        runner = runner or self.runner
        ctx = runner._drain_context
        await asyncio.wait_for(runner.server.exit_requested.wait(), 1)
        await asyncio.wait_for(ctx.task, 1)
        self.assertEqual(runner.server.writes, [True])

    def _zero_event(self, runner=None):
        runner = runner or self.runner
        event = asyncio.Event()
        require = runner._require_zero

        def observed(snapshot):
            require(snapshot)
            event.set()

        self._patch(runner, '_require_zero', observed)
        return event

    def _faulty_wait(self, failures):
        original = self.lifecycle.wait_empty
        attempts = asyncio.Queue()
        calls = 0

        async def wait():
            nonlocal calls
            calls += 1
            attempts.put_nowait(calls)
            if calls <= failures:
                raise RuntimeError('drain observation unavailable')
            await original()

        self._patch(self.lifecycle, 'wait_empty', wait)
        return attempts

    def _assert_wait_failure_is_sealed(self):
        self.assertFalse(self.runner.server.should_exit)
        self.assertFalse(self.runner.drained)
        self.assertEqual(self.lifecycle.snapshot()['phase'], 'draining')
        self.assertIsNone(self.lifecycle.try_admit('request'))
        self.assertIsNotNone(self.runner._watch_task)
        self.assertFalse(self.runner._watch_task.done())

    async def test_wait_failure_recovers_only_after_successful_wait_and_zero(self):
        lease = self.lifecycle.try_admit('request')
        attempts = self._faulty_wait(1)
        stopping = self._patch(self.lifecycle, 'mark_stopping',
                               mock.Mock(wraps=self.lifecycle.mark_stopping))
        gate = self._patch(self.local, 'wait_response_gate',
                          mock.AsyncMock(wraps=self.local.wait_response_gate))
        self.assertTrue(self.local.begin('stop', 'op-a')['ok'])
        self.assertEqual(await self._next(attempts), 1)
        release, _ = await self._next(self.clock.waiting)
        self._assert_wait_failure_is_sealed()
        stopping.assert_not_called()
        gate.assert_not_awaited()
        release.set()
        self.assertEqual(await self._next(attempts), 2)
        self.assertFalse(self.runner.server.should_exit)
        self.lifecycle.finish(lease)
        await self._exited()
        self.assertTrue(self.runner.drained)
        self.assertEqual(self.runner._exit_code(), 0)
        self.assertFalse(self.lifecycle._waiters)

    async def test_bounded_hard_restart_skips_zero_wait(self):
        with mock.patch.dict(os.environ, {'MIRAIHUB_HARD_RESTART_GRACE': '0.1'}):
            self.assertTrue(self.local.begin('restart', 'op-hard')['ok'])
            release, _ = await self._next(self.clock.waiting)
            release.set()
            await self._exited()
        self.assertEqual(self.runner._exit_action, 'restart')
        self.assertTrue(self.runner.server.force_exit)

    async def test_three_wait_failures_back_off_without_stopping_or_log_loop(self):
        attempts = self._faulty_wait(3)
        log = self._patch(managed_worker.logger, 'warning', mock.Mock())
        self.assertTrue(self.local.begin('restart', 'op-a')['ok'])
        log.reset_mock()
        for number in range(1, 4):
            self.assertEqual(await self._next(attempts), number)
            release, _ = await self._next(self.clock.waiting)
            self._assert_wait_failure_is_sealed()
            if number < 3:
                release.set()
        self.assertEqual(self.clock.delays, [0.5, 1.0, 2.0])
        self.assertTrue(attempts.empty())
        self.assertEqual(log.call_count, 1)

    async def test_force_wakes_backoff_but_does_not_forge_zero(self):
        lease = self.lifecycle.try_admit('job')
        attempts = self._faulty_wait(1)
        self.assertTrue(self.local.begin('update', 'op-a')['ok'])
        await self._next(attempts)
        _, closed = await self._next(self.clock.waiting)
        ctx = self.runner._drain_context
        receipt = self.local.force('op-a', 'runner-alias', True)
        self.assertTrue(receipt['ok'])
        self.assertTrue(self.lifecycle.cancel_requested)
        self.assertEqual(await self._next(attempts), 2)
        await asyncio.wait_for(closed.wait(), 1)
        self.assertIs(self.runner._drain_context, ctx)
        self._assert_wait_failure_is_sealed()
        self.assertTrue(self.local.force('op-a', 'instance-a', True)['duplicate'])
        self.lifecycle.finish(lease)
        await self._exited()
        self.assertEqual(self.runner._exit_code(), 75)

    async def test_first_force_rearms_a_watcher_already_processing_cancel(self):
        lease = self.lifecycle.try_admit('request')
        attempts = self._faulty_wait(0)
        self.assertTrue(self.local.begin('stop', 'op-a')['ok'])
        await self._next(attempts)
        ctx = self.runner._drain_context
        previous = ctx.task
        previous.cancel()
        self.assertTrue(self.local.force('op-a', 'instance-a', True)['ok'])
        await asyncio.gather(previous, return_exceptions=True)
        self.assertEqual(await self._next(attempts), 2)
        self.assertIsNot(ctx.task, previous)
        self.assertIs(self.runner._watch_task, ctx.task)
        self.assertFalse(self.runner.server.should_exit)
        self.lifecycle.finish(lease)
        await self._exited()

    async def _late_waiter_case(self, raises):
        lease = self.lifecycle.try_admit('request')
        entered, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original = self.lifecycle.wait_empty
        calls = 0

        async def delayed():
            nonlocal calls
            calls += 1
            if calls != 1:
                await original()
                return
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
            if raises:
                raise RuntimeError('late observation unavailable')

        self._patch(self.lifecycle, 'wait_empty', delayed)
        self.assertTrue(self.local.begin('upgrade_hold', 'op-a')['ok'])
        old = self.runner._drain_context
        await asyncio.wait_for(entered.wait(), 1)
        self.assertTrue(self.local.resume('op-a', 'runner-alias')['ok'])
        self.assertTrue(self.local.begin('upgrade_hold', 'op-b')['ok'])
        current = self.runner._drain_context
        await asyncio.wait_for(cancelled.wait(), 1)
        release.set()
        await asyncio.gather(old.task, return_exceptions=True)
        self.assertIs(self.runner._drain_context, current)
        self.assertIs(self.runner._watch_task, current.task)
        self.assertFalse(self.runner.server.should_exit)
        self.assertEqual(self.runner._exit_action, 'upgrade_hold')
        zero = self._zero_event()
        self.lifecycle.finish(lease)
        await asyncio.wait_for(zero.wait(), 1)
        self.assertTrue(self.runner.drained)
        self.assertTrue(self.local.begin('stop', 'op-b')['ok'])
        await self._exited()
        self.assertFalse(self.lifecycle._waiters)

    async def test_late_success_after_resume_cannot_clear_the_new_context(self):
        await self._late_waiter_case(False)

    async def test_late_failure_after_resume_cannot_exit_the_new_context(self):
        await self._late_waiter_case(True)

    async def test_immediate_resume_and_reused_operation_get_fresh_token(self):
        zero = self._zero_event()
        self.assertTrue(self.local.begin('upgrade_hold', 'op-a')['ok'])
        old = self.runner._drain_context
        self.assertTrue(self.local.resume('op-a', '')['ok'])
        self.assertTrue(self.local.resume('op-a', 'instance-a')['duplicate'])
        self.assertTrue(self.local.begin('upgrade_hold', 'op-a')['ok'])
        current = self.runner._drain_context
        self.assertIsNot(current.token, old.token)
        self.assertTrue(self.local.resumed.is_set())
        self.assertTrue(self.local.begin('upgrade_hold', 'op-a')['duplicate'])
        self.assertIs(self.runner._drain_context, current)
        await asyncio.wait_for(zero.wait(), 1)
        await asyncio.gather(old.task, return_exceptions=True)
        self.assertTrue(self.runner.drained)
        self.assertIs(self.runner._watch_task, current.task)
        self.assertFalse(self.runner.server.should_exit)
        self.assertTrue(self.local.begin('stop', 'op-a')['ok'])
        self.assertTrue(self.local.begin('stop', 'op-a')['duplicate'])
        await self._exited()

    async def test_force_on_uncommitted_hold_does_not_commit_or_stop(self):
        zero = self._zero_event()
        self.assertTrue(self.local.begin('upgrade_hold', 'op-a')['ok'])
        await asyncio.wait_for(zero.wait(), 1)
        zero.clear()
        self.assertFalse(self.local.snapshot()['can_force'])
        self.assertTrue(self.local.force('op-a', 'instance-a', True)['ok'])
        await asyncio.wait_for(zero.wait(), 1)
        self.assertTrue(self.lifecycle.cancel_requested)
        self.assertEqual(self.local.effective_action(), 'upgrade_hold')
        self.assertEqual(self.lifecycle.snapshot()['phase'], 'draining')
        self.assertFalse(self.runner.server.should_exit)
        self.assertTrue(self.local.resume('op-a', 'instance-a')['ok'])
        self.assertFalse(self.runner.drained)
        self.assertEqual(self.lifecycle.snapshot()['phase'], 'ready')

    async def test_snapshot_failure_and_false_zero_both_wait_for_reobservation(self):
        self.assertTrue(self.local.begin('stop', 'op-a')['ok'])
        original = self.lifecycle.snapshot
        mode = 'error'

        def snapshot():
            if mode == 'error':
                raise RuntimeError('snapshot unavailable')
            value = original()
            if mode == 'invalid':
                value['active_jobs'] = False
            return value

        self._patch(self.lifecycle, 'snapshot', snapshot)
        for next_mode in ('invalid', 'valid'):
            release, _ = await self._next(self.clock.waiting)
            self.assertFalse(self.runner.server.should_exit)
            self.assertFalse(self.runner.drained)
            self.assertEqual(original()['phase'], 'draining')
            mode = next_mode
            release.set()
        await self._exited()
        self.assertEqual(self.clock.delays, [0.5, 1.0])

    async def test_immediate_nonzero_wait_result_backs_off_then_uses_real_wait(self):
        lease = self.lifecycle.try_admit('request')
        original = self.lifecycle.wait_empty
        calls = 0
        entered = asyncio.Event()

        async def wait():
            nonlocal calls
            calls += 1
            if calls == 1:
                return
            entered.set()
            await original()

        self._patch(self.lifecycle, 'wait_empty', wait)
        self.assertTrue(self.local.begin('stop', 'op-a')['ok'])
        release, _ = await self._next(self.clock.waiting)
        self._assert_wait_failure_is_sealed()
        self.assertEqual(calls, 1)
        release.set()
        await asyncio.wait_for(entered.wait(), 1)
        self.assertFalse(self.runner.server.should_exit)
        self.lifecycle.finish(lease)
        await self._exited()

    async def test_old_response_gate_and_shared_events_cannot_exit_a_reset_generation(self):
        entered, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        self.local.arm_response_gate()
        original = self.local.wait_response_gate

        async def delayed_gate():
            entered.set()
            try:
                await original()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()

        self._patch(self.local, 'wait_response_gate', delayed_gate)
        self.assertTrue(self.local.begin('upgrade_hold', 'op-a')['ok'])
        self.assertTrue(self.local.begin('stop', 'op-a')['ok'])
        old = self.runner._drain_context
        await asyncio.wait_for(entered.wait(), 1)
        self.assertFalse(self.runner.server.should_exit)
        self.lifecycle.reset(instance_id='instance-b')
        self.lifecycle.mark_ready()
        zero = self._zero_event()
        self.assertTrue(self.local.begin('upgrade_hold', 'op-a')['ok'])
        current = self.runner._drain_context
        self.assertIsNot(current.token, old.token)
        self.assertEqual(current.instance_id, 'instance-b')
        self.assertTrue(self.local.committed.is_set())
        await asyncio.wait_for(zero.wait(), 1)
        await asyncio.wait_for(cancelled.wait(), 1)
        release.set()
        self.local.release_response_gate()
        await asyncio.gather(old.task, return_exceptions=True)
        self.assertIs(self.runner._watch_task, current.task)
        self.assertTrue(self.runner.drained)
        self.assertFalse(self.runner.server.should_exit)
        self.assertFalse(self.local.force('op-a', 'instance-a', True)['ok'])
        self.assertFalse(self.local.force('op-b', 'instance-b', True)['ok'])
        self.assertIs(self.runner._drain_context, current)
        self.assertTrue(self.local.begin('stop', 'op-a', 'instance-b')['ok'])
        await self._exited()

    async def test_gate_error_does_not_authorize_exit(self):
        self._patch(self.local, 'wait_response_gate',
                    mock.AsyncMock(side_effect=RuntimeError('response gate unavailable')))
        self.assertTrue(self.local.begin('restart', 'op-a')['ok'])
        release, _ = await self._next(self.clock.waiting)
        self.assertFalse(self.runner.server.should_exit)
        self.assertFalse(self.runner.drained)
        self.assertEqual(self.lifecycle.snapshot()['phase'], 'stopping')
        self.assertFalse(release.is_set())

    async def test_final_gate_check_rejects_an_invalid_zero_snapshot(self):
        entered = asyncio.Event()
        self.local.arm_response_gate()
        original_gate = self.local.wait_response_gate

        async def gate():
            entered.set()
            await original_gate()

        self._patch(self.local, 'wait_response_gate', gate)
        self.assertTrue(self.local.begin('restart', 'op-a')['ok'])
        await asyncio.wait_for(entered.wait(), 1)
        original_snapshot = self.lifecycle.snapshot
        valid = False

        def snapshot():
            value = original_snapshot()
            if not valid:
                value['active_requests'] = None
            return value

        self._patch(self.lifecycle, 'snapshot', snapshot)
        self.local.release_response_gate()
        release, _ = await self._next(self.clock.waiting)
        self.assertFalse(self.runner.server.should_exit)
        self.assertFalse(self.runner.drained)
        valid = True
        release.set()
        await self._exited()

    async def test_replaced_local_and_lifecycle_cannot_use_old_gate_result(self):
        entered = asyncio.Event()
        self.local.arm_response_gate()
        original = self.local.wait_response_gate

        async def gate():
            entered.set()
            await original()

        self._patch(self.local, 'wait_response_gate', gate)
        self.assertTrue(self.local.begin('restart', 'op-a')['ok'])
        old = self.runner._drain_context
        await asyncio.wait_for(entered.wait(), 1)
        lifecycle = Lifecycle()
        lifecycle.reset(instance_id='instance-a')
        lifecycle.mark_ready()
        local = control.LocalControl(
            lifecycle, instance_id='runner-alias', can_restart=True,
            on_sealed=self.runner._on_sealed, on_force=self.runner._on_force,
            on_resume=self.runner._on_resume)
        local.attach_loop(asyncio.get_running_loop())
        self.locals.append(local)
        self.runner.local, self.runner.lifecycle = local, lifecycle
        zero = self._zero_event()
        self.assertTrue(local.begin('upgrade_hold', 'op-a')['ok'])
        current = self.runner._drain_context
        self.assertIsNot(current.token, old.token)
        await asyncio.wait_for(zero.wait(), 1)
        self.local.release_response_gate()
        await asyncio.gather(old.task, return_exceptions=True)
        self.assertFalse(self.runner.server.should_exit)
        self.assertIs(self.runner._watch_task, current.task)
        self.assertTrue(self.runner.drained)
        self.assertTrue(local.begin('stop', 'op-a')['ok'])
        await self._exited()

    async def test_rejected_signal_can_be_manually_retried_without_force(self):
        lease = self.lifecycle.try_admit('request')
        original = self.local.begin
        calls = []

        def begin(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                return {'ok': False, 'reason': 'unavailable'}
            return original(*args, **kwargs)

        self._patch(self.local, 'begin', begin)
        self.runner._stop_requested = True
        await self.runner._stop_intent(15)
        self.assertFalse(self.runner._stop_requested)
        self.assertFalse(self.runner.server.should_exit)
        self.assertIsNone(self.runner._exit_action)
        self.assertEqual(self.lifecycle.snapshot()['phase'], 'ready')
        self.runner._stop_requested = True
        await self.runner._stop_intent(15)
        current = self.runner._drain_context
        self.runner._request_stop(15)
        self.assertEqual(len(calls), 2)
        self.assertIs(self.runner._drain_context, current)
        self.assertFalse(self.lifecycle.cancel_requested)
        self.lifecycle.finish(lease)
        await self._exited()

    async def test_signal_does_not_replace_an_accepted_restart(self):
        lease = self.lifecycle.try_admit('request')
        self.assertTrue(self.local.begin('restart', 'op-a')['ok'])
        current = self.runner._drain_context
        await self.runner._stop_intent(15)
        self.assertIs(self.runner._drain_context, current)
        self.assertEqual(self.local.effective_action(), 'restart')
        self.assertFalse(self.lifecycle.cancel_requested)
        self.lifecycle.finish(lease)
        await self._exited()

    async def test_serve_keeps_zero_and_planned_exit_codes_and_cleans_observers(self):
        for action, expected in (('stop', 0), ('restart', 75), ('update', 75)):
            with self.subTest(action=action):
                runner, lifecycle, _ = self._new_runner()
                lease = lifecycle.try_admit('request')
                task = asyncio.create_task(runner.serve())
                self.serve_tasks.append(task)
                await asyncio.wait_for(runner.server.started.wait(), 1)
                local = runner.local
                self.locals.append(local)
                self.assertTrue(local.begin(action, 'op-a')['ok'])
                self.assertFalse(task.done())
                lifecycle.finish(lease)
                self.assertEqual(await asyncio.wait_for(task, 1), expected)
                self.assertFalse(runner._drain_tasks)
                self.assertFalse(lifecycle._waiters)


class ManagedExitCodeTests(unittest.TestCase):
    def test_run_retains_failure_and_uvicorn_systemexit_codes(self):
        runner = managed_worker.ManagedWorker(
            _app, host='127.0.0.1', port=0, instance_id='instance-a')
        runner.config = SimpleNamespace(get_loop_factory=lambda: None)
        for error, expected in ((RuntimeError('runner unavailable'), 1),
                                (SystemExit(3), 3), (SystemExit('unavailable'), 1)):
            with self.subTest(error=type(error).__name__):
                def fail(coro, factory):
                    coro.close()
                    raise error

                with mock.patch.object(managed_worker, '_run_with_loop_factory', side_effect=fail):
                    self.assertEqual(runner.run(), expected)
