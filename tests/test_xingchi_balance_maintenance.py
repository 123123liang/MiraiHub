"""Automatic balance maintenance uses synthetic accounts and offline upstreams."""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import threading
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tests.helpers.native_sandbox import isolated_admin


@pytest.fixture
def pool(monkeypatch, tmp_path):
    with isolated_admin(monkeypatch, tmp_path) as modules:
        for name, relative in (
            ('admin.platform.xingchi', 'admin/platform/xingchi'),
            ('admin.platform.xingchi.services', 'admin/platform/xingchi/services'),
            ('admin.platform.xingchi.core', 'admin/platform/xingchi/core'),
        ):
            modules.package(name, relative)
        rewards = modules.native('admin.platform.xingchi.services.rewards')
        accounts = modules.native('admin.platform.xingchi.services.accounts')
        models = modules.native('admin.models')
        engine = create_engine('sqlite:///' + (tmp_path / 'synthetic.sqlite3').as_posix(),
                               connect_args={'check_same_thread': False})
        for table in (models.Account, models.XingchiRewardState, models.XingchiRewardEvent):
            table.__table__.create(engine)
        Session = sessionmaker(bind=engine, expire_on_commit=False)
        monkeypatch.setattr(modules.get('admin.db'), 'SessionLocal', Session)
        monkeypatch.setattr(rewards, 'SessionLocal', Session)
        monkeypatch.setenv('XINGCHI_REWARD_DELAY', '0')
        monkeypatch.setattr(rewards, '_site_now', lambda: datetime(2026, 12, 5, 0))
        with Session() as db:
            db.add(models.Account(id=1, platform='xingchi', uid='synthetic-1',
                status='active', balance_remain=99, auth_json=json.dumps({
                    'access_token': 'synthetic-access', 'refresh_token': 'synthetic-refresh',
                    'balance': 99.25, 'retained': {'value': 1}})))
            db.commit()

        def row():
            with Session() as db:
                return db.get(models.Account, 1)

        state = SimpleNamespace(modules=modules, rewards=rewards, accounts=accounts,
            models=models, Session=Session, row=row, patch=monkeypatch, calls=[],
            values=[50.0, 355.5], tickets=1, claimed=False, checkin_enabled=True,
            me_status=200, me_code=0, me_payload=None, daily_limit=0, draws_today=0,
            draw_failure=None, checkin_failure=None, before_call=None)

        def upstream(path, *, method='GET', **kwargs):
            state.calls.append((path, method, kwargs))
            if state.before_call:
                state.before_call(path, method)
            if path.startswith('/api/v1/auth/me'):
                value = state.values.pop(0) if len(state.values) > 1 else state.values[0]
                data = {'balance': value} if state.me_payload is None else state.me_payload
                return state.me_status, dict(code=state.me_code, data=data)
            if path == '/api/v1/user/checkin':
                if method == 'GET':
                    return 200, dict(code=0, data=dict(today='2026-12-05',
                        claimed_today=state.claimed, enabled=state.checkin_enabled))
                if state.checkin_failure:
                    return state.checkin_failure
                state.claimed = True
                return 200, dict(code=0, data=dict(amount=300, new_balance=350))
            if path == '/api/v1/lottery':
                return 200, dict(code=0, data=dict(available_tickets=state.tickets,
                    used_tickets=0, daily_limit=state.daily_limit, draws_today=state.draws_today))
            if path == '/api/v1/lottery/draw':
                if state.draw_failure:
                    return state.draw_failure
                state.tickets -= 1
                return 200, dict(code=0, data=dict(prize_kind='balance',
                    prize_amount=5, available_tickets=state.tickets, prize_index=0))
            raise AssertionError('unexpected synthetic upstream path')

        monkeypatch.setattr(rewards.pg, '_req', upstream)
        try:
            yield state
        finally:
            engine.dispose()


def maintenance(pool):
    module = pool.modules.native('admin.platform.xingchi.services.balance')
    pool.patch.setattr(module, 'SessionLocal', pool.Session)
    return module


def posts(pool):
    return [path for path, method, _ in pool.calls if method == 'POST']


