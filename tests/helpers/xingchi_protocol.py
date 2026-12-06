"""Load complete native protocol modules with inert external interfaces.

This fixture is specific to the gateway protocol tests. It neither initializes
the application nor reads deployment configuration or account storage.
"""
from pathlib import Path
import importlib
import sys
import threading
from types import ModuleType
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]

def denied(*args, **kwargs):
    raise AssertionError('unconfigured synthetic protocol boundary')

def load_gateway():
    previous = {name: module for name, module in sys.modules.items()
                if name == 'admin' or name.startswith('admin.')}
    for name in previous:
        sys.modules.pop(name, None)
    try:
        for name, relative in (('admin', 'admin'), ('admin.platform', 'admin/platform'),
                               ('admin.platform.xingchi', 'admin/platform/xingchi'),
                               ('admin.platform.xingchi.core', 'admin/platform/xingchi/core'),
                               ('admin.platform.xingchi.services', 'admin/platform/xingchi/services')):
            package = ModuleType(name)
            package.__path__ = [str(ROOT / relative)]
            sys.modules[name] = package
        for name in ('admin.db', 'admin.platform.shared', 'admin.platform.xingchi.core.client',
                     'admin.platform.xingchi.services.accounts', 'admin.request_metrics'):
            sys.modules[name] = ModuleType(name)
        sys.modules['admin.db'].SessionLocal = denied
        client = sys.modules['admin.platform.xingchi.core.client']
        class UpstreamError(RuntimeError):
            def __init__(self, status, body):
                self.status, self.body = status, body
        client.UpstreamError, client.open_stream = UpstreamError, denied
        accounts = sys.modules['admin.platform.xingchi.services.accounts']
        accounts.PLATFORM = 'xingchi'
        for name in ('pick', 'hold', 'release', 'mark_used', 'sticky_set', 'sticky_commit',
                     'cooldown', 'export_record', 'inflight_of', 'account_inflight_limit'):
            setattr(accounts, name, denied)
        # Forward protocol tests use a synthetic account boundary. Actual
        # affinity/CAS behavior is exercised with native account services.
        accounts.sticky_commit = lambda *args, **kwargs: False
        # Synthetic account I/O remains explicit here; native balance/locking
        # behavior is covered by the temporary-database lease integration tests.
        accounts.account_lock = lambda _account_id: threading.RLock()
        accounts.revalidate_selection = lambda _db, account: account
        accounts.hard_cap = lambda _account: 10
        accounts.account_identity_of = lambda _account_id: 0
        native_start = threading.Thread.start
        suppressed = []
        def start(thread, *args, **kwargs):
            target = getattr(thread, '_target', None)
            owner = getattr(target, '__self__', None)
            module = sys.modules.get('admin.platform.xingchi.observe')
            if (type(thread) is threading.Thread and thread.name == 'xingchi-observe-writer'
                    and thread.daemon and type(owner) is getattr(module, '_MetadataWriter', None)
                    and getattr(target, '__func__', None) is type(owner).__dict__.get('_run')
                    and getattr(owner, 'thread', None) is thread):
                suppressed.append(thread)
                return None
            return native_start(thread, *args, **kwargs)
        with patch.object(threading.Thread, 'start', start):
            gateway = importlib.import_module('admin.platform.xingchi.gateway')
        assert len(suppressed) == 1 and not suppressed[0].is_alive()
        return gateway
    finally:
        for name in tuple(sys.modules):
            if name == 'admin' or name.startswith('admin.'):
                sys.modules.pop(name, None)
        sys.modules.update(previous)

gateway = load_gateway()
compaction = gateway.compaction
observation = gateway.observe
