"""Semantic keepalive results and balance refresh task persistence."""
from contextlib import asynccontextmanager
from datetime import datetime,timedelta
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from admin.db import Base
from admin.models import Account
from admin.platform.xingchi import platform_gateway as pg
from admin.platform.xingchi.services import rewards as xr








@pytest.mark.parametrize('outcome,expected',[({'ok':True},{'ok':1,'fail':0}),
    ({'ok':False,'need_login':True},{'ok':0,'fail':1}),({'ok':False},{'ok':0,'fail':1})])
def test_keepalive_counts_semantic_result(monkeypatch,outcome,expected):
    monkeypatch.setattr(pg.xaccounts,'list_accounts',lambda _:[SimpleNamespace(id=1)])
    monkeypatch.setattr(pg._Ops,'refresh',lambda *_:outcome)
    assert pg._Ops().keepalive(None)==expected


@pytest.fixture
def balance_db(monkeypatch):
    engine=create_engine('sqlite://',connect_args={'check_same_thread':False},poolclass=StaticPool)
    Base.metadata.create_all(engine)
    S=sessionmaker(bind=engine,expire_on_commit=False)
    old=datetime(2026,12,4,1)
    with S() as db:
        row=Account(platform='xingchi',uid='synthetic@example.invalid',balance_remain=321,
            balance_total=321,balance_synced_at=old,auth_json=json.dumps({
                'refresh_token':'synthetic-old','key':'synthetic-key','marker':'keep'}))
        db.add(row);db.commit();aid=row.id
    monkeypatch.setattr(pg,'SessionLocal',S)
    yield S,aid,old
    engine.dispose()


def test_failed_balance_read_keeps_timestamp_but_persists_rotated_token(balance_db,monkeypatch):
    S,aid,old=balance_db
    monkeypatch.setattr(pg,'refresh_balance_only',lambda _:{'refresh_token':'synthetic-new',
        'access_token':'synthetic-access','degraded':'synthetic-read-failure'})
    result=pg._run_refresh_balance()
    assert result['ok']==0 and result['failed']==1
    with S() as db:
        row=db.get(Account,aid);data=json.loads(row.auth_json)
        assert row.balance_synced_at==old and row.balance_remain==321
        assert data['refresh_token']=='synthetic-new' and data['marker']=='keep'


def test_successful_balance_read_updates_timestamp_and_exact_auth_balance(balance_db,monkeypatch):
    S,aid,old=balance_db
    monkeypatch.setattr(pg,'refresh_balance_only',lambda _:{'balance':432.75})
    result=pg._run_refresh_balance()
    assert result['ok']==1 and result['failed']==0
    with S() as db:
        row=db.get(Account,aid)
        assert row.balance_synced_at>old and row.balance_remain==432
        assert json.loads(row.auth_json)['balance']==432.75