def test_equal_threshold_is_low_balance_outside_daily_window(pool):
    with pool.Session() as db:
        assert pool.rewards._checkin_allowed(db, 1, '2026-12-05',
            'balance', 50.0, datetime(2026, 12, 5, 0)) == (True, 'low_balance')


@pytest.mark.parametrize('value, expected', [(50.01, False), (50.0, True),
    (49.9, True), (0.0, True)])
def test_live_threshold_controls_only_checkin_and_draw(pool, value, expected):
    module = maintenance(pool)
    pool.values = [value, 355.5]
    result = module.run_account(1)
    assert result['ok']
    assert bool(posts(pool)) is expected
    assert all('blind-box' not in path for path, _, _ in pool.calls)
    assert result['balance'] == (355.5 if expected else value)
    with pool.Session() as db:
        row = db.get(pool.models.Account, 1)
        assert json.loads(row.auth_json)['balance'] == result['balance']
        assert row.balance_synced_at is not None


@pytest.mark.parametrize('value', [None, 'invalid', float('nan'), float('inf'), -float('inf'), True])
def test_unknown_balance_never_runs_rewards_or_overwrites_snapshot(pool, value):
    module = maintenance(pool)
    pool.values = [value]
    result = module.run_account(1)
    assert not result['ok'] and result['balance'] is None
    assert posts(pool) == []
    assert json.loads(pool.row().auth_json)['balance'] == 99.25
    assert pool.row().balance_synced_at is None


@pytest.mark.parametrize('status, code', [(503, 0), (200, 1)])
def test_read_failure_preserves_unknown_semantics(pool, status, code):
    module = maintenance(pool)
    pool.me_status, pool.me_code = status, code
    result = module.run_account(1)
    assert not result['ok'] and result['balance'] is None
    assert posts(pool) == [] and pool.row().balance_synced_at is None


def test_refresh_is_single_flight_and_rate_limited(pool):
    module = maintenance(pool)
    entered, proceed = threading.Event(), threading.Event()
    def block(path, method):
        if path.startswith('/api/v1/auth/me'):
            entered.set()
            assert proceed.wait(3)
    pool.before_call = block
    results = []
    thread = threading.Thread(target=lambda: results.append(module.run_account(1)))
    thread.start()
    assert entered.wait(3)
    other = module.run_account(1)
    proceed.set()
    thread.join(5)
    assert not thread.is_alive()
    assert other['skipped'] in ('throttled', 'busy')
    count = len(pool.calls)
    assert module.run_account(1)['skipped'] == 'throttled'
    assert len(pool.calls) == count


def test_existing_reward_slot_excludes_maintenance(pool):
    module = maintenance(pool)
    assert pool.rewards._acquire_slot(1)
    try:
        assert module.run_account(1)['skipped'] == 'busy'
        assert pool.calls == []
    finally:
        pool.rewards._release_slot(1)
    assert module.run_account(1)['ok']


def test_low_reward_checks_have_durable_cooldown(pool):
    module = maintenance(pool)
    clock = [1000.0]
    pool.patch.setattr(module.time, 'monotonic', lambda: clock[0])
    pool.values = [0.0, 0.0]
    assert module.run_account(1)['rewards_checked']
    first_posts = len(posts(pool))
    clock[0] += module.REFRESH_TTL_SECONDS + 1
    with pool.Session() as db:
        row = db.get(pool.models.Account, 1)
        row.balance_synced_at = datetime.utcnow() - timedelta(seconds=61)
        db.commit()
    module._LOW_NEXT.clear()
    result = module.run_account(1)
    assert result['ok'] and not result['rewards_checked']
    assert len(posts(pool)) == first_posts


@pytest.mark.parametrize('tickets, limit, used, expected', [(0, 0, 0, 0),
    (999, 0, 0, 20), (10, 3, 2, 1), (10, 3, 3, 0)])
def test_draws_obey_opportunities_and_hard_budget(pool, tickets, limit, used, expected):
    module = maintenance(pool)
    pool.tickets, pool.daily_limit, pool.draws_today = tickets, limit, used
    result = module.run_account(1)
    assert result['drawn'] == expected
    assert posts(pool).count('/api/v1/lottery/draw') == expected


