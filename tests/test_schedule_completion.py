"""Native completion policy and startup cancellation with synthetic I/O."""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
import asyncio
import json
import threading
from types import SimpleNamespace

import pytest

from tests.helpers.native_sandbox import ROOT, isolated_admin
from tests.helpers.schedule_runtime import install


@pytest.fixture(autouse=True)
def schedule_runtime(monkeypatch, tmp_path):
    with isolated_admin(monkeypatch, tmp_path):
        rewards = install(ROOT)
        native_stop = rewards.stop_startup_catchup
        monkeypatch.setitem(globals(), 'xr', rewards)
        try:
            yield
        finally:
            native_stop(1.0)


@pytest.mark.parametrize('raw,seconds',[(0,1),(-10,1),(1,1),('300',300),(2.9,2),
    (999999,3600),('bad',None),(float('nan'),None),(None,None)])
def test_bounded_retry_and_unchanged_default_schedule(monkeypatch,raw,seconds):
    from admin import scheduler
    started=datetime(2026,12,5,1)
    completed=started+timedelta(minutes=8)
    fallback=started+timedelta(hours=2)
    row=SimpleNamespace()
    calls=[]
    monkeypatch.setattr(scheduler,'next_run_at',lambda s,n:calls.append((s,n)) or fallback)
    value=scheduler._next_task_run_at(row,started,{'retry_after_seconds':raw},completed_at=completed)
    assert value==(fallback if seconds is None else completed+timedelta(seconds=seconds))
    assert calls==([(row,started)] if seconds is None else [])


def test_scheduled_retry_starts_from_completion(monkeypatch):
    from admin import scheduler
    started=datetime(2026,12,5,1);completed=started+timedelta(minutes=8)
    row=SimpleNamespace(task='xingchi_rewards',id=1,interval_minutes=30,timing_config='',
        last_run_at=None,next_run_at=None,last_result=None)
    monkeypatch.setattr(scheduler,'datetime',SimpleNamespace(utcnow=lambda:completed))
    monkeypatch.setattr(scheduler,'run_task',lambda *_:{'ok':False,'retry_after_seconds':300})
    monkeypatch.setattr('admin.pool.POOL.waf.active',lambda:False)
    scheduler._run_one_body(row,SimpleNamespace(commit=lambda:None,flush=lambda:None),started)
    assert row.last_run_at==started and row.next_run_at==completed+timedelta(seconds=300)


def test_manual_retry_uses_same_completion_policy(monkeypatch):
    from admin.routers import schedules as router
    started=datetime(2026,12,5,1);completed=started+timedelta(minutes=8)
    clock=iter([started,completed])
    row=SimpleNamespace(task='xingchi_rewards',id=1,interval_minutes=30,timing_config='',
        last_run_at=None,next_run_at=None,last_result=None)
    class Query:
        def filter(self,*_,**__):return self
        def first(self):return row
    monkeypatch.setattr(router,'datetime',SimpleNamespace(utcnow=lambda:next(clock)))
    monkeypatch.setattr(router,'run_task',lambda *_:{'ok':False,'retry_after_seconds':300})
    monkeypatch.setattr('admin.pool.POOL.waf.active',lambda:False)
    result=router.run_now(1,None,SimpleNamespace(query=lambda _:Query(),commit=lambda:None))
    assert result['result']['retry_after_seconds']==300
    assert row.last_run_at==started and row.next_run_at==completed+timedelta(seconds=300)


