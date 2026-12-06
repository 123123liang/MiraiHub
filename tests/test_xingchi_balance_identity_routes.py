"""Native shared deletion routes retire only committed Xingchi identities."""
import importlib
import sys
import threading
from types import ModuleType

import pytest

from tests import test_xingchi_lease_integration as lease
from tests.test_xingchi_lease_integration import h, native_lease_modules
from tests.test_xingchi_balance_combination import combined


@pytest.fixture
def routes(combined):
    h = combined.h
    def inert(name, **values):
        module = ModuleType(name)
        module.__dict__.update(values)
        h.mp.setitem(sys.modules, name, module)
        parent, child = name.rsplit('.', 1)
        h.mp.setattr(sys.modules[parent], child, module, raising=False)
    for name in ('admin.backend', 'admin.jobrunner', 'admin.wb_login'):
        inert(name)
    inert('admin.upstream_errors')
    inert('admin.credential_codec', CredentialDecodeError=ValueError,
          encrypt_credential=lambda value: value, normalize_credential=lambda value: value)
    model = importlib.import_module('admin.models').AccountModelCooldown
    model.__table__.create(h.engine)
    return importlib.import_module('admin.routers.accounts')


def delete(routes, db, kind, ids=(1,)):
    if kind == 'single':
        return routes.delete_account(ids[0], True, db)
    return routes.bulk_mutate(routes.AccountBulkIn(action='delete', ids=list(ids)), True, db)


@pytest.mark.parametrize('kind', ['single', 'bulk'])
def test_native_delete_retires_before_reinsert_and_rejects_late_terminal(combined, routes, kind):
    c, h, xa = combined, combined.h, lease.xa
    identity = getattr(xa, 'account_identity_of', lambda _aid: 0)
    original = identity(1)
    failure = lease.event('failed', error=dict(code='INSUFFICIENT_BALANCE', message='synthetic balance error'))
    async def check():
        response = await h.forward(lease.Source(lease.wire(failure)), stream=True)
        xa.note_balance_unavailable(1)
        pending = xa.begin_balance_unavailable(1)
        with h.Session() as db:
            result = delete(routes, db, kind)
            assert result['ok']
        retired = identity(1) != original
        cleared = not xa.balance_unavailable(1) and not xa._BALANCE_PENDING
        with h.Session() as db:
            fresh, created = xa.upsert(db, dict(email='synthetic-new@example.invalid',
                key='synthetic-new-key', access_token='synthetic-new-access', balance=88))
            assert created and fresh.id == 1
        replacement = identity(1)
        try:
            raw = await lease.consume(response)
            await lease.settle()
            assert retired, 'native deletion did not retire the account identity'
            assert cleared
            assert b'INSUFFICIENT_BALANCE' in raw and len(h.opens) == 1
            assert identity(1) == replacement and not xa.balance_unavailable(1)
            assert h.pick().id == 1 and xa.inflight_snapshot()['counts'] == {}
        finally:
            xa.note_balance_unavailable(1, pending_token=pending)
    h.run(check())


@pytest.mark.parametrize('kind', ['single', 'bulk'])
def test_native_delete_holds_account_lock_through_commit_and_retirement(combined, routes, kind):
    h, xa = combined.h, lease.xa
    entered, resume, contender_entered = threading.Event(), threading.Event(), threading.Event()
    original = getattr(xa, 'account_identity_of', lambda _aid: 0)(1)
    errors, observations = [], []
    def worker():
        try:
            with h.Session() as db:
                native_commit = db.commit
                def commit():
                    entered.set()
                    assert resume.wait(5)
                    return native_commit()
                db.commit = commit
                delete(routes, db, kind)
        except BaseException as exc:
            errors.append(exc)
    def contender():
        with xa.account_lock(1):
            observations.append(getattr(xa, 'account_identity_of', lambda _aid: 0)(1))
            contender_entered.set()
    writer = threading.Thread(target=worker, daemon=True)
    writer.start()
    assert entered.wait(3)
    other = threading.Thread(target=contender, daemon=True)
    other.start()
    try:
        assert not contender_entered.wait(.03), 'native deletion committed outside the account lock'
    finally:
        resume.set()
        writer.join(5)
        other.join(5)
    assert not writer.is_alive() and not other.is_alive() and not errors
    assert observations and observations[0] != original


@pytest.mark.parametrize('kind', ['single', 'bulk'])
def test_native_delete_commit_failure_does_not_retire_or_clear_marker(combined, routes, kind):
    h, xa = combined.h, lease.xa
    identity = getattr(xa, 'account_identity_of', lambda _aid: 0)
    original = identity(1)
    xa.note_balance_unavailable(1)
    with h.Session() as db:
        def reject():
            raise RuntimeError('synthetic commit failure')
        db.commit = reject
        with pytest.raises(RuntimeError, match='synthetic commit failure'):
            delete(routes, db, kind)
        db.rollback()
    assert identity(1) == original and xa.balance_unavailable(1)
    assert h.account() is not None


