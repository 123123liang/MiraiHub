"""Concurrency settings scenarios using complete native product modules."""
from decimal import Decimal
import json
import os
import threading
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field, ValidationError
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from pathlib import Path
import hashlib

from tests.helpers.xingchi_concurrency import ROOT, settings_runtime

MISSING = object()


@pytest.fixture
def runtime(monkeypatch, request):
    with settings_runtime(monkeypatch) as native:
        bindings = {
            'db_module': native.db, 'Account': native.models.Account,
            'SystemSetting': native.models.SystemSetting, 'service': native.service,
            'routes': native.routes, 'require_admin': native.require_admin,
            'ENV': (native.service.XINGCHI_ACCOUNT_INFLIGHT,
                    native.service.XINGCHI_BASE_INFLIGHT, native.service.XINGCHI_MAX_INFLIGHT),
        }
        for name, value in bindings.items():
            monkeypatch.setitem(globals(), name, value)
        legacy = json.loads((Path(__file__).parent /
                             'fixtures/xingchi_concurrency_legacy.json').read_text(encoding='utf-8'))
        model_namespace = {'BaseModel': BaseModel, 'Field': Field, '__name__': 'legacy_model'}
        exec(compile(legacy['ConcurrencyBody']['definition'], '<legacy-ConcurrencyBody>', 'exec'),
             model_namespace)
        monkeypatch.setitem(globals(), 'LegacyBody', model_namespace['ConcurrencyBody'])
        helper_namespace = {
            'json': json, 'INFLIGHT_SETTING_KEY': native.service.INFLIGHT_SETTING_KEY,
            '_inflight_cache': {'value': None, 'at': 0.0}, '__name__': 'legacy_helper',
        }
        for name in ('_read_setting', '_write_setting', 'set_configured_inflight'):
            exec(compile(legacy[name]['definition'], '<legacy-' + name + '>', 'exec'), helper_namespace)
        monkeypatch.setitem(globals(), 'legacy_setter', helper_namespace['set_configured_inflight'])
        source = 'admin/ui/src/api/xingchi-concurrency.ts'
        contents = (ROOT / source).read_text(encoding='utf-8')
        ending = chr(10) + '}' + chr(10)
        def fragment(text, marker):
            return marker + text.split(marker, 1)[1].split(ending, 1)[0] + ending
        hard = fragment(contents, 'export function applyXingchiAccountConcurrency(value: number, signal?: AbortSignal): Promise<XingchiConcurrencyReceipt> {')
        soft = fragment(contents, 'export function saveXingchiBaseConcurrency(value: number, signal?: AbortSignal): Promise<XingchiConcurrencyReceipt> {')
        page_source = 'admin/ui/src/pages/AccountsPage.vue'
        page = (ROOT / page_source).read_text(encoding='utf-8')
        binding = {'source': source, 'source_sha256': hashlib.sha256((ROOT / source).read_bytes()).hexdigest(),
            'page_source': page_source, 'page_source_sha256': hashlib.sha256((ROOT / page_source).read_bytes()).hexdigest(),
            'hard_fragment': hard, 'soft_fragment': soft,
            'page_hard_fragment': fragment(page, 'async function editAccountConcurrency(): Promise<void> {'),
            'page_soft_fragment': fragment(page, 'async function editBaseConcurrency(): Promise<void> {'),
            'payload_keys': {'hard_full': ['account_inflight', 'apply_to_all'], 'soft_only': ['base_inflight']}}
        monkeypatch.setitem(globals(), 'ui_binding', binding)
        monkeypatch.setitem(globals(), 'record', lambda gate, data:
                            request.node.user_properties.append((gate, data)))
        yield native

def native_model(model, payload, field):
    try:
        value = model.model_validate(payload)
    except ValidationError as error:
        return {'accepted': False, 'error_types': sorted(item['type'] for item in error.errors())}
    return {'accepted': True, 'normalized': getattr(value, field)}

def clear_caches():
    service._inflight_cache.update(value=None, at=0.0)
    service._base_cache.update(value=None, at=0.0)

