"""Startup/probe/catchup integration using complete native definitions.

The fixture compiles complete functions/classes from this repository with
synthetic ORM/configuration and task I/O. It does not cold-import the server or
claim a complete service startup. Unrelated background loops remain deferred.
"""
import asyncio
import threading
import time
import unittest

import pytest

from tests.helpers.native_sandbox import ROOT, isolated_admin
from tests.helpers.startup_runtime import Runtime

STEPS = ['runtime_settings', 'wb_paths', 'session_purge', 'scheduler', 'post_login']
ORDER = ['sealed', 'drained', 'ip_activity', 'upstream_pool', 'loop_watch', 'stopped']

class StartupHookTests(unittest.TestCase):
    @pytest.fixture(autouse=True)
    def runtime(self, monkeypatch, tmp_path):
        with isolated_admin(monkeypatch, tmp_path):
            self.r = Runtime(ROOT)
            try:
                yield
            finally:
                self.r.close()
    def assert_once_init(self):
        self.assertEqual([c for c in self.r.calls if c in STEPS], STEPS)
    def assert_tracked_run(self):
        self.r.wait_run()
        self.r.join_worker()
        self.assertEqual(len(self.r.runs), 1)
        self.assertEqual(self.r.runs[0]['trigger'], 'startup')
        self.assertEqual(self.r.runs[0]['phase'], 'ready')
        self.assertEqual(self.r.runs[0]['active_jobs'], 1)
        self.assertEqual(self.r.lifecycle.snapshot()['active_jobs'], 0)
    def test_normal_startup_schedules_while_starting_then_runs_only_after_ready(self):
        r = self.r
        native_publish = r.server._publish_readiness
        def observe_publish(**kwargs):
            self.assertEqual(len(r.start_calls), 1, 'missing startup catchup hook at real _startup publication point')
            self.assertEqual(r.start_calls[0]['phase'], 'starting')
            self.assertTrue(r.start_calls[0]['queued'])
            self.assertEqual(r.calls[-1], 'post_login')
            r.release_delay()
            self.assertTrue(r.cancel.ready_wait.wait(1))
            self.assertEqual(r.runs, [])
            self.assertEqual(r.lifecycle.snapshot()['phase'], 'starting')
            return native_publish(**kwargs)
        r.server._publish_readiness = observe_publish
        r.server._startup()
        self.assertEqual(r.lifecycle.snapshot()['phase'], 'ready')
        self.assert_once_init()
        self.assert_tracked_run()
    def test_degraded_startup_actual_probe_callback_schedules_once_on_recovery(self):
        r = self.r
        r.db_ready = False
        r.probe_result = (False, 'synthetic-unavailable')
        r.server._startup()
        probe = r.server._DEGRADED_PROBE
        self.assertIsNotNone(probe)
        self.assertIs(probe._on_recovered, r.server._init_after_database_ready)
        self.assertEqual(r.start_calls, [])
        self.assertEqual([c for c in r.calls if c in STEPS], [])
        self.assertEqual(probe.poke(), 'unavailable')
        self.assertEqual(r.start_calls, [])
        r.probe_result = (True, '')
        native_mark = r.lifecycle.mark_ready
        def observe_mark(**kwargs):
            self.assertEqual(len(r.start_calls), 1)
            self.assertEqual(r.start_calls[0]['phase'], 'starting')
            self.assertEqual(r.runs, [])
            return native_mark(**kwargs)
        r.lifecycle.mark_ready = observe_mark
        self.assertEqual(probe.poke(), 'ready')
        self.assertEqual(probe.poke(), 'phase_closed')
        self.assert_once_init()
        self.assertEqual(len(r.threads), 1)
        r.release_delay()
        self.assert_tracked_run()
    def test_repeated_shared_init_uses_native_live_thread_and_time_dedup(self):
        r = self.r
        first = r.server._init_after_database_ready()
        second = r.server._init_after_database_ready()
        self.assertEqual(first['steps'], STEPS + ['xingchi_startup_catchup_queued'])
        self.assertEqual(second['steps'], STEPS)
        self.assertEqual(len(r.threads), 1)
        self.assertEqual([s['queued'] for s in r.start_calls], [True, False])
        r.lifecycle.mark_ready()
        r.release_delay()
        self.assert_tracked_run()
        third = r.server._init_after_database_ready()
        self.assertEqual(third['steps'], STEPS)
        self.assertEqual(len(r.threads), 1)
        self.assertEqual([s['queued'] for s in r.start_calls], [True, False, False])
        self.assertEqual([c for c in r.calls if c in STEPS], STEPS * 3)
    def test_false_is_only_not_queued_and_does_not_repeat_startup_initialization(self):
        r = self.r
        r.rewards._STARTUP_STATE['at'] = r.clock
        r.server._startup()
        self.assertEqual(r.lifecycle.snapshot()['phase'], 'ready')
        self.assert_once_init()
        self.assertEqual([s['queued'] for s in r.start_calls], [False])
        self.assertEqual(r.threads, [])
    def check_optional_exception(self, degraded):
        r = self.r
        raised = []
        def failing_schedule():
            raised.append(r.lifecycle.snapshot()['phase'])
            raise RuntimeError('synthetic scheduling failure')
        r.rewards.start_startup_catchup = failing_schedule
        r.db_ready = not degraded
        r.server._startup()
        if degraded:
            self.assertEqual(raised, [])
            self.assertEqual(r.server._DEGRADED_PROBE.poke(), 'ready')
            self.assertEqual(r.server._DEGRADED_PROBE.poke(), 'phase_closed')
        self.assertEqual(raised, ['starting'])
        self.assert_once_init()
        self.assertEqual(r.lifecycle.snapshot()['phase'], 'ready')
        self.assertEqual(r.threads, [])
    def test_optional_exception_does_not_block_normal_readiness(self):
        self.check_optional_exception(False)
    def test_optional_exception_does_not_repeat_recovery_or_block_readiness(self):
        self.check_optional_exception(True)
    def test_real_startup_then_shutdown_cancels_native_delay_off_loop(self):
        r = self.r
        r.server._startup()
        self.assertEqual(len(r.threads), 1)
        self.assertTrue(r.cancel.delay_entered.wait(1))
        async def scenario():
            ticks = []
            async def pulse():
                for _ in range(4):
                    ticks.append(True)
                    await asyncio.sleep(0)
            result, _ = await asyncio.gather(r.server.graceful_shutdown(), pulse())
            self.assertEqual(result, {'order': ORDER, 'timed_out': False})
            self.assertEqual(len(ticks), 4)
        asyncio.run(scenario())
        self.assertEqual(r.runs, [])
        self.assertTrue(r.cancel.is_set())
        self.assertEqual(r.stop_results[0]['timeout'], 1.0)
        self.assertNotEqual(r.stop_results[0]['thread'], threading.current_thread().name)
        self.assertEqual(r.stop_results[0]['phase'], 'draining')
        self.assertEqual(r.cleanups, ['ip_activity', 'upstream_pool', 'loop_watch'])
    def test_shutdown_before_ready_cancels_and_late_publish_cannot_reopen(self):
        r = self.r
        result = r.server._init_after_database_ready()
        self.assertIn('xingchi_startup_catchup_queued', result['steps'])
        self.assertEqual(r.lifecycle.snapshot()['phase'], 'starting')
        closed = asyncio.run(r.server.graceful_shutdown())
        self.assertEqual(closed['order'], ORDER)
        self.assertEqual(r.runs, [])
        self.assertEqual(r.server._publish_readiness(db_ok=True, init_ok=True, tables_ok=True)['phase'], 'stopped')
        self.assertEqual(r.server._init_after_database_ready()['steps'], STEPS)
        self.assertEqual([s['queued'] for s in r.start_calls], [True, False])
        self.assertEqual(len(r.threads), 1)
    def test_admitted_hook_task_stays_in_original_drain_after_stop_join_false(self):
        r = self.r
        r.run_release.clear()
        r.server._startup()
        r.release_delay()
        r.wait_run()
        self.assertEqual(r.lifecycle.snapshot()['active_jobs'], 1)
        entered_drain = threading.Event()
        native_wait = r.lifecycle.wait_empty
        async def observe_wait():
            entered_drain.set()
            await native_wait()
        r.lifecycle.wait_empty = observe_wait
        async def scenario():
            task = asyncio.create_task(r.server.graceful_shutdown())
            ticks = 0
            deadline = time.monotonic() + 2
            while not entered_drain.is_set() and time.monotonic() < deadline:
                ticks += 1
                await asyncio.sleep(.01)
            self.assertTrue(entered_drain.is_set())
            self.assertGreater(ticks, 3)
            self.assertEqual(r.stop_results[0]['result'], False)
            self.assertEqual(r.stop_results[0]['timeout'], 1.0)
            self.assertFalse(task.done())
            self.assertEqual(r.lifecycle.snapshot()['phase'], 'draining')
            self.assertEqual(r.lifecycle.snapshot()['active_jobs'], 1)
            self.assertEqual(r.cleanups, [])
            r.run_release.set()
            result = await asyncio.wait_for(task, 1)
            self.assertEqual(result, {'order': ORDER, 'timed_out': False})
        asyncio.run(scenario())
        r.join_worker()
        self.assertEqual(r.lifecycle.snapshot()['active_jobs'], 0)
        self.assertEqual(r.lifecycle.snapshot()['phase'], 'stopped')
    def test_ordered_shutdown_then_new_startup_never_runs_old_generation_worker(self):
        r = self.r
        r.server._startup()
        old_instance = r.lifecycle.snapshot()['instance_id']
        old_thread = r.threads[0]
        old_cancel = r.cancel
        asyncio.run(r.server.graceful_shutdown())
        self.assertFalse(old_thread.is_alive())
        self.assertTrue(old_cancel.is_set())
        self.assertEqual(r.runs, [])
        r.server._startup()
        new_instance = r.lifecycle.snapshot()['instance_id']
        self.assertNotEqual(old_instance, new_instance)
        self.assertEqual(len(r.threads), 2)
        self.assertEqual([s['queued'] for s in r.start_calls], [True, True])
        old_cancel.release_delay.set()
        r.release_delay()
        self.assert_tracked_run()
        self.assertEqual([item['instance_id'] for item in r.runs], [new_instance])
    def test_late_degraded_probe_after_shutdown_cannot_schedule_or_reopen(self):
        r = self.r
        r.db_ready = False
        r.server._startup()
        probe = r.server._DEGRADED_PROBE
        entered, release = threading.Event(), threading.Event()
        def blocked_probe():
            entered.set()
            assert release.wait(2)
            return True, ''
        probe._probe = blocked_probe
        result = []
        thread = threading.Thread(target=lambda: result.append(probe.poke()), name='synthetic-probe-caller')
        thread.start()
        try:
            self.assertTrue(entered.wait(1))
            asyncio.run(r.server.graceful_shutdown())
            release.set()
            thread.join(1)
            self.assertFalse(thread.is_alive())
            self.assertEqual(result, ['phase_closed'])
            self.assertEqual(r.start_calls, [])
            self.assertEqual(r.lifecycle.snapshot()['phase'], 'stopped')
        finally:
            release.set()
            thread.join(2)

    def test_generation_changed_before_worker_admission_exits_without_job(self):
        r = self.r
        r.server._init_after_database_ready()
        old_instance = r.lifecycle.snapshot()['instance_id']
        r.lifecycle.reset()
        r.lifecycle.mark_ready()
        self.assertNotEqual(r.lifecycle.snapshot()['instance_id'], old_instance)
        r.release_delay()
        r.join_worker()
        self.assertEqual(r.runs, [])
        self.assertEqual(r.lifecycle.snapshot()['active_jobs'], 0)

    def test_seal_while_start_waits_for_native_lock_rejects_new_worker(self):
        r = self.r
        captured = threading.Event()
        native_snapshot = r.lifecycle.snapshot
        def snapshot():
            value = native_snapshot()
            if threading.current_thread().name == 'synthetic-start-caller':
                captured.set()
            return value
        r.lifecycle.snapshot = snapshot
        results = []
        caller = threading.Thread(target=lambda: results.append(r.native_start()),
                                  name='synthetic-start-caller')
        with r.rewards._STARTUP_LOCK:
            caller.start()
            self.assertTrue(captured.wait(1))
            r.lifecycle.begin('shutdown', 'synthetic-seal')
        caller.join(1)
        self.assertFalse(caller.is_alive())
        self.assertEqual(results, [False])
        self.assertEqual(r.threads, [])
        self.assertEqual(r.runs, [])
        self.assertEqual(r.lifecycle.snapshot()['active_jobs'], 0)
