"""Native cleanup preserves current credentials and batch transaction boundaries."""
from __future__ import annotations

from contextlib import contextmanager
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
        accounts = modules.native('admin.platform.xingchi.services.accounts')
        rewards = modules.native('admin.platform.xingchi.services.rewards')
        Account = modules.native('admin.models').Account
        engine = create_engine('sqlite:///' + (tmp_path / 'synthetic.sqlite3').as_posix(),
                               connect_args={'check_same_thread': False})
        Account.__table__.create(engine)
        Session = sessionmaker(bind=engine, expire_on_commit=False)
        monkeypatch.setattr(modules.get('admin.db'), 'SessionLocal', Session)
        monkeypatch.setattr(rewards, 'SessionLocal', Session)

        def seed():
            with Session() as db:
                for aid in (1, 2, 3):
                    db.add(Account(id=aid, platform='xingchi', uid='synthetic-%d' % aid,
                                   auth_json=json.dumps(dict(
                                       refresh_token='synthetic-refresh-initial',
                                       access_token='synthetic-access-initial',
                                       balance=10, retained={'value': aid})), status='active'))
                db.add(Account(id=4, platform='synthetic-other', uid='synthetic-4',
                               auth_json='{}', status='active'))
                db.commit()

        def row(aid=1):
            with Session() as db:
                return db.get(Account, aid)

        seed()
        try:
            yield SimpleNamespace(accounts=accounts, rewards=rewards, Account=Account,
                                  Session=Session, row=row, patch=monkeypatch)
        finally:
            engine.dispose()


def assert_locks_released(accounts, ids):
    failures = []

    def check():
        for aid in ids:
            lock = accounts.account_lock(aid)
            if not lock.acquire(timeout=2):
                failures.append(aid)
            else:
                lock.release()

    thread = threading.Thread(target=check, name='cleanup-lock-check')
    thread.start()
    thread.join(5)
    assert not thread.is_alive()
    assert failures == []


def test_cleanup_waits_for_native_rotation_and_retains_current_auth(pool):
    xa = pool.accounts
    prepared, proceed, progress, completed = (threading.Event() for _ in range(4))
    native_lock = xa.account_lock
    results, failures = [], []

    @contextmanager
    def observed_lock(aid):
        if threading.current_thread().name == 'cleanup-write':
            progress.set()
        with native_lock(aid):
            yield

    pool.patch.setattr(xa, 'account_lock', observed_lock)
    pool.patch.setattr(pool.rewards._RewardClient, '_refresh_call',
                       lambda self, token: (200, dict(code=0, data=dict(
                           refresh_token='synthetic-refresh-next',
                           access_token='synthetic-access-next'))))

    def cleanup():
        try:
            with pool.Session() as db:
                retained = xa.list_accounts(db)
                probe = xa.probe_usability(db)
                assert probe['no_key_ids'] == [1, 2, 3]
                assert probe['inactive_ids'] == []
                prepared.set()
                assert proceed.wait(5), 'cleanup start barrier timed out'
                results.append(xa.cleanup_inactive_accounts(db, [probe['no_key_ids'][0]]))
                assert retained
        except BaseException as exc:
            failures.append(exc)
        finally:
            completed.set()
            progress.set()

    thread = threading.Thread(target=cleanup, name='cleanup-write')
    thread.start()
    try:
        assert prepared.wait(5), 'native probe did not finish'
        with native_lock(1):
            with pool.Session() as db:
                assert pool.rewards._RewardClient(db, db.get(pool.Account, 1)).refresh_access()
            durable = xa._load(pool.row())
            assert durable['refresh_token'] == 'synthetic-refresh-next'
            assert durable['access_token'] == 'synthetic-access-next'
            assert durable['token_updated_at'] > 0
            proceed.set()
            assert progress.wait(5), 'cleanup did not reach its write boundary'
            completed_while_locked = completed.is_set()
        thread.join(5)
        assert not thread.is_alive()
        assert failures == []
        after = pool.row()
        info = xa._load(after)
        assert info['refresh_token'] == durable['refresh_token']
        assert info['access_token'] == durable['access_token']
        assert info['token_updated_at'] == durable['token_updated_at']
        assert info['retained'] == {'value': 1}
        assert after.status == 'disabled' and info['site_status'] == 'banned'
        assert not completed_while_locked
        assert results[0]['disabled'] == 1
    finally:
        proceed.set()
        thread.join(5)