def test_claimed_checkin_and_busy_draw_are_not_repeated(pool):
    module = maintenance(pool)
    pool.claimed = True
    pool.draw_failure = (429, dict(reason='LOTTERY_BUSY'))
    result = module.run_account(1)
    assert result['checkin']['status'] == 'already'
    assert posts(pool) == ['/api/v1/lottery/draw']
    assert pool.rewards._busy_remaining(1) > 0


def test_successful_rewards_force_balance_reread(pool):
    module = maintenance(pool)
    result = module.run_account(1)
    assert result['balance'] == 355.5
    assert len([path for path, _, _ in pool.calls if path.startswith('/api/v1/auth/me')]) == 2
    assert json.loads(pool.row().auth_json)['balance'] == 355.5


def test_failed_post_reward_reread_does_not_persist_pre_reward_balance(pool):
    module = maintenance(pool)
    reads = [0]
    def fail_second(path, method):
        if path.startswith('/api/v1/auth/me'):
            reads[0] += 1
            if reads[0] == 2:
                pool.me_status = 503
    pool.before_call = fail_second
    result = module.run_account(1)
    assert not result['ok'] and result['balance'] is None
    assert json.loads(pool.row().auth_json)['balance'] == 99.25
    assert pool.row().balance_synced_at is None


@pytest.mark.parametrize('mode', ['disable', 'delete'])
def test_cleanup_during_read_stops_followups_and_never_restores_row(pool, mode):
    module = maintenance(pool)
    def clean(path, method):
        if path.startswith('/api/v1/auth/me'):
            with pool.Session() as db:
                pool.accounts.cleanup_inactive_accounts(db, [1], mode=mode)
    pool.before_call = clean
    result = module.run_account(1)
    assert result['skipped'] == 'inactive'
    assert posts(pool) == []
    row = pool.row()
    assert row is None if mode == 'delete' else row.status == 'disabled'
    with pool.Session() as db:
        assert db.query(pool.models.XingchiRewardEvent).count() == 0
        assert db.query(pool.models.XingchiRewardState).count() == 0


def test_concurrent_auth_rotation_is_preserved(pool):
    module = maintenance(pool)
    pool.values = [88.8]
    def rotate(path, method):
        with pool.Session() as db:
            row = db.get(pool.models.Account, 1)
            info = json.loads(row.auth_json)
            info['refresh_token'] = 'synthetic-refresh-next'
            info['retained']['value'] = 2
            row.auth_json = json.dumps(info)
            db.commit()
    pool.before_call = rotate
    assert module.run_account(1)['ok']
    info = json.loads(pool.row().auth_json)
    assert info['refresh_token'] == 'synthetic-refresh-next'
    assert info['retained']['value'] == 2 and info['balance'] == 88.8


def test_zero_invalidation_occurs_only_after_commit(pool):
    module = maintenance(pool)
    pool.values = [0.0, 0.0]
    invalidated = []
    def drop(aid):
        assert json.loads(pool.row().auth_json)['balance'] == 0.0
        invalidated.append(aid)
    pool.patch.setattr(pool.accounts, 'sticky_drop_account', drop)
    assert module.run_account(1)['ok']
    assert invalidated == [1]


def test_balance_commit_failure_rolls_back_without_invalidation(pool):
    module = maintenance(pool)
    pool.values = [0.0]
    invalidated = []
    pool.patch.setattr(pool.accounts, 'sticky_drop_account', invalidated.append)
    native = pool.Session
    class FailingSession(native.class_):
        def commit(self):
            raise RuntimeError('synthetic commit failure')
    failing = sessionmaker(bind=native.kw['bind'], class_=FailingSession, expire_on_commit=False)
    pool.patch.setattr(module, 'SessionLocal', failing)
    result = module.run_account(1)
    assert not result['ok'] and invalidated == []
    assert json.loads(pool.row().auth_json)['balance'] == 99.25


def test_cancellation_after_read_stops_rewards_and_persistence(pool):
    module = maintenance(pool)
    cancel = threading.Event()
    pool.before_call = lambda path, method: cancel.set()
    result = module.run_account(1, cancelled=cancel.is_set)
    assert result['skipped'] == 'cancelled'
    assert posts(pool) == [] and pool.row().balance_synced_at is None
    assert pool.rewards._acquire_slot(1)
    pool.rewards._release_slot(1)


