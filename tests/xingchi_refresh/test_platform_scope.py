"""Non-Xingchi exact base contracts: real empty-cookie WPS and synthetic dispatch."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from admin import db as adb
from admin.db import Base
from admin.models import Account
from admin.platform import registry
from admin.platform.wps_lingxi import platform_gateway as wps
from admin.routers import accounts as ar

BASE_MESSAGE = '本网关：账号余额刷新失败，具体原因见上游原文'
WPS_ERROR = {'kind': 'auth', 'status': 401, 'message': '账号缺少 Cookie，请重新导入'}


@pytest.fixture
def base_contract():
    fixture = Path(__file__).parent / 'fixtures/refresh_base_functions.json'
    data = json.loads(fixture.read_text(encoding='utf-8'))
    assert data['head'] == '01b134a7c4c2742499534d2087c21cff2bf30f57'
    namespace = dict(vars(ar))
    for name in ['_refresh_batch_account', '_run_refresh_batch', 'refresh_account']:
        # Only the three authoritative source functions execute in memory.
        # Their decorators are absent, so no extra endpoint registration occurs.
        exec(compile(data['functions'][name], '<main-base-contract:' + name + '>', 'exec'), namespace)
    return namespace


@pytest.fixture
def scope_store(tmp_path, monkeypatch):
    engine = create_engine('sqlite:///' + (tmp_path / 'scope-only.sqlite3').as_posix(),
                           connect_args={'check_same_thread': False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    with Session() as db:
        rows = [Account(platform=platform, uid='synthetic-scope-' + platform,
                        status='active', auth_json='{}', balance_total=10, balance_remain=10)
                for platform in ['wps-lingxi', 'synthetic-other']]
        db.add_all(rows)
        db.commit()
        ids = {row.platform: row.id for row in rows}
    monkeypatch.setattr(adb, 'SessionLocal', Session)
    monkeypatch.setattr(ar, 'SessionLocal', Session)
    monkeypatch.setattr('admin.maintenance._reason', lambda _: '')
    monkeypatch.setenv('ADMIN_REFRESH_CONCURRENCY', '1')
    yield Session, ids
    engine.dispose()


def capture_single(fn, Session, aid, monkeypatch):
    counts = {'commit': 0, 'refresh': 0}
    with Session() as db, monkeypatch.context() as patch:
        commit, refresh = db.commit, db.refresh
        def counted_commit():
            counts['commit'] += 1
            return commit()
        def counted_refresh(row):
            counts['refresh'] += 1
            return refresh(row)
        patch.setattr(db, 'commit', counted_commit)
        patch.setattr(db, 'refresh', counted_refresh)
        try:
            response = {'body': fn(aid, _=True, db=db)}
        except HTTPException as exc:
            response = {'status_code': exc.status_code, 'detail': exc.detail}
    return response, counts


class Job:
    def __init__(self): self.items = []
    def set_phase(self, *args): pass
    def beat(self, *args): pass
    def add_item(self, item): self.items.append(dict(item))


def capture_batch(fn, aid):
    job = Job()
    return fn([aid], job), job.items


def test_real_wps_empty_cookie_single_matches_exact_base_shape(scope_store, base_contract, monkeypatch):
    Session, ids = scope_store
    aid = ids['wps-lingxi']
    with Session() as db:
        assert wps.WpsLingxiAccountOps().refresh(db, aid, force=True) == {'ok': False, 'error': WPS_ERROR}
    expected = ({'status_code': 502, 'detail': {'message': BASE_MESSAGE,
                 'upstream': {'message': WPS_ERROR}, 'platform': 'wps-lingxi'}},
                {'commit': 1, 'refresh': 1})
    assert capture_single(base_contract['refresh_account'], Session, aid, monkeypatch) == expected
    assert capture_single(ar.refresh_account, Session, aid, monkeypatch) == expected


def test_real_wps_empty_cookie_batch_matches_exact_base_shape(scope_store, base_contract):
    Session, ids = scope_store
    aid = ids['wps-lingxi']
    with Session() as db:
        row = db.get(Account, aid)
        expected = {'ok': False, 'status': 'error', 'reason': WPS_ERROR, 'platform': 'wps-lingxi'}
        assert base_contract['_refresh_batch_account'](db, row) == expected
        assert ar._refresh_batch_account(db, row) == expected
    original = capture_batch(base_contract['_run_refresh_batch'], aid)
    current = capture_batch(ar._run_refresh_batch, aid)
    assert current == original
    assert current[0]['failed'] == 1 and current[0]['refreshed'] == 0
    assert current[0]['detail'][0]['reason'] == WPS_ERROR
    assert 'need_login' not in current[0]['detail'][0]


@pytest.mark.parametrize('result', [{'ok': False, 'need_login': True},
    {'ok': False, 'error': 'synthetic-other-failed'}, {'ok': True, 'need_login': True}])
@pytest.mark.parametrize('entry', ['single', 'batch'])
def test_synthetic_other_exact_base_contract_even_with_foreign_flags(scope_store, base_contract,
                                                                   monkeypatch, result, entry):
    Session, ids = scope_store
    aid = ids['synthetic-other']
    class Spec:
        def storage(self): return 'synthetic-other'
    calls = []
    def refresh(db, account_id, *, force):
        calls.append((account_id, force))
        return dict(result)
    monkeypatch.setattr(registry, 'spec_of_account', lambda _: Spec())
    monkeypatch.setattr(registry, 'load_platform_gateway', lambda *a: SimpleNamespace(
        account_ops=lambda: SimpleNamespace(refresh=refresh)))
    if entry == 'single':
        original = capture_single(base_contract['refresh_account'], Session, aid, monkeypatch)
        current = capture_single(ar.refresh_account, Session, aid, monkeypatch)
        assert current == original
        assert current[1] == {'commit': 1, 'refresh': 1}
        if not result['ok']:
            assert current[0] == {'status_code': 502, 'detail': {'message': BASE_MESSAGE,
                'upstream': {'message': result.get('error') or '刷新失败'},
                'platform': 'synthetic-other'}}
        else:
            assert 'need_login' not in current[0]['body']
    else:
        original = capture_batch(base_contract['_run_refresh_batch'], aid)
        current = capture_batch(ar._run_refresh_batch, aid)
        assert current == original
        assert 'need_login' not in current[0]['detail'][0]
        assert 'credential_persist_failed' not in current[0]['detail'][0]
    assert calls == [(aid, True), (aid, True)]