def test_single_delete_preserves_bound_key_rejection(combined, routes):
    h, xa = combined.h, lease.xa
    identity = getattr(xa, 'account_identity_of', lambda _aid: 0)(1)
    with h.Session() as db:
        db.add(lease.ApiKey(key_hash='synthetic-hash', name='synthetic-binding', account_id=1))
        db.commit()
    with h.Session() as db:
        with pytest.raises(routes.HTTPException) as caught:
            routes.delete_account(1, True, db)
        assert caught.value.status_code == 409
    assert h.account() is not None and getattr(xa, 'account_identity_of', lambda _aid: 0)(1) == identity


def test_bulk_delete_preserves_mixed_platform_results_and_binding_notice(combined, routes):
    h, xa = combined.h, lease.xa
    identity = getattr(xa, 'account_identity_of', lambda _aid: 0)
    original = {aid: identity(aid) for aid in (1, 2)}
    xa.note_balance_unavailable(1)
    token = xa.begin_balance_unavailable(1)
    with h.Session() as db:
        db.add(lease.Account(id=2, platform='workbuddy', uid='synthetic-other', status='active', auth_json='{}'))
        db.add(lease.ApiKey(key_hash='synthetic-hash', name='synthetic-binding', account_id=1))
        db.commit()
    try:
        with h.Session() as db:
            result = delete(routes, db, 'bulk', ids=(2, 1, 99))
        assert result['requested'] == 3 and result['affected'] == 2 and result['errors'] == []
        assert len(result['skipped']) == 2 and any('synthetic-binding' in item for item in result['skipped'])
        assert identity(1) != original[1] and identity(2) == original[2]
        assert not xa.balance_unavailable(1) and not xa._BALANCE_PENDING
        assert h.account(1) is h.account(2) is None
    finally:
        # Keep a failing red run finite without altering the assertion above.
        xa.note_balance_unavailable(1, pending_token=token)


def test_bulk_delete_preserves_per_row_error_without_retiring_failed_row(combined, routes):
    h, xa = combined.h, lease.xa
    identity = getattr(xa, 'account_identity_of', lambda _aid: 0)
    original = identity(1)
    with h.Session() as db:
        db.add(lease.Account(id=2, platform='workbuddy', uid='synthetic-other', status='active', auth_json='{}'))
        db.commit()
    with h.Session() as db:
        native_delete = db.delete
        def remove(row):
            if row.id == 1:
                raise RuntimeError('synthetic row failure')
            return native_delete(row)
        db.delete = remove
        result = delete(routes, db, 'bulk', ids=(1, 2))
    assert result['affected'] == 1 and len(result['errors']) == 1
    assert result['skipped'] == [] and identity(1) == original
    assert h.account(1) is not None and h.account(2) is None


def test_single_other_platform_delete_does_not_retire_xingchi_stamp(combined, routes):
    h, xa = combined.h, lease.xa
    h.update(platform='workbuddy')
    original = getattr(xa, 'account_identity_of', lambda _aid: 0)(1)
    with h.Session() as db:
        assert delete(routes, db, 'single')['ok']
    assert getattr(xa, 'account_identity_of', lambda _aid: 0)(1) == original
    assert h.account() is None


@pytest.mark.parametrize('kind', ['single', 'bulk'])
def test_native_delete_rechecks_cross_platform_id_reuse_before_retirement(combined, routes, kind):
    h, xa = combined.h, lease.xa
    h.update(platform='workbuddy')
    original = xa.account_identity_of(1)
    replacements = []
    replaced = False

    def replace():
        nonlocal replaced
        if replaced:
            return
        replaced = True
        with h.Session() as db:
            assert routes.delete_account(1, True, db)['ok']
        assert xa.account_identity_of(1) == original
        with h.Session() as db:
            row, created = xa.upsert(db, dict(email='synthetic-new@example.invalid',
                                               key='synthetic-new-key', balance=88))
            assert created and row.id == 1 and row.platform == 'xingchi'
        xa.note_balance_unavailable(1)
        replacements.append(xa.account_identity_of(1))

    class PreviewBoundary:
        def __init__(self, query):
            self.query = query

        def filter(self, *args):
            return PreviewBoundary(self.query.filter(*args))

        def with_for_update(self):
            return PreviewBoundary(self.query.with_for_update())

        def scalar(self):
            value = self.query.scalar()
            replace()
            return value

        def all(self):
            values = self.query.all()
            if kind == 'bulk':
                replace()
            return values

        def first(self):
            if kind == 'single':
                replace()
            return self.query.first()

    with h.Session() as db:
        native_query = db.query

        def query(*entities, **kwargs):
            result = native_query(*entities, **kwargs)
            if len(entities) == 1 and (entities[0] is lease.Account
                                       or entities[0] is lease.Account.platform):
                return PreviewBoundary(result)
            return result

        db.query = query
        result = delete(routes, db, kind)
    assert result['ok'] and (kind == 'single' or result['affected'] == 1)
    assert replacements == [original] and h.account() is None
    assert xa.account_identity_of(1) != replacements[0], 'current Xingchi identity was not retired'
    assert not xa.balance_unavailable(1)