@pytest.mark.parametrize('mode', ['disable', 'delete'])
def test_batch_commit_cleans_existing_affinity_and_preserves_other_rows(pool, mode):
    xa = pool.accounts
    for aid in (1, 2, 3, 4):
        xa.sticky_set('synthetic-affinity-%d' % aid, aid)
    drops, commits = [], []
    native_drop = xa.sticky_drop_account

    def drop(aid):
        for cleaned in (1, 2):
            row = pool.row(cleaned)
            assert row is None if mode == 'delete' else row.status == 'disabled'
        drops.append(aid)
        return native_drop(aid)

    pool.patch.setattr(xa, 'sticky_drop_account', drop)
    with pool.Session() as db:
        native_commit = db.commit

        def commit():
            commits.append(True)
            native_commit()

        pool.patch.setattr(db, 'commit', commit)
        result = xa.cleanup_inactive_accounts(db, [2, 1, 2, 4, 999], mode=mode)
    assert commits == [True]
    assert result == dict(mode=mode, disabled=0 if mode == 'delete' else 2,
                          deleted=2 if mode == 'delete' else 0,
                          accounts=[{'id': 1, 'email': 'synthetic-1'},
                                    {'id': 2, 'email': 'synthetic-2'}])
    assert drops == [1, 2]
    for aid in (1, 2):
        assert xa.sticky_get('synthetic-affinity-%d' % aid) is None
    for aid in (3, 4):
        assert pool.row(aid).status == 'active'
        assert xa.sticky_get('synthetic-affinity-%d' % aid) == aid
    assert_locks_released(xa, (1, 2, 4, 999))


@pytest.mark.parametrize('mode', ['disable', 'delete'])
def test_failed_batch_commit_rolls_back_without_dropping_affinity(pool, mode):
    xa = pool.accounts
    originals = {aid: pool.row(aid).auth_json for aid in (1, 2)}
    for aid in (1, 2):
        xa.sticky_set('synthetic-affinity-%d' % aid, aid)
    attempts, drops = [], []
    pool.patch.setattr(xa, 'sticky_drop_account', drops.append)
    with pytest.raises(RuntimeError, match='synthetic commit failure'):
        with pool.Session() as db:
            def failed_commit():
                attempts.append(True)
                db.flush()
                raise RuntimeError('synthetic commit failure')

            pool.patch.setattr(db, 'commit', failed_commit)
            xa.cleanup_inactive_accounts(db, [2, 1], mode=mode)
    assert attempts == [True]
    assert drops == []
    for aid in (1, 2):
        row = pool.row(aid)
        assert row.status == 'active' and row.auth_json == originals[aid]
        assert xa.sticky_get('synthetic-affinity-%d' % aid) == aid
    assert_locks_released(xa, (1, 2))


def test_all_target_locks_are_ordered_and_held_through_commit_and_drop(pool):
    xa = pool.accounts
    native_lock, native_load, native_drop = xa.account_lock, xa._load, xa.sticky_drop_account
    held, entered, exited = [], [], []

    @contextmanager
    def observed_lock(aid):
        with native_lock(aid):
            entered.append(aid)
            held.append(aid)
            try:
                yield
            finally:
                assert held.pop() == aid
                exited.append(aid)

    def load(acc):
        assert held == [1, 2]
        return native_load(acc)

    def drop(aid):
        assert held == [1, 2]
        return native_drop(aid)

    pool.patch.setattr(xa, 'account_lock', observed_lock)
    pool.patch.setattr(xa, '_load', load)
    pool.patch.setattr(xa, 'sticky_drop_account', drop)
    with pool.Session() as db:
        native_commit = db.commit

        def commit():
            assert held == [1, 2]
            native_commit()

        pool.patch.setattr(db, 'commit', commit)
        result = xa.cleanup_inactive_accounts(db, [2, 1, 2])
    assert result['disabled'] == 2
    assert entered == [1, 2] and exited == [2, 1] and held == []