@pytest.fixture
def state(monkeypatch, request, tmp_path, runtime):
    for name in ENV:
        monkeypatch.delenv(name, raising=False)
    clear_caches()
    engine = create_engine('sqlite:///' + (tmp_path / (request.node.name + '.sqlite3')).as_posix(),
                           connect_args={'check_same_thread': False, 'timeout': 5})
    Account.__table__.create(engine)
    SystemSetting.__table__.create(engine)
    data = SimpleNamespace(engine=engine, events=[], commits=[], observing=False, payloads=[])
    class ObservedSession(Session):
        def commit(self):
            result = super().commit()
            event = ('commit', threading.current_thread().name, service._CONCURRENCY_LOCK._is_owned())
            data.commits.append(event)
            if data.observing:
                data.events.append(event)
            return result
    data.SessionClass = ObservedSession
    data.factory = sessionmaker(bind=engine, class_=ObservedSession, expire_on_commit=False)
    def install(factory):
        monkeypatch.setattr(db_module, 'SessionLocal', factory)
        monkeypatch.setattr(routes, 'SessionLocal', factory)
    data.install = install
    install(data.factory)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[require_admin] = lambda: None
    client = TestClient(app, raise_server_exceptions=False)
    def http(method='PUT', body=MISSING):
        data.payloads.append({'method': method, 'body': None if body is MISSING else body})
        if body is MISSING:
            return client.request(method, '/api/xingchi/concurrency')
        return client.request(method, '/api/xingchi/concurrency', json=body)
    data.http = http
    def snapshot():
        with data.factory() as session:
            row = session.get(SystemSetting, service.INFLIGHT_SETTING_KEY)
            accounts = session.query(Account).order_by(Account.id).all()
            return {'raw': None if row is None else row.value,
                    'overrides': [(row.id, row.max_in_flight) for row in accounts]}
    data.snapshot = snapshot
    data.cfg = lambda: json.loads(data.snapshot()['raw']) if data.snapshot()['raw'] is not None else None
    def seed(cfg, overrides=(14, 0, None)):
        data.observing = False
        with data.factory() as session:
            session.query(SystemSetting).delete()
            session.query(Account).delete()
            if cfg is not None:
                session.add(SystemSetting(key=service.INFLIGHT_SETTING_KEY,
                                          value=cfg if isinstance(cfg, str) else json.dumps(cfg)))
            for index, override in enumerate(overrides, 1):
                session.add(Account(id=index, platform=service.PLATFORM, name='synthetic',
                                    uid='synthetic-' + str(index), auth_json='{}', max_in_flight=override))
            session.commit()
        clear_caches()
        data.commits.clear()
        data.events.clear()
    data.seed = seed
    seed({'account_inflight': 8, 'base_inflight': 3, 'extra': {'kept': True}})
    yield data
    client.close()
    engine.dispose()

def assert_no_http_write(state, body=MISSING, status=422):
    before = state.snapshot()
    count = len(state.commits)
    response = state.http(body=body)
    assert response.status_code == status, response.text
    assert state.snapshot() == before
    assert len(state.commits) == count
    return response

def spawn(name, function, errors):
    def target():
        try:
            function()
        except BaseException as error:
            errors.append((name, type(error).__name__, str(error)))
    thread = threading.Thread(name=name, target=target, daemon=True)
    thread.start()
    return thread

def test_r01_native_int_coercion(state):
    candidates = [('integer', 7), ('integer-string', '7'), ('integer-float', 7.0),
                  ('true', True), ('false', False), ('bytes', b'7'), ('decimal', Decimal('7')),
                  ('spaced-string', ' 7 '), ('signed-string', '+7'), ('decimal-string', '7.0')]
    results = []
    for label, value in candidates:
        old = native_model(LegacyBody, {'account_inflight': value}, 'account_inflight')
        hard = native_model(routes.ConcurrencyBody, {'account_inflight': value}, 'account_inflight')
        base = native_model(routes.ConcurrencyBody, {'base_inflight': value}, 'base_inflight')
        results.append({'input': label, 'old': old, 'new_hard': hard, 'new_base': base})
        assert hard == old and base == old
    record('R01', {'comparisons': results, 'candidate_count': len(candidates)})

