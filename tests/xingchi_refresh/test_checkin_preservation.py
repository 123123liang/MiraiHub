"""Bulk check-in preserves exact balance, locking, redaction, and pacing."""
import json

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from admin.db import Base
from admin.models import Account
from admin.platform.xingchi import platform_gateway as pg
from admin.platform.xingchi.services import accounts as xa


def test_local_bulk_checkin_keeps_exact_balance_lock_redaction_and_pacing(monkeypatch):
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    db = Session()
    try:
        rows = [Account(platform='xingchi', uid='synthetic-%s' % n,
                        auth_json=json.dumps({'refresh_token': 'synthetic-old-%s' % n,
                                              'key': 'synthetic-preserve',
                                              'nested': {'preserve': n}})) for n in (1, 2)]
        db.add_all(rows)
        db.commit()
        ids = [r.id for r in rows]
        events, sleeps = [], []
        original_fresh, original_commit = xa._fresh, db.commit

        def reread(session, account):
            assert xa.account_lock(account.id)._is_owned()
            events.append(('reread', account.id))
            return original_fresh(session, account)

        def checkin(account):
            assert xa.account_lock(account.id)._is_owned()
            events.append(('attempt', account.id))
            if account.id == ids[0]:
                raise RuntimeError('synthetic-upstream-value-must-not-escape')
            return {'supported': True, 'ok': True, 'new_refresh': 'synthetic-next',
                    'new_access': 'synthetic-access', 'balance': 12.625,
                    'nested': {'token': 'synthetic-nested-secret', 'kept': 'visible'}}

        def commit():
            assert xa.account_lock(ids[1])._is_owned()
            events.append(('commit', ids[1]))
            return original_commit()

        monkeypatch.setattr(xa, 'list_accounts', lambda _: rows)
        monkeypatch.setattr(xa, '_fresh', reread)
        monkeypatch.setattr(pg, 'checkin_account', checkin)
        monkeypatch.setattr(pg, 'checkin_gap', lambda: 1.75)
        monkeypatch.setattr(pg.random, 'random', lambda: 0.25)
        monkeypatch.setattr(pg.time, 'sleep', sleeps.append)
        monkeypatch.setattr(db, 'commit', commit)
        result = pg._Ops().checkin(db)

        assert result['ok'] == 1 and result['total'] == 2
        assert result['results'][0]['ok'] is False
        assert 'RuntimeError' in result['results'][0]['error']
        assert 'synthetic-upstream-value-must-not-escape' not in str(result)
        assert 'new_refresh' not in result['results'][1]
        assert 'new_access' not in result['results'][1]
        assert result['results'][1]['nested'] == {'kept': 'visible'}
        assert sleeps == [2.0]
        assert events == [('reread', ids[0]), ('attempt', ids[0]),
                          ('reread', ids[1]), ('attempt', ids[1]), ('commit', ids[1])]
        with Session() as reader:
            stored = reader.get(Account, ids[1])
            info = json.loads(stored.auth_json)
            assert info['balance'] == 12.625
            assert stored.balance_remain == stored.balance_total == 13
            assert info['refresh_token'] == 'synthetic-next'
            assert info['access_token'] == 'synthetic-access'
            assert info['key'] == 'synthetic-preserve'
            assert info['nested'] == {'preserve': 2}
            assert isinstance(info['token_updated_at'], int)
            assert json.loads(reader.get(Account, ids[0]).auth_json)['refresh_token'] == 'synthetic-old-1'
    finally:
        db.close()
        engine.dispose()


def test_save_rotated_commit_guard_suppresses_driver_and_rollback_text():
    from types import SimpleNamespace
    import pytest

    def unsafe(*_):
        raise RuntimeError('synthetic-sensitive-driver-parameter')

    account = SimpleNamespace(auth_json=json.dumps({'keep': 'preserve'}))
    db = SimpleNamespace(add=lambda _: None, commit=unsafe, rollback=unsafe)
    with pytest.raises(RuntimeError) as error:
        pg.save_rotated(account, {'new_refresh': 'synthetic-next'}, db)
    assert str(error.value) == '星驰凭据保存失败：RuntimeError'
    assert error.value.__suppress_context__ is True
    assert 'synthetic-sensitive-driver-parameter' not in str(error.value)
