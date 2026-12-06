"""Native reward summary producer to scheduler/router completion consumers."""
from datetime import datetime, timedelta
import json
from types import SimpleNamespace

import pytest

from tests.helpers.native_sandbox import ROOT, isolated_admin
from tests.helpers.schedule_runtime import install


@pytest.fixture(autouse=True)
def schedule_runtime(monkeypatch, tmp_path):
    with isolated_admin(monkeypatch, tmp_path):
        rewards = install(ROOT)
        native_stop = rewards.stop_startup_catchup
        try:
            yield
        finally:
            native_stop(1.0)


@pytest.mark.parametrize('manual', [False, True])
@pytest.mark.parametrize('list_failed', [False, True])
def test_native_reward_retry_result_reaches_ordinary_completion(monkeypatch, manual, list_failed):
    from admin import scheduler
    from admin.routers import schedules as router
    from admin.platform.xingchi import platform_gateway as pg
    from admin.platform.xingchi.services import rewards
    target = router if manual else scheduler
    started = datetime(2026, 12, 6, 1)
    completed = started + timedelta(minutes=8)
    clock = iter((started, completed))
    monkeypatch.setattr(target, 'datetime', SimpleNamespace(utcnow=lambda: next(clock) if manual else completed))
    monkeypatch.setattr('random.uniform', lambda *_: 0)
    calls = []
    payload = dict(ok=0, total=0, results=[], trigger='schedule',
                   error='account_list_failed' if list_failed else '')
    def run_all(trigger, **kwargs):
        calls.append((trigger, kwargs))
        return payload
    monkeypatch.setattr(rewards, 'run_all', run_all)
    monkeypatch.setattr(target, 'run_task', lambda *_: pg._run_rewards_all())
    row = SimpleNamespace(id=1, task='xingchi_rewards', interval_minutes=30,
        timing_config='{"mode":"interval"}', last_run_at=None, next_run_at=None, last_result=None)
    class Query:
        def filter(self, *_args, **_kwargs): return self
        def first(self): return row
    db = SimpleNamespace(query=lambda _: Query(), get=lambda *_: None,
                         commit=lambda: None, flush=lambda: None)
    if manual:
        result = router.run_now(1, None, db)['result']
    else:
        scheduler._run_one_body(row, db, started)
        result = json.loads(row.last_result)
    assert calls == [('schedule', {'budget_seconds': 300})]
    assert row.last_run_at == started
    assert result['error'] == payload['error']
    if list_failed:
        assert result['ok'] is False
        assert result['retry_after_seconds'] == 300
        assert row.next_run_at == completed + timedelta(seconds=300)
    else:
        assert 'retry_after_seconds' not in result
        assert row.next_run_at == started + timedelta(minutes=30)