def test_r02_native_bool_coercion_and_default(state):
    candidates = [('true', True), ('false', False), ('one', 1), ('zero', 0), ('two', 2),
                  ('float-one', 1.0), ('true-string', 'true'), ('false-string', 'false'),
                  ('yes-string', 'yes'), ('off-string', 'off'), ('one-string', '1'),
                  ('bytes', b'true'), ('invalid-string', 'invalid'), ('null', None)]
    results = []
    for label, value in candidates:
        payload = {'account_inflight': 5, 'apply_to_all': value}
        old = native_model(LegacyBody, payload, 'apply_to_all')
        new = native_model(routes.ConcurrencyBody, payload, 'apply_to_all')
        results.append({'input': label, 'old': old, 'new': new})
        assert old == new
    old_default = LegacyBody(account_inflight=5)
    new_default = routes.ConcurrencyBody(account_inflight=5)
    assert old_default.apply_to_all is True and new_default.apply_to_all is False
    assert 'apply_to_all' not in new_default.model_fields_set
    record('R02', {'comparisons': results, 'candidate_count': len(candidates),
                   'approved_defaults': {'old': old_default.apply_to_all, 'new': new_default.apply_to_all}})

def test_r03_extra_ignore_and_unknown_only(state):
    payloads = [{'account_inflight': 7, 'unknown': {'kept_out': True}},
                {'account_inflight': 7, 'account_infight': 19}]
    results = []
    for payload in payloads:
        old, new = LegacyBody.model_validate(payload), routes.ConcurrencyBody.model_validate(payload)
        for key in payload.keys() - {'account_inflight'}:
            assert key not in old.model_dump() and key not in new.model_dump()
        assert old.model_extra == new.model_extra
        response = state.http(body=payload)
        assert response.status_code == 200
        assert state.cfg()['account_inflight'] == 7
        results.append({'keys': list(payload), 'old_model_extra': old.model_extra, 'new_model_extra': new.model_extra})
    response = state.http(body={'base_inflight': 5, 'base_infight': 19})
    assert response.status_code == 200 and 'base_infight' not in state.cfg()
    for payload in [{'unknown': 7}, {'account_infight': 7}, {'base_infight': 7}]:
        assert_no_http_write(state, payload)
    record('R03', {'native_comparisons': results, 'unknown_only_422': 3})

def test_r04_base_only_preserves_other_values(state):
    before = state.snapshot()
    response = state.http(body={'base_inflight': 6})
    assert response.status_code == 200
    assert state.cfg() == {'account_inflight': 8, 'base_inflight': 6, 'extra': {'kept': True}}
    assert state.snapshot()['overrides'] == before['overrides']
    assert response.json()['applied_to_all'] is False and response.json()['cleared_overrides'] == 0
    record('R04', {'receipt': response.json(), 'overrides_preserved': True})

def test_r05_hard_only_preserves_other_values(state):
    before = state.snapshot()
    response = state.http(body={'account_inflight': 12})
    assert response.status_code == 200
    assert state.cfg() == {'account_inflight': 12, 'base_inflight': 3, 'extra': {'kept': True}}
    assert state.snapshot()['overrides'] == before['overrides']
    assert response.json()['applied_to_all'] is False and response.json()['cleared_overrides'] == 0
    record('R05', {'receipt': response.json(), 'overrides_preserved': True})

def test_r06_combined_fields_single_commit(state):
    response = state.http(body={'base_inflight': 7, 'account_inflight': 13})
    assert response.status_code == 200
    assert len(state.commits) == 1 and state.commits[0][2] is True
    assert state.cfg() == {'account_inflight': 13, 'base_inflight': 7, 'extra': {'kept': True}}
    assert response.json()['persisted'] == {'account_inflight': 13, 'base_inflight': 7}
    assert response.json()['configured'] == {'account_inflight': 13, 'base_inflight': 7}
    record('R06', {'receipt': response.json(), 'commits': state.commits})

def test_r07_empty_missing_and_nonobject_http(state):
    bodies = [('empty', {}), ('apply-only', {'apply_to_all': True}), ('missing', MISSING),
              ('list', []), ('string', 'invalid'), ('number', 7), ('null', None), ('unknown', {'unknown': 1})]
    for _, body in bodies:
        assert_no_http_write(state, body)
    record('R07', {'http_422_inputs': [label for label, _ in bodies], 'writes': 0})

