"""After refresh rotation, optional failures must still persist the new token."""
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from admin.db import Base
from admin.models import Account
from admin.platform.xingchi import platform_gateway as pg
from admin.platform.xingchi.routers import accounts as router


@pytest.mark.parametrize('stage', ['checkin', 'balance', 'key', 'missing_access'])
def test_provision_preserves_rotated_patch_after_optional_failures(monkeypatch, stage):
    acc = SimpleNamespace(id=9001, auth_json=json.dumps({'refresh_token': 'synthetic-old',
                                                       'access_token': 'synthetic-old-access'}))
    def request(path, **kwargs):
        if path.endswith('/auth/refresh'):
            data = {'refresh_token': 'synthetic-new'}
            if stage != 'missing_access': data['access_token'] = 'synthetic-new-access'
            return 200, {'code': 0, 'data': data}
        if stage == 'checkin' or (stage == 'balance' and '/auth/me' in path):
            raise RuntimeError('synthetic-sensitive-echo')
        if stage == 'balance':
            return 400, {'reason': 'CHECKIN_ALREADY_CLAIMED'}
        return 200, {'code': 0, 'data': {'amount': 2, 'new_balance': 5}}
    monkeypatch.setattr(pg, '_req', request)
    def key(*args, **kwargs):
        if stage == 'key': raise RuntimeError('synthetic-sensitive-echo')
        return {'key': 'synthetic-key'}
    monkeypatch.setattr(pg, '_create_key', key)
    result = pg.provision_fast(acc)
    assert result['patch']['refresh_token'] == 'synthetic-new'
    if stage == 'missing_access': assert 'access_token' not in result['patch']
    else: assert result['patch']['access_token'] == 'synthetic-new-access'
    assert result['result'].get('error')
    assert 'synthetic-sensitive-echo' not in json.dumps(result['result'])


@pytest.mark.parametrize('stage', ['exception', 'missing_access'])
def test_legacy_checkin_returns_new_credentials_after_rotation(monkeypatch, stage):
    acc = SimpleNamespace(id=9002, auth_json=json.dumps({'refresh_token': 'synthetic-old'}))
    def request(path, **kwargs):
        if path.endswith('/auth/refresh'):
            data = {'refresh_token': 'synthetic-new'}
            if stage != 'missing_access': data['access_token'] = 'synthetic-access'
            return 200, {'code': 0, 'data': data}
        raise RuntimeError('synthetic-sensitive-echo')
    monkeypatch.setattr(pg, '_req', request)
    result = pg.checkin_account(acc)
    assert not result['ok'] and result['new_refresh'] == 'synthetic-new'
    assert 'synthetic-sensitive-echo' not in result['error']


def test_second_failed_retry_also_persists_rotated_credentials(monkeypatch):
    results = iter([{'ok': False, 'error': 'checkin 429', 'new_refresh': 'synthetic-first'},
                    {'ok': False, 'error': 'checkin 503', 'new_refresh': 'synthetic-second'}])
    saved = []; sleeps = []
    monkeypatch.setattr(pg, 'checkin_account', lambda acc: next(results))
    monkeypatch.setattr(pg, 'save_rotated', lambda acc, result, db: saved.append(result['new_refresh']))
    monkeypatch.setattr(pg.time, 'sleep', sleeps.append)
    assert not pg.checkin_with_retry(SimpleNamespace(id=9003), object())['ok']
    assert saved == ['synthetic-first', 'synthetic-second']
    assert sleeps == [12]


def test_provision_router_rereads_and_commits_token_before_reporting_failure(monkeypatch):
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    Base.metadata.create_all(engine); Session = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        with Session() as old, Session() as writer:
            acc = Account(platform='xingchi', uid='synthetic@example.invalid',
                          auth_json=json.dumps({'refresh_token': 'synthetic-old', 'marker': 'preserve'}))
            old.add(acc); old.commit()
            fresh = writer.get(Account, acc.id)
            fresh.auth_json = json.dumps({'refresh_token': 'synthetic-current', 'marker': 'preserve'})
            writer.commit()
            seen = []
            def provision(row):
                seen.append(json.loads(row.auth_json)['refresh_token'])
                return {'patch': {'refresh_token': 'synthetic-next'},
                        'result': {'error': 'optional operation failed'}}
            monkeypatch.setattr(pg, 'provision_fast', provision)
            with pytest.raises(RuntimeError, match='optional operation failed'):
                router._provision_account(old, acc, {})
            assert seen == ['synthetic-current']
            writer.expire_all()
            assert json.loads(writer.get(Account, acc.id).auth_json) == {
                'refresh_token': 'synthetic-next', 'marker': 'preserve',
                'token_updated_at': json.loads(acc.auth_json)['token_updated_at']}
    finally:
        engine.dispose()
