"""Refresh failures use a safe recoverable contract through the shared router."""
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from admin.db import Base
from admin.models import Account
from admin.platform.xingchi import platform_gateway as pg
from admin.platform.xingchi.routers import accounts as xrouter
from admin.routers import accounts as router
from admin.platform import registry


@pytest.mark.parametrize('case,expected,need_login', [
    ('missing', 409, True), ('401', 409, True), ('invalid400', 409, True),
    ('403', 502, False), ('429', 502, False), ('500', 502, False),
    ('network', 502, False), ('degraded401', 409, True), ('degraded429', 502, False),
])
def test_refresh_result_reaches_router_without_500_or_sensitive_text(monkeypatch, case, expected, need_login):
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    Base.metadata.create_all(engine); Session = sessionmaker(bind=engine, expire_on_commit=False)
    secret = 'synthetic-sensitive-upstream-detail'
    try:
        with Session() as db:
            info = {'key': 'synthetic-key', 'marker': 'keep'}
            if case != 'missing': info['refresh_token'] = 'synthetic-refresh'
            if case.startswith('degraded'): info['access_token'] = 'synthetic-access'
            row = Account(platform='xingchi', uid='synthetic@example.invalid', status='active',
                          balance_remain=17, auth_json=json.dumps(info))
            db.add(row); db.commit()
            def request(path, **kwargs):
                if '/auth/me' in path:
                    return 200, {'code': 0, 'data': {'balance': 21.75}}
                if case == 'network': raise TimeoutError(secret)
                status = 400 if case == 'invalid400' else int(case.removeprefix('degraded'))
                return status, {'code': 9, 'reason': 'INVALID_REFRESH_TOKEN' if case == 'invalid400' else 'UNKNOWN',
                                'message': secret, 'token': secret}
            monkeypatch.setattr(pg, '_req', request)
            monkeypatch.setattr(registry, 'spec_of_account', lambda account: pg_spec)
            monkeypatch.setattr(registry, 'load_platform_gateway', lambda *a: pg.XingchiGateway())
            class Spec:
                def storage(self): return 'xingchi'
            pg_spec = Spec()
            with pytest.raises(HTTPException) as exc:
                router.refresh_account(row.id, _=True, db=db)
            assert exc.value.status_code == expected
            assert exc.value.detail['need_login'] is need_login
            assert secret not in json.dumps(exc.value.detail)
            db.refresh(row)
            data = json.loads(row.auth_json)
            assert data['marker'] == 'keep'
            if case.startswith('degraded'):
                assert row.balance_remain == 22
                assert data['balance'] == 21.75
                assert data['refresh_token'] == 'synthetic-refresh'
                assert data['access_token'] == 'synthetic-access'
    finally:
        engine.dispose()


@pytest.mark.parametrize('need_login', [True, False])
def test_refresh_all_cannot_report_semantic_failure_as_success(monkeypatch, need_login):
    ops = SimpleNamespace(refresh=lambda *a: {'ok': False, 'need_login': need_login,
                                            'error': 'synthetic-sensitive-upstream-detail'})
    monkeypatch.setattr(pg, 'XingchiGateway', lambda: SimpleNamespace(account_ops=lambda: ops))
    item = {}
    def bulk(title, one):
        with pytest.raises(RuntimeError) as error:
            one(None, 7, item)
        assert 'synthetic-sensitive-upstream-detail' not in str(error.value)
        assert item['need_login'] is need_login
        assert item.get('state') != 'ok'
    monkeypatch.setattr(xrouter, '_bulk_job', bulk)
    xrouter.refresh_all(True)


def test_initial_provision_refresh_failure_never_echoes_upstream_payload(monkeypatch):
    secret = 'synthetic-sensitive-upstream-detail'
    monkeypatch.setattr(pg, '_req', lambda *a, **k: (429, {'message': secret, 'token': secret}))
    row = SimpleNamespace(auth_json=json.dumps({'refresh_token': 'synthetic-refresh'}))
    packed = pg.provision_fast(row)
    assert packed['patch'] == {}
    assert packed['result']['provision'] == 'refresh_failed'
    assert packed['result']['need_login'] is False
    assert '429' in packed['result']['error']
    assert secret not in json.dumps(packed)