def test_r08_explicit_null_is_not_omission(state):
    bodies = [{'account_inflight': None}, {'base_inflight': None},
              {'account_inflight': None, 'base_inflight': 4},
              {'base_inflight': None, 'account_inflight': 9},
              {'base_inflight': None, 'account_inflight': None}]
    for body in bodies:
        assert_no_http_write(state, body)
    record('R08', {'http_422_inputs': bodies, 'partial_updates': 0})

def test_r09_native_invalid_int_candidates(state):
    candidates = [('zero', 0), ('above-range', 51), ('negative', -2), ('fraction', 1.5),
                  ('invalid-string', 'invalid'), ('nan', float('nan')), ('infinity', float('inf')),
                  ('negative-infinity', -float('inf')), ('list', []), ('object', {})]
    results = []
    for label, value in candidates:
        old = native_model(LegacyBody, {'account_inflight': value}, 'account_inflight')
        new = native_model(routes.ConcurrencyBody, {'account_inflight': value}, 'account_inflight')
        base = native_model(routes.ConcurrencyBody, {'base_inflight': value}, 'base_inflight')
        results.append({'input': label, 'old': old, 'new_hard': new, 'new_base': base})
        assert not old['accepted'] and new == old and base == old
        if label not in {'nan', 'infinity', 'negative-infinity'}:
            for field in ['account_inflight', 'base_inflight']:
                assert_no_http_write(state, {field: value})
    record('R09', {'comparisons': results, 'nonfinite_boundary': 'native model; non-standard JSON numbers not emitted'})

def test_r10_boundaries_and_native_invalid_bool(state):
    receipts = []
    for field in ['account_inflight', 'base_inflight']:
        for value in [1, 50]:
            response = state.http(body={field: value})
            assert response.status_code == 200 and state.cfg()[field] == value
            receipts.append({'field': field, 'value': value, 'persisted': response.json()['persisted']})
    comparisons = []
    for value in [None, 'invalid', 2, [], {}]:
        payload = {'account_inflight': 5, 'apply_to_all': value}
        old = native_model(LegacyBody, payload, 'apply_to_all')
        new = native_model(routes.ConcurrencyBody, payload, 'apply_to_all')
        assert old == new
        comparisons.append({'input_type': type(value).__name__, 'input': value, 'old': old, 'new': new})
        if not old['accepted']:
            assert_no_http_write(state, payload)
        else:
            assert state.http(body=payload).status_code == 200
    record('R10', {'boundaries': receipts, 'bool_comparisons': comparisons})

def test_r11_explicit_hard_and_true_clear_once(state, monkeypatch):
    original = service.clear_all_overrides
    calls = []
    def observed(session):
        calls.append('clear')
        return original(session)
    monkeypatch.setattr(service, 'clear_all_overrides', observed)
    results = []
    for value in [True, 1, 'true']:
        state.seed({'account_inflight': 8, 'base_inflight': 3, 'extra': {'kept': True}})
        calls.clear()
        expected = sum(override is not None for _, override in state.snapshot()['overrides'])
        response = state.http(body={'account_inflight': 11, 'apply_to_all': value})
        assert response.status_code == 200 and calls == ['clear']
        assert response.json()['applied_to_all'] is True
        assert response.json()['cleared_overrides'] == expected == 2
        assert all(override is None for _, override in state.snapshot()['overrides'])
        results.append({'apply_input': value, 'receipt': response.json(), 'clear_calls': len(calls)})
    record('R11', {'variants': results})

def test_r12_explicit_field_gate_preserves_overrides(state, monkeypatch):
    calls = []
    original = service.clear_all_overrides
    def observed(session):
        calls.append('clear')
        return original(session)
    monkeypatch.setattr(service, 'clear_all_overrides', observed)
    payloads = [{'account_inflight': 10}, {'account_inflight': 10, 'apply_to_all': False},
                {'base_inflight': 6, 'apply_to_all': True}, {'base_inflight': 6, 'apply_to_all': 'true'},
                {'account_inflight': 10, 'apply_to_all_typo': True}]
    for payload in payloads:
        before = state.snapshot()['overrides']
        response = state.http(body=payload)
        assert response.status_code == 200 and calls == []
        assert state.snapshot()['overrides'] == before
        assert response.json()['applied_to_all'] is False and response.json()['cleared_overrides'] == 0
    record('R12', {'payloads': payloads, 'clear_calls': len(calls)})