def test_native_dedupe_retires_removed_identity_before_reuse_and_late_terminal(combined, routes):
    h, xa = combined.h, lease.xa
    identity = getattr(xa, 'account_identity_of', lambda _aid: 0)
    with h.Session() as db:
        db.add(lease.Account(id=2, platform='xingchi', uid='synthetic-1', status='active',
                            auth_json='{"key":"synthetic-key-2","balance":1000}'))
        db.commit()
    original = identity(2)
    failure = lease.event('failed', error=dict(code='INSUFFICIENT_BALANCE', message='synthetic balance error'))
    async def check():
        response = await h.forward(lease.Source(lease.wire(failure)), stream=True)
        assert response.headers['X-Xingchi-Account'] == '2'
        xa.note_balance_unavailable(2)
        pending = xa.begin_balance_unavailable(2)
        with h.Session() as db:
            result = routes.dedupe_accounts(True, db)
        retired = identity(2) != original
        assert result['removed'] == result['kept'] == 1
        assert [item['id'] for item in result['items']] == [2]
        with h.Session() as db:
            fresh, created = xa.upsert(db, dict(email='synthetic-new@example.invalid',
                                               key='synthetic-new-key', balance=88))
            assert created and fresh.id == 2
        try:
            await lease.consume(response)
            await lease.settle()
            assert retired, 'native dedupe did not retire the removed identity'
            assert not xa.balance_unavailable(2) and not xa._BALANCE_PENDING
            assert h.account(1) is not None and h.account(2).uid == 'synthetic-new@example.invalid'
        finally:
            xa.note_balance_unavailable(2, pending_token=pending)
    h.run(check())


def test_native_dedupe_keeps_bound_identity_and_locks_removed_identity_through_commit(combined, routes):
    h, xa = combined.h, lease.xa
    identity = getattr(xa, 'account_identity_of', lambda _aid: 0)
    original = {aid: identity(aid) for aid in (1, 2, 3)}
    with h.Session() as db:
        db.add(lease.Account(id=2, platform='xingchi', uid='synthetic-1', status='active', auth_json='{}'))
        db.add(lease.Account(id=3, platform='workbuddy', uid='synthetic-1', status='active', auth_json='{}'))
        db.add(lease.ApiKey(key_hash='synthetic-hash', name='synthetic-binding', account_id=2))
        db.commit()
    entered = threading.Event()
    threads = []
    def contender():
        with xa.account_lock(1):
            entered.set()
    with h.Session() as db:
        native_commit = db.commit
        def commit():
            worker = threading.Thread(target=contender, daemon=True)
            threads.append(worker)
            worker.start()
            assert not entered.wait(.03), 'native dedupe committed outside the account lock'
            return native_commit()
        db.commit = commit
        try:
            result = routes.dedupe_accounts(True, db)
        finally:
            for worker in threads:
                worker.join(3)
    assert result['removed'] == 2 and [item['id'] for item in result['items']] == [1, 3]
    assert h.account(2) is not None and h.account(1) is h.account(3) is None
    assert identity(1) != original[1] and identity(2) == original[2] and identity(3) == original[3]


def test_native_dedupe_commit_failure_does_not_retire(combined, routes):
    h, xa = combined.h, lease.xa
    identity = getattr(xa, 'account_identity_of', lambda _aid: 0)
    with h.Session() as db:
        db.add(lease.Account(id=2, platform='xingchi', uid='synthetic-1', status='active', auth_json='{}'))
        db.commit()
    original = {aid: identity(aid) for aid in (1, 2)}
    xa.note_balance_unavailable(2)
    with h.Session() as db:
        def reject():
            raise RuntimeError('synthetic commit failure')
        db.commit = reject
        with pytest.raises(RuntimeError, match='synthetic commit failure'):
            routes.dedupe_accounts(True, db)
        db.rollback()
    assert {aid: identity(aid) for aid in (1, 2)} == original
    assert h.account(1) is not None and h.account(2) is not None and xa.balance_unavailable(2)


def test_native_dedupe_preserves_new_xingchi_row_outside_the_acquired_lock_set(combined, routes):
    h, xa = combined.h, lease.xa
    inserted = []
    with h.Session() as db:
        native_rollback = db.rollback
        def after_preview():
            native_rollback()
            with h.Session() as insert:
                row = lease.Account(platform='xingchi', uid='synthetic-1', status='active',
                                    auth_json='{"key":"synthetic-new-key","balance":88}')
                insert.add(row)
                insert.commit()
                inserted.append(row.id)
        db.rollback = after_preview
        result = routes.dedupe_accounts(True, db)
    assert inserted == [2]
    assert result == dict(removed=0, kept=1, items=[])
    assert h.account(1) is not None and h.account(2) is not None
    assert xa.account_identity_of(2) == 0
