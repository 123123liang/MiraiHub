"""Native import, credential rotation, and inflight projection contracts."""
import copy
import importlib
import json

import pytest
from fastapi import FastAPI

from tests.test_xingchi_account_state_integration import connected, world


@pytest.fixture
def store(connected, monkeypatch):
    names = {
        'Account': ('admin.models', 'Account'),
        'pg': ('admin.platform.xingchi', 'platform_gateway'),
        'xr': ('admin.platform.xingchi.routers', 'accounts'),
        'xa': ('admin.platform.xingchi.services', 'accounts'),
        'ar': ('admin.routers', 'accounts'),
    }
    for name, (package, attribute) in names.items():
        module = importlib.import_module(package + '.' + attribute) if name != 'Account' else None
        value = getattr(importlib.import_module(package), attribute) if module is None else module
        monkeypatch.setitem(globals(), name, value)
    sessions = connected.sessions
    db_module = importlib.import_module('admin.db')
    for module in (pg, xr, db_module):
        monkeypatch.setattr(module, 'SessionLocal', sessions)
    yield sessions, None


@pytest.mark.parametrize('followup', ['read_failure', 'missing_access'])
def test_import_refresh_preserves_fields_and_inflight_projection(store, monkeypatch, followup):
    Session, _ = store
    monkeypatch.setenv(xa.XINGCHI_ACCOUNT_INFLIGHT, '2')
    record = {'email': 'synthetic-contract@example.invalid',
              'refreshToken': 'synthetic-imported-refresh',
              'accessToken': 'synthetic-existing-access',
              'apiKey': 'synthetic-imported-key', 'group': 'synthetic-group',
              'balance': 19.75, 'status': 'active'}
    original = copy.deepcopy(record)
    records = ar._parse_backup_records(json.dumps({'items': [record]}), preserve_errors=True)
    assert records == [record]
    with Session() as db:
        row, created = pg._Ops().import_record(db, records[0])
        assert created is True and row.balance_remain == 19
        assert records == [original] and record == original
        aid = row.id
        before = xa.inflight_snapshot()
        assert str(aid) not in before['counts']
        assert xa.hold(aid) == 1
        try:
            held = xa.inflight_snapshot()
            assert held['revision'] == before['revision'] + 1
            assert held['counts'][str(aid)] == 1
            assert ar._xingchi_inflight_fields(row) == {'inflight': 1, 'inflight_limit': 2}
            calls = []

            def request(path, **kwargs):
                assert xa.account_lock(aid)._is_owned()
                calls.append(path)
                if path == '/api/v1/auth/refresh':
                    assert kwargs['body'] == {'refresh_token': 'synthetic-imported-refresh'}
                    data = {'refresh_token': 'synthetic-rotated-refresh'}
                    if followup != 'missing_access':
                        data['access_token'] = 'synthetic-rotated-access'
                    return 200, {'code': 0, 'data': data}
                assert followup == 'read_failure' and '/auth/me?' in path
                raise TimeoutError('synthetic-followup-detail')

            monkeypatch.setattr(pg, '_req', request)
            result = pg._Ops().refresh(db, aid)
            assert result['ok'] is True
            assert result.get('need_login') is not True
            assert calls.count('/api/v1/auth/refresh') == 1
            assert len(calls) == (2 if followup == 'read_failure' else 1)
            assert 'synthetic-followup-detail' not in repr(result)
            db.expire_all()
            current = db.get(Account, aid)
            info = json.loads(current.auth_json)
            assert info['refresh_token'] == 'synthetic-rotated-refresh'
            assert info['access_token'] == ('synthetic-existing-access' if followup == 'missing_access'
                                            else 'synthetic-rotated-access')
            assert info['key'] == 'synthetic-imported-key'
            assert info['group'] == 'synthetic-group'
            assert info['email'] == original['email']
            assert current.balance_remain == 19 and info['balance'] == 19.75
            assert xa.inflight_snapshot() == held
            assert ar._xingchi_inflight_fields(current) == {'inflight': 1, 'inflight_limit': 2}
        finally:
            xa.release(aid)
        after = xa.inflight_snapshot()
        assert after['revision'] == before['revision'] + 2
        assert str(aid) not in after['counts']
        assert ar._xingchi_inflight_fields(current) == {'inflight': 0, 'inflight_limit': 2}
    app = FastAPI()
    app.include_router(xr.router)
    assert '/api/xingchi/inflight/stream' in app.openapi()['paths']