def test_r13_missing_row_single_field_and_defaults(state):
    # 软并发起点常量由 #184 从 4 调到 10（默认启用无损折叠那一轮）。
    # 缺省行的回执跟随 main 的实际默认值，不写死历史值。
    from admin.platform.xingchi.services import accounts as xa
    results = []
    for field, value, other, default in [('base_inflight', 6, 'account_inflight', 10),
                                          ('account_inflight', 12, 'base_inflight',
                                           xa.BASE_INFLIGHT)]:
        state.seed(None)
        default_response = state.http('GET')
        assert default_response.status_code == 200
        default_body = default_response.json()
        assert default_body['configured'] == {'account_inflight': 10,
                                              'base_inflight': xa.BASE_INFLIGHT}
        assert default_body['persisted'] == {'account_inflight': None, 'base_inflight': None}
        assert default_body['max_inflight'] == 10
        response = state.http(body={field: value})
        assert response.status_code == 200 and state.cfg() == {field: value}
        receipt = response.json()
        assert receipt['persisted'][other] is None and receipt['configured'][other] == default
        assert receipt['persisted'][field] == value
        results.append({'field': field, 'receipt': receipt})
    record('R13', {'variants': results})

def test_r14_atomic_rmw_and_both_cache_lock(state, monkeypatch):
    original_read = service._concurrency_setting
    variants = [({'base_inflight': 6}, {'account_inflight': 11}, {'base_inflight': 6, 'account_inflight': 11}),
                ({'account_inflight': 12}, {'account_inflight': 13}, {'base_inflight': 3, 'account_inflight': 13}),
                ({'base_inflight': 7, 'account_inflight': 14}, {'base_inflight': 8},
                 {'base_inflight': 8, 'account_inflight': 14})]
    all_results = []
    for index, (first_change, second_change, expected) in enumerate(variants):
        state.seed({'account_inflight': 8, 'base_inflight': 3, 'extra': {'kept': True}})
        entered, release, second_started, second_read, second_done = [threading.Event() for _ in range(5)]
        first_name, second_name = 'rmw-first-' + str(index), 'rmw-second-' + str(index)
        errors = []
        def observed_read(session):
            value = original_read(session)
            name = threading.current_thread().name
            assert service._CONCURRENCY_LOCK._is_owned()
            state.events.append(('read', name, True))
            if name == first_name:
                entered.set()
                assert release.wait(3), 'first RMW release timeout'
            if name == second_name:
                second_read.set()
            return value
        class AuditedCache(dict):
            def __init__(self, name):
                super().__init__(value=None, at=0.0)
                self.name = name
            def update(self, *args, **kwargs):
                if state.observing:
                    owned = service._CONCURRENCY_LOCK._is_owned()
                    state.events.append(('cache-' + self.name, threading.current_thread().name, owned))
                    assert owned
                return super().update(*args, **kwargs)
        monkeypatch.setattr(service, '_concurrency_setting', observed_read)
        monkeypatch.setattr(service, '_inflight_cache', AuditedCache('hard'))
        monkeypatch.setattr(service, '_base_cache', AuditedCache('base'))
        state.observing = True
        first = spawn(first_name, lambda: service.set_configured_concurrency(**first_change), errors)
        second = None
        try:
            assert entered.wait(3)
            def write_second():
                second_started.set()
                service.set_configured_concurrency(**second_change)
                second_done.set()
            second = spawn(second_name, write_second, errors)
            assert second_started.wait(3)
            assert not second_read.wait(0.05) and not second_done.is_set()
        finally:
            release.set()
            first.join(3)
            if second is not None:
                second.join(3)
        assert not first.is_alive() and second is not None and not second.is_alive() and not errors, errors
        assert second_done.is_set()
        assert state.cfg() == {**expected, 'extra': {'kept': True}}
        assert len(state.commits) == 2 and all(event[2] for event in state.commits)
        for name in [first_name, second_name]:
            steps = [event[0] for event in state.events if event[1] == name]
            assert steps == ['read', 'commit', 'cache-hard', 'cache-base']
        assert service._inflight_cache['value'] is None and service._base_cache['value'] is None
        all_results.append({'first': first_change, 'second': second_change, 'persisted': state.cfg(),
                            'events': list(state.events), 'blocked_second_before_release': True})
        state.observing = False
        monkeypatch.setattr(service, '_concurrency_setting', original_read)
    record('R14', {'interleavings': all_results})