def test_shutdown_cancels_only_the_test_delayed_reward_thread(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from admin import server
    from admin.lifecycle import Lifecycle
    xr._reset_runtime_state()
    lifecycle=Lifecycle();lifecycle.mark_ready();calls=[]
    monkeypatch.setattr('admin.lifecycle.get_lifecycle',lambda:lifecycle)
    monkeypatch.setattr(server,'get_lifecycle',lambda:lifecycle)
    monkeypatch.setattr(server,'_DEGRADED_PROBE',None)
    monkeypatch.setattr(xr,'run_all',lambda *a,**kw:calls.append(a))
    async def noop():pass
    for name in ('_flush_ip_activity','_stop_upstream_connections','_stop_loop_watch'):
        monkeypatch.setattr(server,name,noop)
    @asynccontextmanager
    async def lifespan(_app):
        xr.start_startup_catchup(delay_seconds=60)
        try:yield
        finally:await server.graceful_shutdown()
    try:
        with TestClient(FastAPI(lifespan=lifespan)):
            thread=xr._STARTUP_STATE['thread'];assert thread.is_alive()
        assert not thread.is_alive() and calls==[]
        assert lifecycle.snapshot()['phase']=='stopped'
    finally:
        xr.stop_startup_catchup(1)


@pytest.mark.parametrize('raw,seconds', [
    (float('inf'), None), (float('-inf'), None), ('inf', None),
    ('', None), ([], None), ({}, None), (10**100, 3600),
    (3600, 3600), (3601, 3600), (True, 1), (False, 1)])
def test_additional_retry_input_boundaries(monkeypatch, raw, seconds):
    from admin import scheduler
    started = datetime(2026, 12, 5, 1)
    completed = started + timedelta(minutes=8)
    fallback = started + timedelta(hours=2)
    row = SimpleNamespace(task='other_platform_task')
    calls = []
    monkeypatch.setattr(scheduler, 'next_run_at', lambda s, n: calls.append((s, n)) or fallback)
    actual = scheduler._next_task_run_at(row, started, {'retry_after_seconds': raw}, completed_at=completed)
    assert actual == (fallback if seconds is None else completed + timedelta(seconds=seconds))
    assert calls == ([(row, started)] if seconds is None else [])


@pytest.mark.parametrize('result', [None, {}, [], 'not-a-dict', {'retry_after_seconds': None}])
def test_missing_retry_keeps_calendar_fallback(monkeypatch, result):
    from admin import scheduler
    started = datetime(2026, 12, 5, 1)
    row = SimpleNamespace(task='other_platform_task', interval_minutes=30, timing_config='')
    calls = []
    expected = started + timedelta(hours=2)
    monkeypatch.setattr(scheduler, 'next_run_at', lambda s, n: calls.append((s, n)) or expected)
    assert scheduler._next_task_run_at(row, started, result) == expected
    assert calls == [(row, started)]


def test_retry_defaults_to_supplied_now():
    from admin import scheduler
    now = datetime(2026, 12, 5, 1)
    assert scheduler._next_task_run_at(SimpleNamespace(), now, {'retry_after_seconds': 12}) == now + timedelta(seconds=12)


def _row(task, preset=False):
    return SimpleNamespace(task=task, id=1, interval_minutes=30,
        timing_config='' if preset else '{"mode":"interval"}',
        last_run_at=None, next_run_at=None, last_result=None)


def _db(row):
    class Query:
        def filter(self, *_args, **_kwargs):
            return self
        def first(self):
            return row
    return SimpleNamespace(query=lambda _: Query(), get=lambda *_: None,
                           commit=lambda: None, flush=lambda: None)


@pytest.mark.parametrize('manual', [False, True])
@pytest.mark.parametrize('raises', [False, True])
def test_non_xingchi_completion_keeps_original_calendar_policy(monkeypatch, manual, raises):
    from admin import scheduler
    from admin.routers import schedules as router
    target = router if manual else scheduler
    started = datetime(2026, 12, 5, 1)
    completed = started + timedelta(minutes=8)
    clock = iter([started, completed])
    monkeypatch.setattr(target, 'datetime', SimpleNamespace(utcnow=lambda: next(clock) if manual else completed))
    # Use the actual unchanged calendar dependency, with jitter deterministic.
    monkeypatch.setattr('random.uniform', lambda *_: 0)
    def run(*_):
        if raises:
            raise RuntimeError('synthetic task failure')
        return {'ok': True, 'summary': 'other platform'}
    monkeypatch.setattr(target, 'run_task', run)
    row = _row('synthetic_other_platform_task')
    if manual:
        result = router.run_now(1, None, _db(row))['result']
    else:
        scheduler._run_one_body(row, _db(row), started)
        result = json.loads(row.last_result)
    assert row.last_run_at == started
    assert row.next_run_at == started + timedelta(minutes=30)
    assert bool(result.get('ok')) is (not raises)


@pytest.mark.parametrize('manual', [False, True])
def test_keepalive_retry_pending_has_priority_over_generic_delay(monkeypatch, manual):
    from admin import scheduler
    from admin.routers import schedules as router
    target = router if manual else scheduler
    started = datetime(2026, 12, 5, 1)
    completed = started + timedelta(minutes=8)
    monkeypatch.setattr(target, 'datetime', SimpleNamespace(utcnow=lambda: started if manual else completed))
    monkeypatch.setattr(target, 'run_task', lambda *_: {'retry_pending': True, 'retry_after_seconds': 5})
    def forbidden(*_args, **_kwargs):
        raise AssertionError('keepalive retry_pending must not use generic helper')
    monkeypatch.setattr(target, '_next_task_run_at', forbidden, raising=False)
    row = _row('keepalive_tokens')
    if manual:
        router.run_now(1, None, _db(row))
    else:
        scheduler._run_one_body(row, _db(row), started)
    assert row.next_run_at == started + timedelta(minutes=1)


@pytest.mark.parametrize('pending', [False, True])
def test_keepalive_preset_completion_uses_its_existing_priority(monkeypatch, pending):
    from admin import scheduler
    started = datetime(2026, 12, 5, 1)
    row = _row('keepalive_tokens', preset=True)
    calls = []
    tomorrow = started + timedelta(days=1)
    monkeypatch.setattr(scheduler, '_keepalive_due', lambda *_: True, raising=False)
    monkeypatch.setattr(scheduler, '_next_keepalive_at',
        lambda n, **kw: calls.append((n, kw)) or tomorrow)
    monkeypatch.setattr(scheduler, 'run_task',
        lambda *_: {'retry_pending': pending, 'retry_after_seconds': 5})
    monkeypatch.setattr(scheduler, '_next_task_run_at',
        lambda *_a, **_kw: pytest.fail('preset path reached generic helper'), raising=False)
    scheduler._run_one_body(row, _db(row), started)
    assert row.next_run_at == (started + timedelta(minutes=1) if pending else tomorrow)
    assert calls == ([] if pending else [(started, {'skip_today': True})])


@pytest.mark.parametrize('urgent', [[], [42]])
def test_keepalive_urgent_and_not_due_paths_keep_their_plan(monkeypatch, urgent):
    from admin import scheduler
    started = datetime(2026, 12, 5, 1)
    row = _row('keepalive_tokens', preset=True)
    next_slot = started + timedelta(hours=12)
    runs, marks, plans = [], [], []
    monkeypatch.setattr(scheduler, '_keepalive_due', lambda *_: False, raising=False)
    monkeypatch.setattr(scheduler, '_renewal_sweep_due', lambda *_: True, raising=False)
    monkeypatch.setattr(scheduler, '_renewal_urgent_ids', lambda *_: urgent, raising=False)
    monkeypatch.setattr(scheduler, '_mark_renewal_sweep', lambda *a: marks.append(a), raising=False)
    monkeypatch.setattr(scheduler, '_next_keepalive_at', lambda n, **kw: plans.append((n, kw)) or next_slot)
    monkeypatch.setattr(scheduler, 'run_task', lambda *_: runs.append(True) or
        {'retry_pending': True, 'retry_after_seconds': 5, 'summary': 'synthetic'})
    monkeypatch.setattr(scheduler, '_next_task_run_at',
        lambda *_a, **_kw: pytest.fail('urgent path reached generic helper'), raising=False)
    scheduler._run_one_body(row, _db(row), started)
    assert row.next_run_at == next_slot and plans == [(started, {})]
    assert len(runs) == int(bool(urgent)) and len(marks) == 1
    assert row.last_run_at == (started if urgent else None)


def _private_lifecycle(monkeypatch):
    from admin import server
    from admin.lifecycle import Lifecycle
    xr._reset_runtime_state()
    lifecycle = Lifecycle()
    lifecycle.mark_ready()
    monkeypatch.setattr('admin.lifecycle.get_lifecycle', lambda: lifecycle)
    monkeypatch.setattr(server, 'get_lifecycle', lambda: lifecycle)
    monkeypatch.setattr(server, '_DEGRADED_PROBE', None)
    return server, lifecycle


def test_started_catchup_keeps_lease_and_original_drain(monkeypatch):
    server, lifecycle = _private_lifecycle(monkeypatch)
    started, release, stop_entered, stop_finished = [threading.Event() for _ in range(4)]
    observations = []
    native_stop = xr.stop_startup_catchup
    def work(*_args, **_kwargs):
        started.set()
        assert release.wait(4), 'test failed to release its private worker'
        return {}
    def stop(timeout):
        observations.append((timeout, threading.get_ident(), lifecycle.snapshot()))
        stop_entered.set()
        result = native_stop(timeout)
        observations.append((result, lifecycle.snapshot()))
        stop_finished.set()
        return result
    monkeypatch.setattr(xr, 'run_all', work)
    monkeypatch.setattr(xr, 'stop_startup_catchup', stop)
    async def scenario():
        loop_thread = threading.get_ident()
        assert xr.start_startup_catchup(delay_seconds=0)
        assert await asyncio.to_thread(started.wait, 1)
        worker = xr._STARTUP_STATE['thread']
        assert lifecycle.snapshot()['active_jobs'] == 1
        task = asyncio.create_task(server.graceful_shutdown())
        try:
            assert await asyncio.to_thread(stop_entered.wait, .5), 'shutdown omitted catchup cancellation hook'
            # This must run while the one-second join is still in a worker.
            await asyncio.sleep(.02)
            assert not stop_finished.is_set() and not task.done()
            assert lifecycle.snapshot()['active_jobs'] == 1 and worker.is_alive()
            assert await asyncio.to_thread(stop_finished.wait, 2)
            assert not task.done() and lifecycle.snapshot()['phase'] == 'draining'
            assert lifecycle.snapshot()['active_jobs'] == 1 and worker.is_alive()
            assert observations[0][0] == 1.0 and observations[0][1] != loop_thread
            assert observations[0][2]['phase'] == 'draining'
            assert observations[1][0] is False and observations[1][1]['active_jobs'] == 1
            release.set()
            result = await asyncio.wait_for(task, 2)
            assert result == {'order': ['sealed', 'drained', 'ip_activity', 'upstream_pool', 'loop_watch', 'stopped'],
                              'timed_out': False}
            assert lifecycle.snapshot()['phase'] == 'stopped'
            assert lifecycle.snapshot()['active_jobs'] == 0
        finally:
            release.set()
            await asyncio.wait_for(task, 2)
            native_stop(1)
    try:
        asyncio.run(scenario())
    finally:
        release.set()
        native_stop(1)


def test_already_sealed_lifespan_cancels_delayed_thread_before_drain(monkeypatch):
    server, lifecycle = _private_lifecycle(monkeypatch)
    calls = []
    monkeypatch.setattr(xr, 'run_all', lambda *_a, **_kw: calls.append('work'))
    assert xr.start_startup_catchup(delay_seconds=60)
    worker = xr._STARTUP_STATE['thread']
    lifecycle.begin('shutdown', 'synthetic-already-sealed')
    original_wait = lifecycle.wait_empty
    async def wait_empty():
        assert xr._STARTUP_STATE['cancel'].is_set() and not worker.is_alive()
        calls.append('drain')
        await original_wait()
    monkeypatch.setattr(lifecycle, 'wait_empty', wait_empty)
    try:
        result = asyncio.run(server.graceful_shutdown())
        assert calls == ['drain'] and result['timed_out'] is False
        assert lifecycle.snapshot()['operation_id'] == 'synthetic-already-sealed'
    finally:
        xr.stop_startup_catchup(1)


def test_catchup_cancel_failure_does_not_replace_original_cleanup(monkeypatch):
    server, lifecycle = _private_lifecycle(monkeypatch)
    calls = []
    def stop(timeout):
        assert lifecycle.snapshot()['phase'] == 'draining' and timeout == 1.0
        calls.append('cancel')
        raise RuntimeError('synthetic cancellation failure')
    monkeypatch.setattr(xr, 'stop_startup_catchup', stop)
    async def flush():
        calls.append('flush')
    monkeypatch.setattr(server, '_flush_ip_activity', flush)
    result = asyncio.run(server.graceful_shutdown())
    assert calls == ['cancel', 'flush']
    assert result['order'] == ['sealed', 'drained', 'ip_activity', 'upstream_pool', 'loop_watch', 'stopped']
    assert lifecycle.snapshot()['phase'] == 'stopped'
