"""有限余额投影不应阻止一次性刷新凭据的保存。"""
from datetime import datetime
import json

import pytest

from admin.models import Account
from admin.platform.xingchi import platform_gateway as pg
from admin.platform.xingchi.routers import accounts as xr
from admin.platform.xingchi.services import accounts as xa
from tests.xingchi_refresh.test_contract_integration import store

MISSING = object()
OLD_TIME = datetime(2026, 12, 1)
INVALID = 'synthetic-invalid-balance'
# 定时余额任务（balance_task）已迁到 services/balance.py：_run_refresh_balance
# 现在只是 balance.run_all 的委托，不再经过 refresh_balance_only。
# 该路径的轮换落盘 / 有限余额投影 / 持久化失败边界由
# tests/test_xingchi_balance_maintenance.py 原生覆盖，这里不再重复打桩。
ENTRIES = ['refresh', 'provision', 'checkin']


def invoke(Session, aid, entry, value, monkeypatch, *, persist_failure=False, optional_failure=False, diagnostic=None):
    patch = {'refresh_token': 'synthetic-next-refresh', 'access_token': 'synthetic-next-access'}
    if value is not MISSING:
        patch['balance'] = value
    if diagnostic:
        patch['degraded'] = diagnostic
    monkeypatch.setattr(xa, 'list_accounts', lambda db: [db.get(Account, aid)])
    monkeypatch.setattr(pg, 'refresh_account', lambda _: dict(patch))
    monkeypatch.setattr(pg, 'refresh_balance_only', lambda _: dict(patch))
    def provision(_):
        result = {'error': '可选操作未完成'} if optional_failure else {}
        if value is not MISSING:
            result['balance'] = value
        if diagnostic:
            result['degraded'] = diagnostic
        return {'patch': dict(patch), 'result': result}
    monkeypatch.setattr(pg, 'provision_fast', provision)
    def checkin(_):
        result = {'supported': True, 'ok': True, 'new_refresh': patch['refresh_token'],
                  'new_access': patch['access_token']}
        if value is not MISSING:
            result['balance'] = value
        if diagnostic:
            result['degraded'] = diagnostic
        return result
    monkeypatch.setattr(pg, 'checkin_account', checkin)

    def session():
        db = Session()
        if persist_failure:
            def unavailable():
                raise RuntimeError('synthetic-persistence-detail')
            db.commit = unavailable
        return db

    if entry == 'balance_task':
        monkeypatch.setattr(pg, 'SessionLocal', session)
        return pg._run_refresh_balance()
    with session() as db:
        if entry == 'refresh':
            return pg._Ops().refresh(db, aid)
        if entry == 'provision':
            item = {}
            xr._provision_account(db, db.get(Account, aid), item)
            return item
        return pg._Ops().checkin(db)


@pytest.fixture
def balance_store(store):
    Session, (aid, _) = store
    with Session() as db:
        row = db.get(Account, aid)
        info = json.loads(row.auth_json)
        info.update(balance=17.75, access_token='synthetic-old-access', preserve='kept')
        row.auth_json = json.dumps(info)
        row.balance_remain = row.balance_total = 17
        row.balance_synced_at = OLD_TIME
        db.commit()
    return Session, aid


@pytest.mark.parametrize('entry', ENTRIES)
@pytest.mark.parametrize('value,confirmed', [
    pytest.param(INVALID, False, id='invalid_text'),
    pytest.param('NaN', False, id='nan_text'),
    pytest.param('Infinity', False, id='inf_text'),
    pytest.param(float('-inf'), False, id='negative_inf'),
    pytest.param(None, False, id='null'),
    pytest.param(MISSING, False, id='missing'),
    pytest.param(0, True, id='zero'),
    pytest.param('0', True, id='zero_text'),
    pytest.param(12.625, True, id='finite_fraction'),
    pytest.param('12.625', True, id='finite_text'),
    pytest.param(-1.75, True, id='finite_negative'),
])
def test_four_consumers_preserve_rotation_and_only_project_finite_balance(
        balance_store, monkeypatch, entry, value, confirmed):
    Session, aid = balance_store
    result = invoke(Session, aid, entry, value, monkeypatch)
    with Session() as db:
        row = db.get(Account, aid)
        info = json.loads(row.auth_json)
        assert info['refresh_token'] == 'synthetic-next-refresh'
        assert info['access_token'] == 'synthetic-next-access'
        assert info['key'] == 'synthetic-key' and info['preserve'] == 'kept'
        assert isinstance(info['token_updated_at'], int)
        if confirmed:
            projected = int(round(float(value))) if entry in ('provision', 'checkin') else int(float(value))
            assert row.balance_remain == row.balance_total == projected
            assert info['balance'] == value
            if entry in ('refresh', 'balance_task'):
                assert row.balance_synced_at > OLD_TIME
            else:
                assert row.balance_synced_at == OLD_TIME
        else:
            assert row.balance_remain == row.balance_total == 17
            assert info['balance'] == 17.75 and row.balance_synced_at == OLD_TIME
    if entry == 'balance_task':
        assert result['ok'] == int(confirmed) and result['failed'] == int(not confirmed)
        if not confirmed:
            assert result['results'][0]['error'] == '余额未确认'
    else:
        public = result['results'][0] if entry == 'checkin' else result
        if not confirmed:
            if value is MISSING:
                assert 'degraded' not in public
            else:
                assert public['degraded'] == '余额未确认'
            assert 'balance' not in public
            assert INVALID not in repr(public)
        if entry == 'refresh':
            assert result['ok'] is True and result.get('need_login') is not True
        elif entry == 'checkin':
            assert result['ok'] == 1