def test_expired_account_budget_starts_no_upstream_call(pool):
    module = maintenance(pool)
    result = module.run_account(1, deadline_monotonic=module.time.monotonic() - 1)
    assert result['skipped'] == 'budget_exceeded'
    assert pool.calls == []


def test_persisted_refresh_ttl_survives_runtime_reset(pool):
    module = maintenance(pool)
    pool.values = [88.8]
    assert module.run_account(1)['ok']
    module._NEXT_REFRESH.clear()
    count = len(pool.calls)
    assert module.run_account(1)['skipped'] == 'throttled'
    assert len(pool.calls) == count


def test_newer_observation_is_not_overwritten(pool):
    module = maintenance(pool)
    pool.values = [88.8]
    def newer(path, method):
        with pool.Session() as db:
            row = db.get(pool.models.Account, 1)
            info = json.loads(row.auth_json)
            info['balance'] = 123.45
            row.auth_json = json.dumps(info)
            row.balance_synced_at = datetime.utcnow()
            db.commit()
    pool.before_call = newer
    assert module.run_account(1)['skipped'] == 'newer_observation'
    assert json.loads(pool.row().auth_json)['balance'] == 123.45


def test_account_lock_is_not_held_during_regular_upstream_io(pool):
    module = maintenance(pool)
    completed = threading.Event()
    def clean(path, method):
        def apply():
            with pool.Session() as db:
                pool.accounts.cleanup_inactive_accounts(db, [1])
            completed.set()
        cleaner = threading.Thread(target=apply)
        cleaner.start()
        assert completed.wait(3), 'ordinary upstream I/O held the account lock'
        cleaner.join(3)
    pool.before_call = clean
    assert module.run_account(1)['skipped'] == 'inactive'
    assert posts(pool) == [] and pool.row().status == 'disabled'


def test_all_request_timeouts_use_remaining_account_budget(pool):
    module = maintenance(pool)
    assert module.run_account(1)['ok']
    assert all(0 < kwargs['timeout'] <= module.ACCOUNT_BUDGET_SECONDS
               for _, _, kwargs in pool.calls)


def test_budget_expiry_after_first_request_stops_followups(pool):
    module = maintenance(pool)
    clock = [1000.0]
    pool.patch.setattr(module.time, 'monotonic', lambda: clock[0])
    pool.before_call = lambda path, method: clock.__setitem__(0, 1031.0)
    assert module.run_account(1)['skipped'] == 'budget_exceeded'
    assert len(pool.calls) == 1 and posts(pool) == []


def test_cancelled_token_refresh_is_persisted_before_stopping(pool):
    module = maintenance(pool)
    cancel = threading.Event()
    with pool.Session() as db:
        row = db.get(pool.models.Account, 1)
        info = json.loads(row.auth_json)
        info.pop('access_token')
        row.auth_json = json.dumps(info)
        db.commit()
    def rotate(path, **kwargs):
        assert path == '/api/v1/auth/refresh'
        cancel.set()
        return 200, dict(code=0, data=dict(access_token='synthetic-access-next',
                                          refresh_token='synthetic-refresh-next'))
    pool.patch.setattr(pool.rewards.pg, '_req', rotate)
    assert module.run_account(1, cancelled=cancel.is_set)['skipped'] == 'cancelled'
    info = json.loads(pool.row().auth_json)
    assert info['refresh_token'] == 'synthetic-refresh-next'
    assert info['access_token'] == 'synthetic-access-next'
    assert pool.row().balance_synced_at is None


def lifecycle(pool):
    module = pool.modules.native('admin.lifecycle')
    state = module.Lifecycle()
    pool.patch.setattr(module, '_SINGLETON', state)
    return state


def test_worker_waits_for_readiness_and_stop_cancels_wait(pool):
    module = maintenance(pool)
    state = lifecycle(pool)
    assert module.start() and not module.start()
    assert pool.calls == [] and state.snapshot()['active_jobs'] == 0
    assert module.stop()
    assert pool.calls == [] and state.snapshot()['active_jobs'] == 0


