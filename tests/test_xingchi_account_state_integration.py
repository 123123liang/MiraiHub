"""Native import, process-local count, and shared-list integration contracts."""
import asyncio
import importlib
import json

import pytest

from datetime import datetime
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tests.xingchi_inflight_fixtures import isolated_admin, unconfigured


class FakeJob:
    def __init__(self, key, total):
        self.key, self.total, self.done = key, total, 0
        self.job_id = "synthetic-" + key
        self.status, self.result = "running", None
        self.started_at = self.updated_at = datetime.utcnow()
        self.progress = []
    def set_phase(self, phase):
        self.phase = phase
    def set_done(self, done, note=""):
        self.done = done
        self.progress.append((done, note))
    def snapshot(self):
        return {"job_id": self.job_id, "status": self.status, "total": self.total, "done": self.done, "result": self.result}

class FakeRunner:
    def __init__(self):
        self.job = self.running = None
        self.starts = 0
    def get(self, key):
        return self.running
    def by_id(self, job_id):
        return self.job if self.job and self.job.job_id == job_id else None
    def start(self, key, total, worker, title=""):
        self.starts += 1
        self.job = FakeJob(key, total)
        self.job.result = worker(self.job)
        self.job.status = "finished"
        return self.job


@pytest.fixture
def world(monkeypatch, tmp_path):
    with isolated_admin(monkeypatch, tmp_path) as modules:
        modules.module('admin.security', require_admin=lambda: True,
                       clean_display_name=lambda value: value,
                       check_quota=unconfigured, get_key_row=unconfigured, hash_key=unconfigured)
        modules.module('admin.backend')
        modules.module('admin.wb_login', validate_credential=unconfigured)
        modules.module('admin.upstream_errors', stored_info=lambda *args: {})
        modules.module('admin.post_login', states=lambda *args, **kwargs: {})
        modules.module('admin.device_identity', EMPTY={}, describe=lambda rows: {})
        modules.module('admin.credential_codec',
                       CredentialDecodeError=type('CredentialDecodeError', (ValueError,), {}),
                       encrypt_credential=lambda value: value,
                       normalize_credential=lambda value: value)
        modules.native('admin.platform.xingchi')  # Execute native registration.
        xa = modules.native('admin.platform.xingchi.services.accounts')
        pg = modules.native('admin.platform.xingchi.platform_gateway')
        route = modules.native('admin.routers.accounts')
        models = modules.native('admin.models')
        db_module = modules.get('admin.db')
        security = modules.get('admin.security')
        for name, value in {'Base': db_module.Base, 'Account': models.Account,
                            'xa': xa, 'pg': pg, 'route': route}.items():
            monkeypatch.setitem(globals(), name, value)
        engine = create_engine('sqlite:///' + (tmp_path / 'accounts.sqlite3').as_posix(),
                               connect_args={'check_same_thread': False})
        db_module.Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
        db = sessions()
        runner, scheduled, closed = FakeRunner(), [], []
        def factory():
            session = sessions()
            close = session.close
            def close_and_record():
                closed.append(True)
                close()
            session.close = close_and_record
            return session
        monkeypatch.setattr(route, 'SessionLocal', factory)
        monkeypatch.setattr(route.jobrunner, 'RUNNER', runner)
        modules.module('admin.scheduler', ensure_platform_schedules=lambda value: scheduled.append(True))
        app = FastAPI()
        app.include_router(route.router)
        def dependency():
            session = sessions()
            try:
                yield session
            finally:
                session.close()
        app.dependency_overrides[db_module.get_db] = dependency
        app.dependency_overrides[security.require_admin] = lambda: True
        try:
            with TestClient(app) as client:
                yield SimpleNamespace(db=db, sessions=sessions, runner=runner,
                                      client=client, scheduled=scheduled, closed=closed)
        finally:
            db.close()
            engine.dispose()



@pytest.fixture
def connected(world, monkeypatch):
    # All SQL remains in the fixture's new per-test SQLite file. Empty related
    # tables let the real account-list SQL and serializer execute unchanged.
    Base.metadata.create_all(world.db.get_bind())
    monkeypatch.setattr(route.upstream_errors, 'stored_info', lambda *a: {}, raising=False)
    xa._INFLIGHT.clear()
    xa._INFLIGHT_REVISION = 0
    from admin import lifecycle
    lifecycle._SINGLETON = lifecycle.Lifecycle(clock=lambda: 0)
    lifecycle._SINGLETON.mark_ready()
    hub = importlib.import_module('admin.platform.xingchi.inflight_events').INFLIGHT_EVENTS
    assert pg.xaccounts is xa
    assert importlib.import_module('admin.platform.xingchi.routers.inflight').accounts is xa
    assert len(hub.subscribers) == 0
    try:
        yield world
    finally:
        assert xa.inflight_snapshot()['counts'] == {}
        assert len(hub.subscribers) == 0
        xa._INFLIGHT.clear()