@pytest.mark.parametrize('entry', ENTRIES)
def test_unconfirmed_balance_never_hides_credential_persistence_failure(balance_store, monkeypatch, entry):
    Session, aid = balance_store
    if entry == 'balance_task':
        result = invoke(Session, aid, entry, INVALID, monkeypatch, persist_failure=True)
        assert result['ok'] == 0 and result['failed'] == 1
        assert result['results'][0]['error'] == '余额刷新失败：_CredentialPersistenceFailed'
    else:
        with pytest.raises(pg._CredentialPersistenceFailed) as error:
            invoke(Session, aid, entry, INVALID, monkeypatch, persist_failure=True)
        assert str(error.value) == '星驰凭据保存失败：RuntimeError'
    with Session() as db:
        row = db.get(Account, aid)
        info = json.loads(row.auth_json)
        assert info['refresh_token'] == 'old-1' and info['access_token'] == 'synthetic-old-access'
        assert info['balance'] == 17.75 and row.balance_remain == 17
        assert row.balance_synced_at == OLD_TIME


@pytest.mark.parametrize('value,confirmed', [(INVALID, False), (0, True), (12.625, True)])
def test_degraded_refresh_retains_its_existing_rounding_and_login_classification(
        balance_store, monkeypatch, value, confirmed):
    Session, aid = balance_store
    monkeypatch.setattr(pg, 'refresh_account', lambda _: {'balance': value, 'need_login': True,
                                                        'degraded': '登录凭据已失效'})
    with Session() as db:
        result = pg._Ops().refresh(db, aid)
    assert result['ok'] is False and result['need_login'] is True
    assert result['error'] == '登录凭据已失效'
    if not confirmed:
        assert result['degraded'] == '登录凭据已失效' and 'balance' not in result
    with Session() as db:
        row = db.get(Account, aid)
        info = json.loads(row.auth_json)
        assert info['refresh_token'] == 'old-1'
        assert info['balance'] == (value if confirmed else 17.75)
        assert row.balance_remain == (int(round(float(value))) if confirmed else 17)
        assert row.balance_synced_at == OLD_TIME


def test_optional_provision_failure_after_unconfirmed_balance_still_saves_rotation(balance_store, monkeypatch):
    Session, aid = balance_store
    with pytest.raises(RuntimeError, match='可选操作未完成'):
        invoke(Session, aid, 'provision', INVALID, monkeypatch, optional_failure=True)
    with Session() as db:
        row = db.get(Account, aid)
        info = json.loads(row.auth_json)
        assert info['refresh_token'] == 'synthetic-next-refresh'
        assert info['access_token'] == 'synthetic-next-access'
        assert info['balance'] == 17.75 and row.balance_remain == 17
        assert row.balance_synced_at == OLD_TIME


@pytest.mark.parametrize('entry', ['refresh', 'provision', 'checkin'])
@pytest.mark.parametrize('value', [INVALID, MISSING], ids=['invalid', 'missing'])
def test_unconfirmed_balance_preserves_existing_safe_diagnostic(balance_store, monkeypatch, entry, value):
    Session, aid = balance_store
    result = invoke(Session, aid, entry, value, monkeypatch, diagnostic='读取余额暂未完成')
    public = result['results'][0] if entry == 'checkin' else result
    assert public['degraded'] == '读取余额暂未完成'
    with Session() as db:
        row = db.get(Account, aid)
        assert json.loads(row.auth_json)['refresh_token'] == 'synthetic-next-refresh'
        assert row.balance_remain == 17 and row.balance_synced_at == OLD_TIME