def test_r15_old_reader_cannot_republish_after_setter(state, monkeypatch):
    original_read = service._read_setting
    results = []
    for label, reader, cache_name, old_value, expected in [
        ('hard', service.configured_inflight, '_inflight_cache', 5, 9),
        ('base', service.configured_base_inflight, '_base_cache', 3, 7)]:
        state.seed({'account_inflight': 5, 'base_inflight': 3})
        entered, release, setter_started, setter_done = [threading.Event() for _ in range(4)]
        errors, values = [], []
        reader_name = 'old-reader-' + label
        def observed_read(session, key):
            value = original_read(session, key)
            if threading.current_thread().name == reader_name:
                assert service._CONCURRENCY_LOCK._is_owned()
                entered.set()
                assert release.wait(3), 'old reader release timeout'
            return value
        monkeypatch.setattr(service, '_read_setting', observed_read)
        old_reader = spawn(reader_name, lambda: values.append(reader()), errors)
        setter = None
        try:
            assert entered.wait(3)
            def write_new():
                setter_started.set()
                service.set_configured_concurrency(account_inflight=9, base_inflight=7)
                setter_done.set()
            setter = spawn('setter-' + label, write_new, errors)
            assert setter_started.wait(3) and not setter_done.wait(0.05)
        finally:
            release.set()
            old_reader.join(3)
            if setter is not None:
                setter.join(3)
        assert not errors and not old_reader.is_alive() and setter is not None and not setter.is_alive(), errors
        assert values == [old_value] and setter_done.is_set()
        assert getattr(service, cache_name)['value'] is None
        assert service._inflight_cache['value'] is None and service._base_cache['value'] is None
        assert reader() == expected
        assert service.account_inflight_limit() == 9 and service.base_inflight() == 7
        results.append({'reader': label, 'old_result': values, 'new_result': expected,
                        'setter_waited_for_old_reader': True, 'both_caches_invalid_after_setter': True})
        monkeypatch.setattr(service, '_read_setting', original_read)
    record('R15', {'interleavings': results})

def test_r16_read_json_and_commit_failures(state):
    results = []
    for failure in ['read-failure', 'malformed-json', 'nonobject-json', 'commit-failure']:
        cfg = '{invalid' if failure == 'malformed-json' else ('[]' if failure == 'nonobject-json' else
              {'account_inflight': 8, 'base_inflight': 3, 'extra': {'kept': True}})
        state.seed(cfg)
        service._inflight_cache.update(value=8, at=123.0)
        service._base_cache.update(value=3, at=123.0)
        caches = (dict(service._inflight_cache), dict(service._base_cache))
        before = state.snapshot()
        class FailedSession(state.SessionClass):
            def query(self, *entities, **kwargs):
                if failure == 'read-failure' and entities and entities[0] is SystemSetting:
                    raise RuntimeError('synthetic settings read failure')
                return super().query(*entities, **kwargs)
            def commit(self):
                if failure == 'commit-failure':
                    raise RuntimeError('synthetic settings commit failure')
                return super().commit()
        if failure in {'read-failure', 'commit-failure'}:
            state.install(sessionmaker(bind=state.engine, class_=FailedSession, expire_on_commit=False))
        try:
            response = state.http(body={'base_inflight': 6, 'account_inflight': 12})
        finally:
            state.install(state.factory)
        assert response.status_code == 500
        assert state.snapshot() == before and state.commits == []
        assert (dict(service._inflight_cache), dict(service._base_cache)) == caches
        results.append({'failure': failure, 'http_status': response.status_code, 'stored_unchanged': True,
                        'no_new_cache_published': True})
    record('R16', {'variants': results})

