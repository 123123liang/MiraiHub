"""Refresh and bulk check-in share the account write lock."""
import ast
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from admin.db import Base
from admin.models import Account
from admin.platform.xingchi import platform_gateway as pg
from admin.platform.xingchi.services import accounts as xa, rewards


def test_refresh_and_rewards_share_one_account_lock():
    assert pg._lock_for(103) is xa.account_lock(103)
    assert pg._lock_for(103) is not pg._lock_for(104)


def test_refresh_reloads_stale_snapshot_before_using_single_use_token(monkeypatch):
    engine=create_engine('sqlite://',connect_args={'check_same_thread':False},poolclass=StaticPool)
    Base.metadata.create_all(engine)
    S=sessionmaker(bind=engine,expire_on_commit=False)
    s1,s2=S(),S()
    try:
        stale=Account(platform='xingchi',uid='synthetic-account',auth_json=json.dumps({
            'refresh_token':'synthetic-old','key':'synthetic-key','marker':'before'}))
        s1.add(stale);s1.commit()
        aid=stale.id
        newer=s2.get(Account,aid)
        newer.auth_json=json.dumps({'refresh_token':'synthetic-new','key':'synthetic-key','marker':'concurrent'})
        s2.commit()
        seen=[]
        def fake_refresh(acc):
            data=json.loads(acc.auth_json)
            seen.append(data['refresh_token'])
            return {'refresh_token':'synthetic-rotated','access_token':'synthetic-access'}
        monkeypatch.setattr(pg,'refresh_account',fake_refresh)
        assert pg._Ops().refresh(s1,aid)['ok']
        assert seen==['synthetic-new']
        s2.expire_all()
        stored=json.loads(s2.get(Account,aid).auth_json)
        assert stored['marker']=='concurrent'
        assert stored['refresh_token']=='synthetic-rotated'
    finally:
        s1.close();s2.close();engine.dispose()


def test_failed_locked_reread_never_uses_stale_token(monkeypatch):
    fake=SimpleNamespace(id=1,platform='xingchi',auth_json='{}')
    db=SimpleNamespace(get=lambda *_:fake)
    def unavailable(*_):
        raise RuntimeError('synthetic reread unavailable')
    monkeypatch.setattr(xa,'_fresh',unavailable)
    monkeypatch.setattr(pg,'refresh_account',lambda *_:pytest.fail('stale snapshot reached upstream refresh'))
    with pytest.raises(RuntimeError,match='synthetic reread'):
        pg._Ops().refresh(db,1)


def test_rotated_token_survives_followup_balance_request_failure(monkeypatch):
    account=SimpleNamespace(auth_json=json.dumps({'refresh_token':'synthetic-old'}))
    def request(path,**kwargs):
        if path=='/api/v1/auth/refresh':
            return 200,{'code':0,'data':{'refresh_token':'synthetic-new',
                'access_token':'synthetic-access','expires_in':99}}
        raise TimeoutError('synthetic-sensitive-followup-detail')
    monkeypatch.setattr(pg,'_req',request)
    result=pg.refresh_account(account)
    assert result['refresh_token']=='synthetic-new'
    assert result['access_token']=='synthetic-access'
    assert 'TimeoutError' in result['degraded']
    assert 'synthetic-sensitive-followup-detail' not in str(result)


def test_failed_refresh_keeps_original_error_if_balance_fallback_also_fails(monkeypatch):
    account=SimpleNamespace(auth_json=json.dumps({'refresh_token':'synthetic-old',
        'access_token':'synthetic-existing-access'}))
    def request(path,**kwargs):
        if path=='/api/v1/auth/refresh':
            return 401,{'code':401}
        raise TimeoutError('synthetic-sensitive-followup-detail')
    monkeypatch.setattr(pg,'_req',request)
    with pytest.raises(RuntimeError,match='refresh 失败 401'):
        pg.refresh_account(account)


def test_legacy_bulk_checkin_holds_shared_lock_through_reread_and_save(monkeypatch):
    events=[]
    stale=SimpleNamespace(id=103,uid='synthetic',auth_json=json.dumps({'refresh_token':'synthetic-old'}))
    fresh=SimpleNamespace(id=103,uid='synthetic',auth_json=json.dumps({'refresh_token':'synthetic-new'}))
    lock=xa.account_lock(103)
    monkeypatch.setattr(xa,'list_accounts',lambda _: [stale])
    def reread(*_):
        assert lock._is_owned()
        events.append('reread')
        return fresh
    def checkin(acc,db):
        assert lock._is_owned() and acc is fresh
        events.append('rotate')
        return {'ok':True,'new_refresh':'synthetic-next','balance':12}
    def save(acc,result,db):
        assert lock._is_owned() and acc is fresh
        events.append('save')
    monkeypatch.setattr(xa,'_fresh',reread)
    monkeypatch.setattr(pg,'checkin_with_retry',checkin)
    monkeypatch.setattr(pg,'save_rotated',save)
    db=SimpleNamespace(add=lambda _:None,commit=lambda:None)
    result=pg._Ops().checkin(db)
    assert events==['reread','rotate','save']
    assert result['ok']==1 and 'new_refresh' not in result['results'][0]






def test_upstream_ban_management_and_batch_pacing_are_preserved():
    assert callable(pg._Ops().diagnose_bans)
    assert callable(pg._Ops().purge_banned)
    source=Path(pg.__file__).read_text(encoding='utf-8')
    ops=next(n for n in ast.parse(source).body if isinstance(n,ast.ClassDef) and n.name=='_Ops')
    checkin=next(n for n in ops.body if isinstance(n,ast.FunctionDef) and n.name=='checkin')
    text=ast.get_source_segment(source,checkin)
    assert 'checkin_with_retry' in text and 'checkin_gap' in text and 'time.sleep' in text
    router=Path(pg.__file__).parent/'routers/accounts.py'
    text=router.read_text(encoding='utf-8')
    assert '/diagnose-bans' in text and '/purge-banned' in text
