"""Native cleanup integration with affinity and serialized credential updates."""
from __future__ import annotations

import asyncio
import importlib
import threading

import pytest

from tests import test_xingchi_lease_integration as lease
from tests.test_xingchi_lease_integration import h, native_lease_modules


@pytest.mark.parametrize('mode', ['disable', 'delete'])
@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('bound', [False, True])
def test_cleanup_invalidates_late_terminal(h, mode, stream, bound):
    xa = lease.xa
    h.reset_pool([{}, {}])
    sid = 'cleanup-terminal'
    affinity = h.affinity(sid)
    if bound:
        xa.sticky_set(affinity, 1)
    generation = xa._STICKY_INVALIDATION_GENERATION

    async def check():
        source = lease.Source(lease.wire(lease.event()), block_read=not stream)
        if stream:
            response = await h.forward(source, stream=True, sid=sid)
        else:
            response_task = asyncio.create_task(h.forward(source, sid=sid))
            await lease.wait_until(source.read_entered.is_set)
        with h.Session() as db:
            cleanup = xa.cleanup_inactive_accounts(db, [1], mode=mode)
        cleaned = h.account(1)
        assert cleaned is None if mode == 'delete' else cleaned.status == 'disabled'
        assert cleanup['deleted' if mode == 'delete' else 'disabled'] == 1
        assert xa._STICKY_INVALIDATION_GENERATION > generation
        assert xa.sticky_get(affinity) is None
        if stream:
            await lease.consume(response)
        else:
            source.read_continue.set()
            response = await response_task
        assert response.status_code == 200
        assert xa.sticky_get(affinity) is None
        next_response = await h.forward(lease.Source(lease.wire(lease.event())), sid=sid)
        assert next_response.status_code == 200
        assert next_response.headers['X-Xingchi-Account'] == '2'
        assert xa.sticky_get(affinity) == 2

    h.run(check())


def test_cleanup_waits_for_rotation_and_preserves_fresh_credentials(h):
    xa = lease.xa
    rewards = importlib.import_module('admin.platform.xingchi.services.rewards')
    h.reset_pool([dict(auth=dict(refresh_token='synthetic-refresh-initial',
                                access_token='synthetic-access-initial', balance=10))])
    with h.Session() as db:
        probe = xa.probe_usability(db)
    assert probe['no_key_ids'] == [1] and probe['inactive_ids'] == []
    selected = h.account()
    loaded = threading.Event()
    proceed = threading.Event()
    lock_requested = threading.Event()
    completed = threading.Event()
    failures = []
    native_lock = xa.account_lock
    native_load = xa._load
    target_lock = native_lock(1)

    def observed_lock(account_id):
        if threading.current_thread().name == 'cleanup-integration':
            lock_requested.set()
        return native_lock(account_id)

    h.mp.setattr(xa, 'account_lock', observed_lock)
    h.mp.setattr(rewards._RewardClient, '_refresh_call',
                lambda self, token: (200, dict(code=0, data=dict(
                    refresh_token='synthetic-refresh-next', access_token='synthetic-access-next'))))

    def cleanup():
        try:
            with h.Session() as db:
                stale = xa.list_accounts(db)[0]
                assert native_load(stale)['refresh_token'] == 'synthetic-refresh-initial'
                loaded.set()
                assert proceed.wait(5), 'cleanup barrier timed out'
                xa.cleanup_inactive_accounts(db, probe['no_key_ids'], mode='disable')
        except BaseException as exc:
            failures.append(type(exc).__name__ + ': ' + str(exc))
        finally:
            completed.set()

    thread = threading.Thread(target=cleanup, name='cleanup-integration', daemon=True)
    thread.start()
    try:
        assert loaded.wait(5), 'initial read timed out'
        with target_lock:
            proceed.set()
            assert lock_requested.wait(5), 'account lock was not requested'
            with h.Session() as db:
                client = rewards._RewardClient(db, selected)
                assert client.refresh_access()
            durable = native_load(h.account())
            assert durable['refresh_token'] == 'synthetic-refresh-next'
            assert durable['access_token'] == 'synthetic-access-next'
            assert 'token_updated_at' in durable
            assert not completed.is_set()
        thread.join(5)
        assert not thread.is_alive()
        assert completed.is_set() and failures == []
        after = h.account()
        info = native_load(after)
        assert after.status == 'disabled' and info['site_status'] == 'banned'
        assert info['refresh_token'] == 'synthetic-refresh-next'
        assert info['access_token'] == 'synthetic-access-next'
        assert info['token_updated_at'] == durable['token_updated_at']
    finally:
        proceed.set()
        thread.join(5)