def test_r17_env_receipt_matches_native_schedulers(state, monkeypatch):
    variants = [('none', {}), ('hard', {ENV[0]: '12'}), ('base', {ENV[1]: '8'}),
                ('max', {ENV[2]: '6'}), ('combined', {ENV[0]: '15', ENV[1]: '11', ENV[2]: '13'}),
                ('empty', dict.fromkeys(ENV, '  ')), ('invalid', dict.fromkeys(ENV, 'invalid')),
                ('zero', dict.fromkeys(ENV, '0')), ('negative', dict.fromkeys(ENV, '-3'))]
    expected_env = {None: (False, False, None), '  ': (False, False, None),
                    'invalid': (True, False, None), '0': (True, True, 1), '-3': (True, True, 1),
                    '12': (True, True, 12), '8': (True, True, 8), '6': (True, True, 6),
                    '15': (True, True, 15), '11': (True, True, 11), '13': (True, True, 13)}
    results = []
    for label, environment in variants:
        for name in ENV:
            monkeypatch.delenv(name, raising=False)
        for name, value in environment.items():
            monkeypatch.setenv(name, value)
        state.seed({'account_inflight': 9, 'base_inflight': 6})
        response = state.http('GET')
        assert response.status_code == 200
        receipt = response.json()
        assert receipt['persisted'] == receipt['configured'] == {'account_inflight': 9, 'base_inflight': 6}
        actual = {'account': service.account_inflight_limit(), 'base': service.base_inflight(),
                  'max': service.max_inflight()}
        assert receipt['account_effective'] == actual['account']
        assert receipt['base_effective'] == actual['base'] and receipt['max_inflight'] == actual['max']
        for field, name, flag in [('account_inflight', ENV[0], 'env_override'),
                                  ('base_inflight', ENV[1], 'base_env_override'),
                                  ('max_inflight', ENV[2], 'max_env_override')]:
            present, valid, value = expected_env[environment.get(name)]
            assert receipt['env'][field] == {'name': name, 'present': present, 'valid': valid, 'value': value}
            assert receipt[flag] is valid
        results.append({'environment_case': label, 'receipt': receipt, 'native_scheduler': actual})
    record('R17', {'variant_count': len(variants), 'variants': results})

def test_r18_account_effective_is_native_hard_cap(state, monkeypatch):
    state.seed({'account_inflight': 4, 'base_inflight': 3}, overrides=(20, 8, 0, None))
    for name, value in zip(ENV, ['6', '7', '12']):
        monkeypatch.setenv(name, value)
    response = state.http('GET')
    assert response.status_code == 200 and response.json()['accounts'] == 4
    with state.factory() as session:
        accounts = service.list_accounts(session)
        actual = {row.id: service.hard_cap(row) for row in accounts}
        assert actual == {1: 12, 2: 8, 3: 6, 4: 6}
        assert all(service.effective_inflight(row) == actual[row.id] for row in accounts)
    overrides = response.json()['overrides']
    assert {row['id'] for row in overrides} == {1, 2, 3}
    assert all(row['effective'] == actual[row['id']] for row in overrides)
    record('R18', {'native_hard_caps': actual, 'receipt': response.json()})

def test_r19_env_save_distinguishes_persisted_and_effective(state, monkeypatch):
    for name, value in zip(ENV, ['12', '8', '9']):
        monkeypatch.setenv(name, value)
    before = state.snapshot()['overrides']
    response = state.http(body={'base_inflight': 5})
    assert response.status_code == 200
    put = response.json()
    get_response = state.http('GET')
    assert get_response.status_code == 200
    get = get_response.json()
    assert put['persisted'] == put['configured'] == {'account_inflight': 8, 'base_inflight': 5}
    assert put['account_effective'] == service.account_inflight_limit() == 9
    assert put['base_effective'] == service.base_inflight() == 8
    assert put['max_inflight'] == service.max_inflight() == 9
    for key in ['configured', 'persisted', 'account_effective', 'base_effective', 'max_inflight', 'env',
                'env_override', 'base_env_override', 'max_env_override', 'account_inflight', 'base_inflight', 'note']:
        assert put[key] == get[key]
    assert state.cfg() == {'account_inflight': 8, 'base_inflight': 5, 'extra': {'kept': True}}
    assert state.snapshot()['overrides'] == before
    assert set(state.payloads[0]['body']) == {'base_inflight'}
    assert 'extra' not in put['persisted'] and 'extra' not in put['configured']
    record('R19', {'put': put, 'get': get, 'submitted_keys': ['base_inflight'], 'overrides_preserved': True})

