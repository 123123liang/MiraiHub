"""HTTP error projection through complete gateways and temporary account leases."""
import asyncio
import json

import pytest

from tests.helpers.xingchi_protocol import gateway as protocol
from tests import test_xingchi_lease_integration as lease
from tests.test_xingchi_lease_integration import h, native_lease_modules


FALLBACK = dict(message='upstream error', type='api_error', code='upstream_error')
ERROR = dict(message='synthetic failure', type='invalid_request_error', code=0, param=None)


@pytest.mark.parametrize('field,value', [
    ('code', False), ('code', 1.5), ('code', None), ('type', 1),
    ('message', []), ('message', '\ud800'), ('param', 7),
])
def test_protocol_projection_rejects_invalid_field_types(field, value):
    raw, expected = dict(ERROR), dict(ERROR)
    raw[field] = value
    if field == 'param':
        expected.pop(field)
    else:
        expected[field] = FALLBACK[field]
    assert protocol._http_upstream_error(json.dumps({'error': raw})) == expected


@pytest.mark.parametrize('exit', ['models', 'responses', 'chat'])
@pytest.mark.parametrize('status', [400, 404, 422, 500, 502, 504, 200])
@pytest.mark.parametrize('wrapped', [False, True])
def test_http_fields_and_status_survive_both_exits(h, exit, status, wrapped):
    value = dict(ERROR, secret='synthetic-secret', native_extra={'token': 'synthetic-secret'})
    body = json.dumps(dict(error=value, secret='synthetic-secret') if wrapped else value)

    def fail(*args, **kwargs):
        assert lease.xa.inflight_snapshot()['counts'] == {'1': 1}
        raise lease.gw.client.UpstreamError(status, body)

    h.transport = fail
    h.mp.setattr(lease.gw.client, 'list_models', fail)

    async def check():
        response = (await lease.gw._models_response(h.key) if exit == 'models'
                    else await h.forward(mode=exit))
        assert response.status_code == (status if status >= 400 else 502)
        assert json.loads(response.body) == {'error': ERROR}
        assert lease.xa.inflight_snapshot()['counts'] == {}
        assert not h.bill_calls

    h.run(check())


@pytest.mark.parametrize('exit', ['models', 'responses'])
@pytest.mark.parametrize('body', [
    '', 'plain synthetic-secret', '<html>synthetic-secret</html>', '{broken',
    '[]', 'null', 'true', '123', '{"code":NaN,"message":"synthetic-secret"}',
    json.dumps({'error': ['synthetic-secret']}),
    json.dumps({'error': {'code': False, 'type': [], 'message': {'secret': 'synthetic-secret'},
                          'param': {'token': 'synthetic-secret'}}}),
    json.dumps({'error': ERROR, 'padding': 'x' * 20000}),
    json.dumps({'error': ERROR, 'nested': json.loads('[' * 40 + '0' + ']' * 40)}),
    '[' * 2000 + '0' + ']' * 2000,
    json.dumps({'secret': 'synthetic-secret', 'native': {'message': 'synthetic-secret'}}),
])
def test_untrusted_http_bodies_have_bounded_fallback(h, exit, body):
    def fail(*args, **kwargs):
        raise lease.gw.client.UpstreamError(502, body)

    h.transport = fail
    h.mp.setattr(lease.gw.client, 'list_models', fail)

    async def check():
        response = (await lease.gw._models_response(h.key) if exit == 'models'
                    else await h.forward())
        assert response.status_code == 502
        assert json.loads(response.body) == {'error': FALLBACK}
        assert len(response.body) < 200
        assert lease.xa.inflight_snapshot()['counts'] == {}

    h.run(check())


@pytest.mark.parametrize('exit', ['models', 'responses'])
def test_full_json_is_parsed_before_field_projection(h, exit):
    error = dict(ERROR, code='native_code', param='input', message='detail ' * 100)
    body = json.dumps({'padding': 'x' * 1000, 'error': error})

    def fail(*args, **kwargs):
        raise lease.gw.client.UpstreamError(422, body)

    h.transport = fail
    h.mp.setattr(lease.gw.client, 'list_models', fail)

    async def check():
        response = (await lease.gw._models_response(h.key) if exit == 'models'
                    else await h.forward())
        assert json.loads(response.body) == {'error': error}

    h.run(check())


def test_structured_503_keeps_existing_budget_and_fields(h):
    delays = []

    async def sleep(delay):
        assert lease.xa.inflight_snapshot()['counts'] == {}
        delays.append(delay)

    h.mp.setattr(lease.gw, 'asyncio', type('Runtime', (), dict(vars(asyncio), sleep=staticmethod(sleep))))

    def fail(*args, **kwargs):
        raise lease.gw.client.UpstreamError(503, json.dumps({'error': ERROR}))

    h.transport = fail

    async def check():
        response = await h.forward()
        assert response.status_code == 503 and json.loads(response.body) == {'error': ERROR}
        assert len(h.opens) == 3 and delays == [0.25, 0.75]

    h.run(check())


def test_client_not_allowed_keeps_special_response(h):
    def fail(*args, **kwargs):
        raise lease.gw.client.UpstreamError(400, json.dumps({'error': dict(ERROR, code='client_not_allowed')}))

    h.transport = fail

    async def check():
        response = await h.forward()
        assert response.status_code == 403
        assert json.loads(response.body)['error']['code'] == 'client_not_allowed'
        assert len(h.opens) == 1

    h.run(check())


def test_switch_exhaustion_keeps_no_account_contract(h):
    def fail(*args, **kwargs):
        raise lease.gw.client.UpstreamError(401, json.dumps({'error': ERROR}))

    h.transport = fail

    async def check():
        response = await h.forward()
        assert response.status_code == 503
        assert json.loads(response.body)['error']['code'] == 'no_account'
        assert len(h.opens) == 1

    h.run(check())