def test_worker_shutdown_keeps_inflight_job_visible_until_return(pool):
    module = maintenance(pool)
    state = lifecycle(pool)
    entered, proceed = threading.Event(), threading.Event()
    def block(path, method):
        entered.set()
        assert proceed.wait(3)
    pool.before_call = block
    state.mark_ready()
    assert module.start()
    try:
        assert entered.wait(3)
        assert state.snapshot()['active_jobs'] == 1
        state.begin('shutdown', 'synthetic-shutdown')
        assert not module.stop(0)
        assert state.snapshot()['active_jobs'] == 1
        proceed.set()
        assert module.stop(3)
        assert state.snapshot()['active_jobs'] == 0
        assert len(pool.calls) == 1 and posts(pool) == []
        assert not module.start()
    finally:
        proceed.set()
        module.stop(3)


def test_worker_generation_change_discards_old_result(pool):
    module = maintenance(pool)
    state = lifecycle(pool)
    state.mark_ready()
    entered, proceed = threading.Event(), threading.Event()
    def block(path, method):
        entered.set()
        assert proceed.wait(3)
    pool.before_call = block
    assert module.start()
    try:
        assert entered.wait(3)
        state.reset(instance_id='synthetic-next-generation')
        proceed.set()
        assert module.stop(3)
        assert posts(pool) == [] and pool.row().balance_synced_at is None
        assert state.snapshot()['active_jobs'] == 0
    finally:
        proceed.set()
        module.stop(3)


def test_batch_budget_rotates_to_remaining_accounts(pool):
    module = maintenance(pool)
    with pool.Session() as db:
        for aid in (2, 3):
            db.add(pool.models.Account(id=aid, platform='xingchi', status='active',
                                       uid='synthetic-%d' % aid, auth_json='{}'))
        db.commit()
    clock = [1000.0]
    seen = []
    pool.patch.setattr(module.time, 'monotonic', lambda: clock[0])
    def attempt(aid, **kwargs):
        seen.append(aid)
        clock[0] += 2
        return dict(ok=True, skipped='')
    pool.patch.setattr(module, 'run_account', attempt)
    result = module.run_all(budget_seconds=1)
    assert seen == [1] and result['deferred'] == 2
    module.run_all(budget_seconds=1)
    assert seen == [1, 2]


def test_legacy_refresh_task_uses_shared_maintenance_and_cancellation(pool):
    module = maintenance(pool)
    state = lifecycle(pool)
    state.mark_ready()
    callbacks = []
    def run(**kwargs):
        callbacks.append(kwargs['cancelled'])
        return {'ok': 1, 'failed': 0, 'results': []}
    pool.patch.setattr(module, 'run_all', run)
    assert pool.rewards.pg._run_refresh_balance()['ok'] == 1
    assert callbacks[0]() is False
    state.begin('shutdown', 'synthetic-shutdown')
    assert callbacks[0]() is True


def test_draw_spacing_is_cancellable_without_another_post(pool):
    module = maintenance(pool)
    cancel = threading.Event()
    pool.tickets = 10
    pool.patch.setenv('XINGCHI_REWARD_DELAY', '5')
    waits = []
    def wait(seconds):
        waits.append(seconds)
        cancel.set()
    pool.patch.setattr(module.time, 'sleep', wait)
    result = module.run_account(1, cancelled=cancel.is_set)
    assert result['skipped'] == 'cancelled'
    assert len(waits) == 1 and waits[0] <= .05
    assert posts(pool).count('/api/v1/lottery/draw') == 1


