"""Refresh failure boundaries with synthetic requests and private SQLite."""
import json
from types import SimpleNamespace

import pytest

from admin import db as adb
from admin.models import Account, SystemSetting
from admin.platform.xingchi import platform_gateway as pg
from admin.platform.xingchi.services import accounts as xa
from admin.routers import accounts as ar
from tests.xingchi_refresh.test_contract_integration import store, Job, MARKER


def test_invalidate_failure_before_effect_never_recommits_dirty_credentials(store, monkeypatch, caplog):
    Session, (aid, _) = store
    counts = {'request': 0, 'poisoned_commit': 0, 'rollback': 0, 'invalidate': 0, 'close': 0}
    monkeypatch.setattr(xa, '_fresh', lambda db, row: row)
    def refresh(_):
        counts['request'] += 1
        return {'refresh_token': 'synthetic-new', 'balance': 23.75}
    monkeypatch.setattr(pg, 'refresh_account', refresh)
    def sessions():
        db = Session()
        commit, rollback, close = db.commit, db.rollback, db.close
        state = {'poisoned': False}
        def broken_commit():
            if any(isinstance(row, Account) and 'synthetic-new' in row.auth_json for row in db.dirty):
                state['poisoned'] = True
            if state['poisoned']:
                counts['poisoned_commit'] += 1
                raise RuntimeError(MARKER)
            return commit()
        def broken_rollback():
            if state['poisoned']:
                counts['rollback'] += 1
                raise RuntimeError(MARKER)
            return rollback()
        def broken_invalidate():
            counts['invalidate'] += 1
            # Deliberately fail BEFORE SQLAlchemy expunges or closes anything.
            assert db.in_transaction() and db.dirty
            raise RuntimeError(MARKER)
        def final_close():
            counts['close'] += 1
            return close()
        db.commit, db.rollback, db.invalidate, db.close = broken_commit, broken_rollback, broken_invalidate, final_close
        return db
    monkeypatch.setattr(adb, 'SessionLocal', sessions)
    monkeypatch.setattr(ar, 'SessionLocal', Session)
    job = Job()
    result = ar._run_refresh_batch([aid], job)
    assert result['refreshed'] == 0 and result['failed'] == 1
    assert result['detail'][0]['credential_persist_failed'] is True
    assert result['detail'][0]['need_login'] is False
    assert counts == {'request': 1, 'poisoned_commit': 1, 'rollback': 2, 'invalidate': 1, 'close': 1}
    assert MARKER not in repr((result, job.items)) + caplog.text
    with Session() as db:
        assert json.loads(db.get(Account, aid).auth_json)['refresh_token'] == 'old-1'
        lease = db.query(SystemSetting).filter(SystemSetting.key.like('account_refresh:%:lease')).one()
        assert json.loads(lease.value) == {}


@pytest.mark.parametrize('entry', ['provision', 'legacy_checkin'])
@pytest.mark.parametrize('status,payload,expected', [(401, {'code': 9}, True),
    (400, {'code': 'invalid_refresh_token'}, True), (400, {'reason': 'invalid_grant'}, True),
    (429, {'code': 9}, False), (500, {'code': 9}, False), (403, {'code': 9}, False)])
def test_auxiliary_refresh_producers_classify_only_explicit_login_failures(monkeypatch, entry, status, payload, expected):
    row = SimpleNamespace(id=8861, auth_json=json.dumps({'refresh_token': 'synthetic-old'}))
    monkeypatch.setattr(pg, '_req', lambda *a, **kw: (status, payload))
    if entry == 'provision':
        packed = pg.provision_fast(row)
        assert packed['patch'] == {}
        assert packed['result']['provision'] == 'refresh_failed'
        assert packed['result']['need_login'] is expected
        assert packed['result']['error']
    else:
        assert pg.checkin_account(row)['need_login'] is expected


@pytest.mark.parametrize('entry', ['provision', 'legacy_checkin'])
def test_auxiliary_refresh_producers_missing_rt_require_login(entry):
    row = SimpleNamespace(id=8862, auth_json='{}')
    if entry == 'provision':
        packed = pg.provision_fast(row)
        assert packed['patch'] == {}
        assert packed['result']['provision'] == 'skipped:no_refresh_token'
        assert packed['result']['need_login'] is True
        assert packed['result']['error']
    else:
        assert pg.checkin_account(row)['need_login'] is True