def projected(world, aid):
    response = world.client.get('/api/accounts', headers={'X-Platform': 'xingchi'})
    assert response.status_code == 200
    result = response.json()
    rows = result['items']
    matches = [row for row in rows if row['id'] == aid]
    assert len(matches) == 1
    return matches[0]


def counts_and_projection(world, rows):
    before = xa.inflight_snapshot()
    assert before['counts'] == {}
    for account in rows:
        account.max_in_flight = 3
    world.db.commit()
    for account in rows:
        assert xa.hold(account.id) == 1
    held = xa.inflight_snapshot()
    assert held == {'revision': before['revision'] + len(rows),
                    'counts': {str(account.id): 1 for account in rows}}
    try:
        for account in rows:
            row = projected(world, account.id)
            assert (row['inflight'], row['inflight_limit'], row['platform']) == (1, 3, 'xingchi')
        assert held['counts'] == {str(account.id): 1 for account in rows}
    finally:
        for account in rows:
            xa.release(account.id)
    after = xa.inflight_snapshot()
    assert after == {'revision': before['revision'] + 2 * len(rows), 'counts': {}}
    for account in rows:
        xa.release(account.id)
        row = projected(world, account.id)
        assert (row['inflight'], row['inflight_limit']) == (0, 3)
    assert xa.inflight_snapshot() == after
    assert held['counts'] == {str(account.id): 1 for account in rows}


@pytest.mark.parametrize('source,expected_uid', [
    ({'email': 'synthetic-email@example.invalid', 'key': 'synthetic-value'}, 'synthetic-email@example.invalid'),
    ({'key': 'synthetic-key-only'}, 'xingchi-key-synthetic-key-only'),
    ({'key_id': 0}, 'xingchi-key-0'),
    ({'account': ' synthetic-alias@example.invalid ', 'apiKey': 'synthetic-value'}, 'synthetic-alias@example.invalid'),
])
def test_manual_normalization_and_list_use_same_account_state(connected, source, expected_uid):
    world = connected
    payload = {'auth_json': json.dumps(source)}
    response = world.client.post('/api/accounts', headers={'X-Platform': 'xingchi'}, json=payload)
    assert response.status_code == 200
    assert response.json()['ok'] and not response.json()['duplicated']
    account = world.db.query(Account).one()
    assert account.uid == json.loads(account.auth_json)['email'] == expected_uid
    repeat = world.client.post('/api/accounts', headers={'X-Platform': 'xingchi'}, json=payload)
    assert repeat.status_code == 200 and repeat.json()['duplicated']
    assert world.db.query(Account).count() == 1
    counts_and_projection(world, [account])


def test_ops_import_and_shared_list_use_native_service(connected):
    world = connected
    account, added = pg._Ops().import_record(world.db, {'account': 'synthetic-ops@example.invalid', 'key': 'synthetic-value'})
    assert added and account.platform == 'xingchi'
    assert world.db.query(Account).count() == 1
    counts_and_projection(world, [account])


def test_async_wrapper_preserves_failure_and_projects_added_accounts(connected):
    world = connected
    rows = [{'key_id': 101}, 42, {'account': 'synthetic-batch@example.invalid', 'apiKey': 'synthetic-value'}]
    response = world.client.post('/api/accounts/import-async', json={'storage': 'xingchi', 'text': json.dumps({'accounts': rows})})
    assert response.status_code == 200
    result = response.json()
    assert (result['total'], result['done']) == (3, 3)
    assert {key: result['result'][key] for key in ('total', 'added', 'updated', 'failed')} == {'total': 3, 'added': 2, 'updated': 0, 'failed': 1}
    assert world.runner.starts == 1 and world.runner.job.status == 'finished'
    accounts = world.db.query(Account).order_by(Account.id).all()
    assert len(accounts) == 2
    counts_and_projection(world, accounts)


def test_imported_account_revision_reaches_native_stream_and_cleans_up(connected):
    world = connected
    account, added = xa.import_record(world.db, {'key_id': 202})
    assert added
    api = importlib.import_module('admin.platform.xingchi.routers.inflight')
    class Request:
        async def is_disconnected(self):
            return False
    def parsed(frame):
        event, data = frame.splitlines()[:2]
        assert event == 'event: inflight'
        return json.loads(data.removeprefix('data: '))
    async def case():
        stream = api.inflight_frames(Request())
        try:
            assert parsed(await anext(stream)) == {'revision': 0, 'counts': {}}
            xa.hold(account.id)
            assert parsed(await asyncio.wait_for(anext(stream), 2)) == {'revision': 1, 'counts': {str(account.id): 1}}
            xa.release(account.id)
            assert parsed(await asyncio.wait_for(anext(stream), 2)) == {'revision': 2, 'counts': {}}
        finally:
            if xa.inflight_of(account.id):
                xa.release(account.id)
            await stream.aclose()
    asyncio.run(case())
