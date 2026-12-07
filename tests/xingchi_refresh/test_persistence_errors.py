"""Synthetic driver diagnostics must not escape credential commit boundaries."""
import json
from types import SimpleNamespace
import pytest
from admin.platform.xingchi import platform_gateway as pg
from admin.platform.xingchi.routers import accounts as router
from admin.platform.xingchi.services import accounts as xa

MARKER='SYNTHETIC_CREDENTIAL_BIND_PARAMETER'
def objects(monkeypatch):
    acc=SimpleNamespace(id=9821,uid='synthetic@example.invalid',platform='xingchi',
        auth_json=json.dumps({'refresh_token':'synthetic-old','key':'synthetic-key'}),
        balance_remain=9,balance_total=9)
    state={'rollbacks':0}
    def commit():raise RuntimeError('synthetic driver parameters='+MARKER)
    def rollback():state['rollbacks']+=1
    db=SimpleNamespace(get=lambda *a:acc,add=lambda *a:None,commit=commit,rollback=rollback)
    monkeypatch.setattr(xa,'_fresh',lambda *a:acc)
    return acc,db,state
def safe(call,state):
    with pytest.raises(RuntimeError) as error:call()
    assert MARKER not in str(error.value)
    assert '保存失败' in str(error.value)
    assert error.value.__suppress_context__ is True
    assert state['rollbacks']==1
def test_refresh_commit_failure_returns_safe_summary(monkeypatch):
    acc,db,state=objects(monkeypatch)
    monkeypatch.setattr(pg,'refresh_account',lambda a:{'refresh_token':'synthetic-new','access_token':'synthetic-access'})
    safe(lambda:pg._Ops().refresh(db,acc.id),state)
def test_provision_commit_failure_cannot_enter_bulk_job_as_driver_text(monkeypatch):
    acc,db,state=objects(monkeypatch)
    monkeypatch.setattr(pg,'provision_fast',lambda a:{'patch':{'refresh_token':'synthetic-new'},'result':{}})
    safe(lambda:router._provision_account(db,acc,{}),state)
def test_legacy_checkin_commit_failure_has_safe_summary(monkeypatch):
    acc,db,state=objects(monkeypatch)
    monkeypatch.setattr(xa,'list_accounts',lambda db:[acc])
    monkeypatch.setattr(pg,'checkin_account',lambda a:{'ok':True,'new_refresh':'synthetic-next','balance':13})
    if hasattr(pg,'checkin_gap'):monkeypatch.setattr(pg,'checkin_gap',lambda:0)
    safe(lambda:pg._Ops().checkin(db),state)