def test_r20_legacy_public_helper_native_compatibility(state):
    candidates = [('above-http-range', 75), ('zero', 0), ('negative', -4), ('numeric-string', '7'),
                  ('fraction', 4.8), ('true', True), ('false', False), ('bytes', b'7'),
                  ('invalid-string', 'invalid'), ('null', None), ('nan', float('nan')), ('infinity', float('inf'))]
    def execute(function, value):
        state.seed({'account_inflight': 8, 'base_inflight': 3, 'extra': {'kept': True}})
        try:
            returned = function(value)
            result = {'accepted': True, 'returned': returned}
        except Exception as error:
            result = {'accepted': False, 'exception': type(error).__name__}
        result['stored'] = state.cfg()
        return result
    results = []
    for label, value in candidates:
        old = execute(legacy_setter, value)
        new = execute(service.set_configured_inflight, value)
        assert old == new
        assert new['stored']['base_inflight'] == 3 and new['stored']['extra'] == {'kept': True}
        if new['accepted']:
            assert service._inflight_cache['value'] is None and service._base_cache['value'] is None
            assert len(state.commits) == 1 and state.commits[0][2] is True
        else:
            assert state.commits == []
        if label == 'above-http-range':
            assert new['returned'] == new['stored']['account_inflight'] == 75
        results.append({'input': label, 'old': old, 'new': new})
    record('R20', {'comparisons': results, 'candidate_count': len(candidates),
                   'legacy_boundary': 'complete legacy definitions; new helper native module'})

def test_r21_current_ui_payload_and_explicit_full_action(state):
    assert ui_binding['payload_keys'] == {'hard_full': ['account_inflight', 'apply_to_all'], 'soft_only': ['base_inflight']}
    assert "body: { account_inflight: value, apply_to_all: true }" in ui_binding['hard_fragment']
    assert 'base_inflight' not in ui_binding['hard_fragment']
    assert "body: { base_inflight: value }" in ui_binding['soft_fragment']
    assert 'account_inflight' not in ui_binding['soft_fragment'] and 'apply_to_all' not in ui_binding['soft_fragment']
    assert "await concurrency.edit('account_inflight')" in ui_binding['page_hard_fragment']
    assert "await concurrency.edit('base_inflight')" in ui_binding['page_soft_fragment']
    before = state.snapshot()['overrides']
    hard_only = state.http(body={'account_inflight': 11})
    assert hard_only.status_code == 200 and hard_only.json()['applied_to_all'] is False
    assert state.snapshot()['overrides'] == before
    full = state.http(body={'account_inflight': 12, 'apply_to_all': True})
    assert full.status_code == 200 and full.json()['applied_to_all'] is True
    assert full.json()['cleared_overrides'] == 2
    state.seed({'account_inflight': 8, 'base_inflight': 3, 'extra': {'kept': True}})
    before = state.snapshot()['overrides']
    soft = state.http(body={'base_inflight': 6})
    assert soft.status_code == 200 and soft.json()['applied_to_all'] is False
    assert state.cfg()['account_inflight'] == 8 and state.snapshot()['overrides'] == before
    assert set(state.payloads[-1]['body']) == {'base_inflight'}
    record('R21', {'static_ui_source': ui_binding['source'], 'ui_source_sha256': ui_binding['source_sha256'],
                   'page_source_sha256': ui_binding['page_source_sha256'],
                   'ui_payload_keys': ui_binding['payload_keys'], 'hard_only_receipt': hard_only.json(),
                   'explicit_full_receipt': full.json(), 'soft_receipt': soft.json(), 'ui_executed': False})
