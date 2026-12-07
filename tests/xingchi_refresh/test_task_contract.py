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


# 定时余额刷新已迁到 services/balance.py：_run_refresh_balance 现在只是
# balance.run_all 的委托，不再经过 refresh_balance_only。原来这两条针对
# 该入口的持久化合同，改由 tests/test_xingchi_balance_maintenance.py 原生覆盖
# （_BalanceClient 在账号锁内重读并落盘轮换凭据）。