def test_draw_spacing_cannot_exceed_account_deadline(pool):
    module = maintenance(pool)
    clock = [1000.0]
    pool.tickets = 999
    pool.patch.setenv('XINGCHI_REWARD_DELAY', '5')
    pool.patch.setattr(module.time, 'monotonic', lambda: clock[0])
    pool.patch.setattr(module.time, 'sleep', lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    result = module.run_account(1, deadline_monotonic=1000.2)
    assert result['skipped'] == 'budget_exceeded'
    assert clock[0] <= 1000.2
    assert posts(pool).count('/api/v1/lottery/draw') == 1


def test_disabled_checkin_and_no_tickets_cause_no_reward_post(pool):
    module = maintenance(pool)
    pool.checkin_enabled, pool.tickets = False, 0
    assert module.run_account(1)['ok']
    assert posts(pool) == []


def test_failed_reads_consume_refresh_reservation_without_cached_zero_actions(pool):
    module = maintenance(pool)
    with pool.Session() as db:
        row = db.get(pool.models.Account, 1)
        info = json.loads(row.auth_json)
        info['balance'] = 0.0
        row.auth_json = json.dumps(info)
        db.commit()
    pool.me_status = 503
    assert module.run_account(1)['skipped'] == 'balance_unknown'
    count = len(pool.calls)
    assert module.run_account(1)['skipped'] == 'throttled'
    assert len(pool.calls) == count and posts(pool) == []


def test_low_reward_recheck_resumes_only_after_cooldown(pool):
    module = maintenance(pool)
    clock = [1000.0]
    pool.patch.setattr(module.time, 'monotonic', lambda: clock[0])
    pool.values = [0.0]
    assert module.run_account(1)['rewards_checked']
    clock[0] += module.LOW_REWARD_INTERVAL_SECONDS + 1
    with pool.Session() as db:
        db.get(pool.models.Account, 1).balance_synced_at = (
            datetime.utcnow() - timedelta(seconds=61))
        db.get(pool.models.XingchiRewardState, 1).last_run_at = (
            datetime.utcnow() - timedelta(seconds=301))
        db.commit()
    pool.tickets = 1
    result = module.run_account(1)
    assert result['rewards_checked'] and result['drawn'] == 1
    assert posts(pool).count('/api/v1/user/checkin') == 1
    assert posts(pool).count('/api/v1/lottery/draw') == 2


def test_reward_error_text_and_events_scrub_known_credentials(pool):
    module = maintenance(pool)
    pool.tickets = 0
    pool.checkin_failure = (400, dict(reason='synthetic-access synthetic-refresh'))
    result = module.run_account(1)
    assert not result['ok']
    with pool.Session() as db:
        events = db.query(pool.models.XingchiRewardEvent).all()
        text = repr(result) + repr([event.reason for event in events])
    assert 'synthetic-access' not in text and 'synthetic-refresh' not in text


def test_queue_refresh_is_only_a_coalesced_hint(pool):
    module = maintenance(pool)
    for _ in range(20):
        module.queue_refresh(1)
    assert module._REQUESTED == {1} and module._WAKE.is_set()
    assert pool.calls == [] and module._NEXT_REFRESH == {}


def test_queue_cannot_bypass_attempt_frequency_limit(pool):
    module = maintenance(pool)
    pool.values = [88.8]
    assert module.run_account(1)['ok']
    count = len(pool.calls)
    module.queue_refresh(1)
    assert module.run_account(1)['skipped'] == 'throttled'
    assert len(pool.calls) == count and 1 in module._REQUESTED


def test_queued_error_hint_can_recheck_a_recent_persisted_snapshot(pool):
    module = maintenance(pool)
    with pool.Session() as db:
        db.get(pool.models.Account, 1).balance_synced_at = datetime.utcnow()
        db.commit()
    pool.values = [88.8]
    module.queue_refresh(1)
    assert module.run_account(1)['ok']
    assert len(pool.calls) == 1


def test_error_generation_rejects_older_positive_observation(pool):
    module = maintenance(pool)
    generation = [0]
    cleared = []
    pool.patch.setattr(pool.accounts, 'account_generation_of', lambda aid: generation[0], raising=False)
    pool.patch.setattr(pool.accounts, 'clear_balance_unavailable', cleared.append, raising=False)
    pool.values = [88.8]
    pool.before_call = lambda path, method: generation.__setitem__(0, 1)
    assert module.run_account(1)['skipped'] == 'stale_generation'
    assert json.loads(pool.row().auth_json)['balance'] == 99.25
    assert cleared == [] and 1 in module._REQUESTED


def test_positive_observation_clears_unavailable_only_after_commit(pool):
    module = maintenance(pool)
    cleared = []
    pool.patch.setattr(pool.accounts, 'account_generation_of', lambda aid: 1, raising=False)
    def clear(aid):
        assert json.loads(pool.row().auth_json)['balance'] == 88.8
        cleared.append(aid)
    pool.patch.setattr(pool.accounts, 'clear_balance_unavailable', clear, raising=False)
    pool.values = [88.8]
    assert module.run_account(1)['ok']
    assert cleared == [1]


def test_same_id_reset_discards_old_worker_observation(pool):
    module = maintenance(pool)
    state = lifecycle(pool)
    state.mark_ready()
    token = state._readiness_token()
    entered, proceed, completed = (threading.Event() for _ in range(3))
    pool.values = [88.8]
    native = module.run_all
    def block(path, method):
        entered.set()
        assert proceed.wait(3)
    def run(**kwargs):
        try:
            return native(**kwargs)
        finally:
            completed.set()
    pool.before_call = block
    pool.patch.setattr(module, 'run_all', run)
    assert module.start()
    try:
        assert entered.wait(3)
        state.reset(instance_id=token[0])
        state.mark_ready()
        assert state._readiness_token() != token
        proceed.set()
        assert completed.wait(3)
        assert pool.row().balance_synced_at is None
        assert posts(pool) == []
    finally:
        proceed.set()
        module.stop(3)


def test_same_id_reset_single_start_hands_off_after_old_lease_finish(pool):
    module = maintenance(pool)
    state = lifecycle(pool)
    state.mark_ready()
    token = state._readiness_token()
    entered, proceed, next_entered, next_proceed = (threading.Event() for _ in range(4))
    pool.values = [50.0]
    native = module.run_all
    visits = []
    def block(path, method):
        entered.set()
        assert proceed.wait(3)
    def run(**kwargs):
        visits.append(state._readiness_token())
        if len(visits) == 1:
            return native(**kwargs)
        next_entered.set()
        assert next_proceed.wait(3)
        return {'ok': 0, 'failed': 0, 'results': []}
    pool.before_call = block
    pool.patch.setattr(module, 'run_all', run)
    assert module.start()
    independent = None
    try:
        assert entered.wait(3)
        state.reset(instance_id=token[0])
        state.mark_ready()
        independent = state.try_admit('job')
        assert independent is not None
        assert module.start() is True
        assert module.start() is False
        proceed.set()
        assert next_entered.wait(3)
        assert len(visits) == 2 and visits[0] != visits[1]
        assert state.snapshot()['active_jobs'] == 2
        assert pool.row().balance_synced_at is None and posts(pool) == []
        state.finish(independent)
        independent = None
        assert state.snapshot()['active_jobs'] == 1
        next_proceed.set()
        assert module.stop(3)
        assert state.snapshot()['active_jobs'] == 0
    finally:
        proceed.set()
        next_proceed.set()
        state.finish(independent)
        module.stop(3)


def test_stop_cancels_pending_same_id_handoff(pool):
    module = maintenance(pool)
    state = lifecycle(pool)
    state.mark_ready()
    token = state._readiness_token()
    entered, proceed = threading.Event(), threading.Event()
    visits = []
    native = module.run_all
    def block(path, method):
        entered.set()
        assert proceed.wait(3)
    def run(**kwargs):
        visits.append(state._readiness_token())
        return native(**kwargs)
    pool.before_call = block
    pool.patch.setattr(module, 'run_all', run)
    assert module.start()
    thread = module._WORKER['thread']
    try:
        assert entered.wait(3)
        state.reset(instance_id=token[0])
        state.mark_ready()
        assert module.start() is True
        assert not module.stop(0)
        proceed.set()
        thread.join(3)
        assert not thread.is_alive() and len(visits) == 1
        assert pool.row().balance_synced_at is None and posts(pool) == []
        assert state.snapshot()['active_jobs'] == 0
    finally:
        proceed.set()
        module.stop(3)


def test_legacy_refresh_callback_rejects_same_id_reset(pool):
    module = maintenance(pool)
    state = lifecycle(pool)
    state.mark_ready()
    token = state._readiness_token()
    callbacks = []
    pool.patch.setattr(module, 'run_all', lambda **kwargs: callbacks.append(kwargs['cancelled']))
    pool.rewards.pg._run_refresh_balance()
    assert not callbacks[0]()
    state.reset(instance_id=token[0])
    state.mark_ready()
    assert callbacks[0]()


def account_identity(pool):
    """Inject the routing service's retirement identity boundary for A-only tests."""
    stamp = [0]
    pool.patch.setattr(pool.accounts, 'account_identity_of', lambda aid: stamp[0], raising=False)
    def replace():
        with pool.accounts.account_lock(1):
            with pool.Session() as db:
                assert pool.accounts.cleanup_inactive_accounts(db, [1], mode='delete')['deleted'] == 1
            stamp[0] += 1
            with pool.Session() as db:
                row, created = pool.accounts.upsert(db, dict(email='synthetic-next@example.invalid',
                    key='synthetic-next-key', access_token='synthetic-next-access',
                    refresh_token='synthetic-next-refresh', balance=7))
                assert created and row.id == 1
        return stamp[0]
    return stamp, replace


def make_balance_client(pool, module, db):
    return module._BalanceClient(db, db.get(pool.models.Account, 1),
        cancelled=lambda: False, deadline_monotonic=module.time.monotonic() + 30)


def test_retired_client_stops_before_force_balance_read(pool):
    module = maintenance(pool)
    _, replace = account_identity(pool)
    pool.values = [88.8]
    with pool.Session() as db:
        client = make_balance_client(pool, module, db)
        assert client.read_balance() == 88.8
        replace()
        count = len(pool.calls)
        with pytest.raises(module._Stopped, match='inactive'):
            client.read_balance(force=True)
        assert len(pool.calls) == count
    assert pool.row().balance_synced_at is None


def test_retired_client_stops_before_first_request(pool):
    module = maintenance(pool)
    _, replace = account_identity(pool)
    with pool.Session() as db:
        client = make_balance_client(pool, module, db)
        replace()
        with pytest.raises(module._Stopped, match='inactive'):
            client.read_balance()
    assert pool.calls == []


def test_retired_client_cannot_persist_old_balance(pool):
    module = maintenance(pool)
    _, replace = account_identity(pool)
    pool.values = [88.8]
    with pool.Session() as db:
        client = make_balance_client(pool, module, db)
        assert client.read_balance() == 88.8
        replace()
        with pytest.raises(module._Stopped, match='inactive'):
            module._persist_balance(db, client)
    assert json.loads(pool.row().auth_json)['balance'] == 7
    assert pool.row().balance_synced_at is None


def test_constructor_captures_fresh_credentials_and_identity_under_one_lock(pool):
    module = maintenance(pool)
    stamp, replace = account_identity(pool)
    captured = []
    native_load = pool.rewards._load_auth
    def identity(aid):
        assert pool.accounts.account_lock(aid)._is_owned()
        captured.append(('identity', stamp[0]))
        return stamp[0]
    def load(acc):
        assert pool.accounts.account_lock(acc.id)._is_owned()
        captured.append(('credentials', acc.id))
        return native_load(acc)
    with pool.Session() as db:
        stale = db.get(pool.models.Account, 1)
        replace()
        pool.patch.setattr(pool.accounts, 'account_identity_of', identity)
        pool.patch.setattr(pool.rewards, '_load_auth', load)
        client = module._BalanceClient(db, stale, cancelled=lambda: False,
            deadline_monotonic=module.time.monotonic() + 30)
        assert client.access == 'synthetic-next-access'
        assert client.refresh == 'synthetic-next-refresh'
        assert captured == [('identity', 1), ('credentials', 1)]
    assert pool.calls == []


def test_ordinary_balance_generation_does_not_retire_client(pool):
    module = maintenance(pool)
    account_identity(pool)
    generation = [0]
    pool.patch.setattr(pool.accounts, 'account_generation_of', lambda aid: generation[0], raising=False)
    pool.values = [88.8]
    with pool.Session() as db:
        client = make_balance_client(pool, module, db)
        assert client.read_balance() == 88.8
        generation[0] += 1
        assert client.read_balance(force=True) == 88.8
        assert module._persist_balance(db, client) == ''
    assert len(pool.calls) == 2


def test_retirement_during_checkin_stops_followup_actions(pool):
    module = maintenance(pool)
    _, replace = account_identity(pool)
    pool.before_call = lambda path, method: (replace()
        if path == '/api/v1/user/checkin' and method == 'POST' else None)
    result = module.run_account(1)
    assert result['skipped'] == 'inactive'
    assert posts(pool) == ['/api/v1/user/checkin']
    assert all(path != '/api/v1/lottery' for path, _, _ in pool.calls)
    assert json.loads(pool.row().auth_json)['balance'] == 7
    assert pool.row().balance_synced_at is None
