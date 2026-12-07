"""Synthetic requests, private SQLite, and real refresh consumers."""
import json
import threading
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from admin import db as adb
from admin.db import Base
from admin.models import Account
from admin.platform import registry
from admin.platform.xingchi import platform_gateway as pg
from admin.platform.xingchi.routers import accounts as xr
from admin.platform.xingchi.services import accounts as xa, rewards
from admin.routers import accounts as ar

MARKER = 'SYNTHETIC_DRIVER_BIND_SECRET'


@pytest.fixture
def store(tmp_path, monkeypatch):
    engine = create_engine('sqlite:///' + (tmp_path / 'only-this-test.sqlite3').as_posix(),
                           connect_args={'check_same_thread': False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    with Session() as db:
        rows = [Account(platform='xingchi', uid='synthetic-%s' % n, status='active',
                        balance_remain=10, balance_total=10,
                        auth_json=json.dumps({'refresh_token': 'old-%s' % n,
                                              'key': 'synthetic-key', 'preserve': n}))
                for n in (1, 2)]
        db.add_all(rows)
        db.commit()
        ids = [row.id for row in rows]
    monkeypatch.setattr(pg, 'SessionLocal', Session)
    monkeypatch.setattr(xr, 'SessionLocal', Session)
    monkeypatch.setattr(adb, 'SessionLocal', Session)
    monkeypatch.setattr(pg, 'checkin_gap', lambda: 0)
    monkeypatch.setattr(pg.time, 'sleep', lambda _: None)
    monkeypatch.setattr('admin.maintenance._reason', lambda _: '')
    monkeypatch.setenv('ADMIN_REFRESH_CONCURRENCY', '1')
    class Spec:
        def storage(self): return 'xingchi'
    monkeypatch.setattr(registry, 'spec_of_account', lambda _: Spec())
    monkeypatch.setattr(registry, 'load_platform_gateway', lambda *a: pg.XingchiGateway())
    yield Session, ids
    engine.dispose()


class Job:
    id = 'synthetic-job'
    def __init__(self): self.items = []
    def beat(self, *args): pass
    def set_phase(self, *args): pass
    def add_item(self, item): self.items.append(item.copy())


def synchronous_runner(monkeypatch):
    job = Job()
    def start(key, total, worker, **kwargs):
        job.result = worker(job)
        return job
    monkeypatch.setattr(xr.jobrunner.RUNNER, 'start', start)
    return job


# 定时余额任务（balance）已迁到 services/balance.py，_run_refresh_balance 只做委托，
# 不再经 refresh_balance_only / pg.SessionLocal，跨入口串行化的那个参数不再适用；
# 余额 worker 的锁与持久化边界由 tests/test_xingchi_balance_maintenance.py 原生覆盖。
@pytest.mark.parametrize('entry', ['refresh', 'provision', 'legacy_checkin'])
def test_reward_rotation_serializes_other_entry_and_not_other_account(store, monkeypatch, entry):
    Session, (aid, other_id) = store
    entered, release, started, finished = [threading.Event() for _ in range(4)]
    calls, failures, outcomes, balance_attempts = [], [], [], []
    state_lock = threading.Lock()
    current = {aid: 'old-1', other_id: 'old-2'}
    def request(path, **kwargs):
        if path.endswith('/auth/refresh'):
            token = kwargs['body']['refresh_token']
            target = other_id if token.endswith('-2') else aid
            # Later rotations identify the original account in the prefix.
            if token.startswith('next-'):
                target = int(token.split('-')[1])
            with state_lock:
                calls.append((target, token))
                if token != current[target]: failures.append(token)
                next_token = 'next-%s-%s' % (target, len(calls))
                current[target] = next_token
            if threading.current_thread().name == 'reward-owner':
                entered.set()
                assert release.wait(3), 'test owner was not released'
            return 200, {'code': 0, 'data': {'refresh_token': next_token,
                                            'access_token': 'synthetic-access'}}
        if '/checkin' in path:
            return 200, {'code': 0, 'data': {'amount': 1, 'new_balance': 11.25}}
        if entry == 'balance' and threading.current_thread().name == 'other-entry':
            balance_attempts.append(path)
            if len(balance_attempts) == 1:
                return 401, {'code': 1}
        return 200, {'code': 0, 'data': {'balance': 11.25}}
    monkeypatch.setattr(pg, '_req', request)
    if entry in ('balance', 'legacy_checkin'):
        monkeypatch.setattr(xa, 'list_accounts', lambda db: [db.get(Account, aid)])
    def owner():
        try:
            with Session() as db:
                client = rewards._RewardClient(db, db.get(Account, aid))
                outcomes.append(client.refresh_access())
        except BaseException as error: failures.append(type(error).__name__)
    def follower():
        try:
            with Session() as db:
                row = db.get(Account, aid)  # deliberately cache the old snapshot
                started.set()
                if entry == 'refresh': pg._Ops().refresh(db, aid)
                elif entry == 'balance': pg._run_refresh_balance()
                elif entry == 'provision': xr._provision_account(db, row, {})
                else: pg._Ops().checkin(db)
        except BaseException as error: failures.append(type(error).__name__)
        finally: finished.set()
    first = threading.Thread(target=owner, name='reward-owner')
    second = threading.Thread(target=follower, name='other-entry')
    first.start()
    try:
        assert entered.wait(3)
        second.start()
        assert started.wait(3)
        with Session() as db:
            assert pg._Ops().refresh(db, other_id)['ok'] is True
        crossed_before_release = finished.wait(0.1)
    finally:
        release.set()
        first.join(3)
        if second.ident is not None: second.join(3)
    assert not first.is_alive() and not second.is_alive()
    assert not crossed_before_release, 'same-account entry crossed the reward RT transaction'
    assert outcomes == [True] and failures == []
    same = [token for target, token in calls if target == aid]
    assert len(same) == 2 and same[0] == 'old-1' and same[1].startswith('next-')
    with Session() as db:
        info = json.loads(db.get(Account, aid).auth_json)
        assert info['refresh_token'] == current[aid] and info['preserve'] == 1


def test_real_xingchi_and_shared_bulk_count_semantic_failures(store, monkeypatch):
    Session, (failed_id, success_id) = store
    def request(path, **kwargs):
        if path.endswith('/auth/refresh'):
            token = kwargs['body']['refresh_token']
            if token == 'old-1':
                return 401, {'code': 9, 'message': MARKER}
            return 200, {'code': 0, 'data': {'refresh_token': 'next-2',
                                            'access_token': 'synthetic-access'}}
        return 200, {'code': 0, 'data': {'balance': 20.75}}
    monkeypatch.setattr(pg, '_req', request)
    job = synchronous_runner(monkeypatch)
    assert xr.refresh_all(True)['job_id'] == job.id
    assert job.result == {'ok': 1, 'failed': 1, 'total': 2}
    assert job.items[0]['state'] == 'error' and job.items[0]['need_login'] is True
    assert job.items[1]['state'] == 'ok' and job.items[1]['balance'] == 20.75
    shared_job = Job()
    result = ar._run_refresh_batch([failed_id, success_id], shared_job)
    assert (result['refreshed'], result['failed'], result['skipped']) == (1, 1, 0)
    assert result['detail'][0]['need_login'] is True
    assert result['detail'][1]['status'] == 'refreshed'
    assert MARKER not in repr((job.items, job.result, shared_job.items, result))
    with Session() as db:
        assert json.loads(db.get(Account, success_id).auth_json)['balance'] == 20.75


@pytest.mark.parametrize('failure', ['add', 'commit'])
@pytest.mark.parametrize('rollback_fails', [False, True])
def test_shared_single_persistence_error_is_safe_and_never_recommits(store, monkeypatch, caplog,
                                                                    failure, rollback_fails):
    Session, (aid, _) = store
    counts = {'request': 0, 'add': 0, 'commit': 0, 'rollback': 0, 'refresh': 0}
    with Session() as db:
        row = db.get(Account, aid)
        monkeypatch.setattr(xa, '_fresh', lambda *_: row)
        def refresh(_):
            counts['request'] += 1
            return {'refresh_token': 'next', 'access_token': 'synthetic-access'}
        monkeypatch.setattr(pg, 'refresh_account', refresh)
        def add(_):
            counts['add'] += 1
            if failure == 'add': raise RuntimeError(MARKER)
        def commit():
            counts['commit'] += 1
            raise RuntimeError(MARKER)
        def rollback():
            counts['rollback'] += 1
            if rollback_fails: raise RuntimeError(MARKER)
        monkeypatch.setattr(db, 'add', add)
        monkeypatch.setattr(db, 'commit', commit)
        monkeypatch.setattr(db, 'rollback', rollback)
        monkeypatch.setattr(db, 'refresh', lambda *_: counts.__setitem__('refresh', counts['refresh'] + 1))
        with pytest.raises(HTTPException) as error:
            ar.refresh_account(aid, _=True, db=db)
        assert error.value.status_code == 502 and error.value.detail['need_login'] is False
        assert '保存失败' in error.value.detail['upstream']['message']
        assert counts == {'request': 1, 'add': 1, 'commit': int(failure == 'commit'),
                          'rollback': 1, 'refresh': 0}
        assert MARKER not in repr(error.value.detail) + caplog.text


# balance_task 同因移除：它的双失败边界现在由 balance.py 原生测试覆盖。
@pytest.mark.parametrize('consumer', ['xingchi_bulk', 'shared_bulk'])
def test_actual_workers_never_count_persistence_double_failure_as_success(store, monkeypatch,
                                                                          caplog, consumer):
    Session, (aid, _) = store
    counts = {'request': 0, 'commit': 0, 'rollback': 0}
    # Limit the injected persistence failure to one account.
    monkeypatch.setattr(xa, 'list_accounts', lambda db: [db.get(Account, aid)])
    monkeypatch.setattr(xa, '_fresh', lambda db, row: row)
    def refresh(_):
        counts['request'] += 1
        return {'refresh_token': 'next', 'balance': 22.5}
    monkeypatch.setattr(pg, 'refresh_account', refresh)
    monkeypatch.setattr(pg, 'refresh_balance_only', refresh)
    def broken_session():
        db = Session()
        def commit():
            counts['commit'] += 1
            raise RuntimeError(MARKER)
        def rollback():
            counts['rollback'] += 1
            raise RuntimeError(MARKER)
        db.commit, db.rollback = commit, rollback
        return db
    monkeypatch.setattr(xr, 'SessionLocal', broken_session)
    monkeypatch.setattr(pg, 'SessionLocal', broken_session)
    monkeypatch.setattr(adb, 'SessionLocal', broken_session)
    if consumer == 'xingchi_bulk':
        job = synchronous_runner(monkeypatch)
        xr.refresh_all(True)
        result = job.result
        assert result['ok'] == 0 and result['failed'] == 1
        assert job.items[0]['state'] == 'error'
        assert job.items[0].get('need_login', False) is False
        visible = job.items
        assert counts == {'request': 1, 'commit': 1, 'rollback': 1}
    elif consumer == 'shared_bulk':
        # Exercise real shared worker/summary; lease itself is outside this fault.
        class Lease:
            def __init__(self, *a): pass
            def acquire(self): return True
            def release(self): pass
        monkeypatch.setattr('admin.growth_plan._Lease', Lease)
        result = ar._run_refresh_batch([aid], Job())
        assert result['refreshed'] == 0 and result['failed'] == 1
        assert result['detail'][0]['need_login'] is False
        assert result['detail'][0]['credential_persist_failed'] is True
        visible = result
        # Shared batch's final session cleanup rollback is expected and suppressed.
        assert counts == {'request': 1, 'commit': 1, 'rollback': 2}
    else:
        result = pg._run_refresh_balance()
        assert result['ok'] == 0 and result['failed'] == 1
        visible = result
        assert counts == {'request': 1, 'commit': 1, 'rollback': 1}
    assert MARKER not in repr((result, visible)) + caplog.text


def test_second_retry_persistence_failure_stops_without_old_token_reuse(monkeypatch):
    counts = {'request': 0, 'commit': 0, 'rollback': 0}
    row = SimpleNamespace(id=9901, auth_json=json.dumps({'refresh_token': 'old'}))
    def checkin(account):
        counts['request'] += 1
        if counts['request'] == 2:
            assert json.loads(account.auth_json)['refresh_token'] == 'first'
        return {'ok': False, 'error': 'checkin 429',
                'new_refresh': 'first' if counts['request'] == 1 else 'second'}
    def commit():
        counts['commit'] += 1
        if counts['commit'] == 2: raise RuntimeError(MARKER)
    def rollback():
        counts['rollback'] += 1
        raise RuntimeError(MARKER)
    db = SimpleNamespace(add=lambda _: None, commit=commit, rollback=rollback)
    monkeypatch.setattr(pg, 'checkin_account', checkin)
    monkeypatch.setattr(pg.time, 'sleep', lambda _: None)
    with pytest.raises(RuntimeError) as error: pg.checkin_with_retry(row, db)
    assert '保存失败' in str(error.value) and MARKER not in str(error.value)
    assert error.value.__suppress_context__ is True
    assert counts == {'request': 2, 'commit': 2, 'rollback': 1}


@pytest.mark.parametrize('result,expected', [({'ok': False}, 502),
    ({'ok': False, 'need_login': False}, 502), ({'ok': False, 'need_login': True}, 502),
    ({'ok': False, 'need_login': 'false'}, 502), ({'ok': True}, 200)])
def test_other_platform_dispatch_and_success_shape(store, monkeypatch, result, expected):
    Session, (aid, _) = store
    class Spec:
        def storage(self): return 'synthetic-other'
    calls = []
    def refresh(db, account_id, *, force):
        calls.append((account_id, force))
        return result
    monkeypatch.setattr(registry, 'spec_of_account', lambda _: Spec())
    monkeypatch.setattr(registry, 'load_platform_gateway', lambda *a: SimpleNamespace(
        account_ops=lambda: SimpleNamespace(refresh=refresh)))
    with Session() as db:
        row = db.get(Account, aid)
        row.platform = 'synthetic-other'
        db.commit()
        if expected == 200:
            response = ar.refresh_account(aid, _=True, db=db)
            assert response['id'] == aid and response['warnings'] == []
            assert 'need_login' not in response and 'ok' not in response
        else:
            with pytest.raises(HTTPException) as error: ar.refresh_account(aid, _=True, db=db)
            assert error.value.status_code == expected
            assert error.value.detail == {
                'message': '本网关：账号余额刷新失败，具体原因见上游原文',
                'upstream': {'message': '刷新失败'},
                'platform': 'synthetic-other'}
        assert calls == [(aid, True)]


def test_default_platform_keeps_original_refresh_path(store, monkeypatch):
    Session, (aid, _) = store
    seen = []
    monkeypatch.setattr(ar, '_refresh_balance', lambda row, **kw: seen.append((row.id, kw['with_expiry'])) or True)
    monkeypatch.setattr(ar, '_refresh_batch_account', lambda *a: pytest.fail('default platform dispatched elsewhere'))
    with Session() as db:
        row = db.get(Account, aid)
        row.platform = registry.DEFAULT_PLATFORM
        db.commit()
        result = ar.refresh_account(aid, with_expiry=False, _=True, db=db)
        assert seen == [(aid, False)] and result['id'] == aid and result['warnings'] == []


@pytest.mark.parametrize('missing_access', [None, ''])
def test_missing_refresh_access_never_erases_existing_access(store, monkeypatch, missing_access):
    Session, (aid, _) = store
    monkeypatch.setattr(pg, '_req', lambda *a, **kw: (200, {'code': 0, 'data': {
        'refresh_token': 'next', 'access_token': missing_access}}))
    with Session() as db:
        row = db.get(Account, aid)
        info = json.loads(row.auth_json)
        info['access_token'] = 'synthetic-existing-access'
        row.auth_json = json.dumps(info)
        db.commit()
        pg._Ops().refresh(db, aid)
    with Session() as reader:
        info = json.loads(reader.get(Account, aid).auth_json)
        assert info['refresh_token'] == 'next'
        assert info['access_token'] == 'synthetic-existing-access'


@pytest.mark.parametrize('cleanup_case', ['unchanged', 'owner_changed', 'construct_failure',
                                        'release_failure', 'invalidate_failure', 'close_failure'])
def test_real_shared_lease_cleanup_avoids_poisoned_session_recommit(store, monkeypatch, caplog,
                                                                   cleanup_case):
    from admin.models import SystemSetting
    Session, (aid, _) = store
    counts = {'request': 0, 'poisoned_commit': 0, 'active_rollback': 0,
              'inactive_rollback_call': 0, 'invalidate': 0}
    def refresh(_):
        counts['request'] += 1
        return {'refresh_token': 'synthetic-new', 'balance': 23.75}
    monkeypatch.setattr(pg, 'refresh_account', refresh)
    monkeypatch.setattr(xa, '_fresh', lambda db, row: row)
    def sessions():
        db = Session()
        original_commit, original_rollback, original_invalidate = db.commit, db.rollback, db.invalidate
        state = {'poisoned': False}
        def commit():
            if any(isinstance(row, Account) and 'synthetic-new' in row.auth_json for row in db.dirty):
                state['poisoned'] = True
            if state['poisoned']:
                counts['poisoned_commit'] += 1
                raise RuntimeError(MARKER)
            return original_commit()
        def rollback():
            if state['poisoned']:
                if db.in_transaction():
                    counts['active_rollback'] += 1
                    raise RuntimeError(MARKER)
                counts['inactive_rollback_call'] += 1
            return original_rollback()
        def invalidate():
            counts['invalidate'] += 1
            original_invalidate()
            assert not db.in_transaction()
            if cleanup_case == 'invalidate_failure': raise RuntimeError(MARKER)
        db.commit, db.rollback, db.invalidate = commit, rollback, invalidate
        return db
    new_owner = json.dumps({'owner': 'synthetic-later-owner', 'expires': 99999999999})
    def cleanup_session():
        if cleanup_case == 'construct_failure': raise RuntimeError(MARKER)
        db = Session()
        if cleanup_case == 'owner_changed':
            lease = db.query(SystemSetting).filter(SystemSetting.key.like('account_refresh:%:lease')).one()
            lease.value = new_owner
            db.commit()
        if cleanup_case == 'release_failure':
            def bad_commit(): raise RuntimeError(MARKER)
            db.commit = bad_commit
        if cleanup_case == 'close_failure':
            close = db.close
            def bad_close():
                close()
                raise RuntimeError(MARKER)
            db.close = bad_close
        return db
    monkeypatch.setattr(adb, 'SessionLocal', sessions)
    monkeypatch.setattr(ar, 'SessionLocal', cleanup_session)
    job = Job()
    result = ar._run_refresh_batch([aid], job)
    assert result['refreshed'] == 0 and result['failed'] == 1
    assert result['detail'][0]['credential_persist_failed'] is True
    assert result['detail'][0]['need_login'] is False
    assert counts == {'request': 1, 'poisoned_commit': 1, 'active_rollback': 1,
                      'inactive_rollback_call': 1, 'invalidate': 1}
    assert MARKER not in repr((result, job.items)) + caplog.text
    with Session() as db:
        lease = db.query(SystemSetting).filter(SystemSetting.key.like('account_refresh:%:lease')).one()
        if cleanup_case == 'owner_changed': assert lease.value == new_owner
        elif cleanup_case in ('construct_failure', 'release_failure'):
            assert json.loads(lease.value)['expires'] > 0  # existing 600-second TTL remains
        else: assert json.loads(lease.value) == {}
        assert json.loads(db.get(Account, aid).auth_json)['refresh_token'] == 'old-1'


def test_xingchi_bulk_invalidates_failed_session_before_next_account(store, monkeypatch, caplog):
    Session, (failed_id, success_id) = store
    counts = {'request': 0, 'failed_commit': 0, 'failed_rollback': 0, 'invalidate': 0}
    monkeypatch.setattr(xa, '_fresh', lambda db, row: row)
    def refresh(row):
        counts['request'] += 1
        return {'refresh_token': 'synthetic-next-%s' % row.id, 'balance': 25.75}
    monkeypatch.setattr(pg, 'refresh_account', refresh)
    def sessions():
        db = Session()
        commit, rollback, invalidate = db.commit, db.rollback, db.invalidate
        state = {'poisoned': False}
        def guarded_commit():
            if any(isinstance(row, Account) and row.id == failed_id for row in db.dirty):
                state['poisoned'] = True
            if state['poisoned']:
                counts['failed_commit'] += 1
                raise RuntimeError(MARKER)
            commit()
        def guarded_rollback():
            if state['poisoned']:
                counts['failed_rollback'] += 1
                raise RuntimeError(MARKER)
            rollback()
        def guarded_invalidate():
            counts['invalidate'] += 1
            invalidate()
            state['poisoned'] = False
        db.commit, db.rollback, db.invalidate = guarded_commit, guarded_rollback, guarded_invalidate
        return db
    monkeypatch.setattr(xr, 'SessionLocal', sessions)
    job = synchronous_runner(monkeypatch)
    xr.refresh_all(True)
    assert job.result == {'ok': 1, 'failed': 1, 'total': 2}
    assert [item['state'] for item in job.items] == ['error', 'ok']
    assert job.items[0]['need_login'] is False
    assert counts == {'request': 2, 'failed_commit': 1, 'failed_rollback': 1, 'invalidate': 1}
    assert MARKER not in repr((job.result, job.items)) + caplog.text
    with Session() as db:
        assert json.loads(db.get(Account, failed_id).auth_json)['refresh_token'] == 'old-1'
        assert json.loads(db.get(Account, success_id).auth_json)['balance'] == 25.75