def test_locked_reread_failure_does_not_fall_back_to_preloaded_rows(pool):
    xa = pool.accounts
    xa.sticky_set('synthetic-affinity', 1)
    commits, drops = [], []

    def failed_read(db):
        raise RuntimeError('synthetic reread failure')

    with pool.Session() as db:
        retained = xa.list_accounts(db)
        pool.patch.setattr(xa, 'list_accounts', failed_read)
        pool.patch.setattr(xa, 'sticky_drop_account', drops.append)
        pool.patch.setattr(db, 'commit', lambda: commits.append(True))
        with pytest.raises(RuntimeError, match='synthetic reread failure'):
            xa.cleanup_inactive_accounts(db, [1])
        assert retained
    assert commits == [] and drops == []
    assert pool.row().status == 'active'
    assert xa.sticky_get('synthetic-affinity') == 1
    assert_locks_released(xa, (1,))


def test_overlapping_batches_with_reversed_input_complete_without_deadlock(pool):
    xa = pool.accounts
    native_lock = xa.account_lock
    first_held, second_attempted, proceed = (threading.Event() for _ in range(3))
    entered = {'cleanup-batch-a': [], 'cleanup-batch-b': []}
    failures, results = [], []

    @contextmanager
    def observed_lock(aid):
        name = threading.current_thread().name
        first = not entered[name]
        if name == 'cleanup-batch-b' and first:
            second_attempted.set()
        lock = native_lock(aid)
        assert lock.acquire(timeout=2), 'bounded account lock acquisition failed'
        entered[name].append(aid)
        try:
            if name == 'cleanup-batch-a' and first:
                first_held.set()
                assert proceed.wait(5), 'overlapping batch barrier timed out'
            yield
        finally:
            lock.release()

    def cleanup(ids):
        try:
            with pool.Session() as db:
                results.append(xa.cleanup_inactive_accounts(db, ids))
        except BaseException as exc:
            failures.append(exc)

    pool.patch.setattr(xa, 'account_lock', observed_lock)
    first = threading.Thread(target=cleanup, args=([2, 1],), name='cleanup-batch-a')
    second = threading.Thread(target=cleanup, args=([1, 2],), name='cleanup-batch-b')
    first.start()
    try:
        assert first_held.wait(5), 'first batch did not acquire an account lock'
        second.start()
        assert second_attempted.wait(5), 'second batch did not reach the account lock'
    finally:
        proceed.set()
        first.join(5)
        if second.ident is not None:
            second.join(5)
    assert not first.is_alive() and not second.is_alive()
    assert failures == []
    assert entered == {'cleanup-batch-a': [1, 2], 'cleanup-batch-b': [1, 2]}
    assert len(results) == 2 and all(result['disabled'] == 2 for result in results)
    assert pool.row(1).status == pool.row(2).status == 'disabled'


def test_empty_cleanup_has_no_transaction_or_affinity_side_effects(pool):
    xa = pool.accounts

    def unexpected(*args, **kwargs):
        raise AssertionError('unexpected empty cleanup side effect')

    pool.patch.setattr(xa, 'account_lock', unexpected)
    pool.patch.setattr(xa, 'list_accounts', unexpected)
    pool.patch.setattr(xa, 'sticky_drop_account', unexpected)
    with pool.Session() as db:
        pool.patch.setattr(db, 'rollback', unexpected)
        pool.patch.setattr(db, 'commit', unexpected)
        assert xa.cleanup_inactive_accounts(db, [], mode='delete') == dict(
            mode='delete', disabled=0, deleted=0, accounts=[])
