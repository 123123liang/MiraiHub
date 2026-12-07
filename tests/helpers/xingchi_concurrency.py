"""Temporary boundaries for the native concurrency settings routes.

Only package initialization and unrelated external I/O are replaced. The model,
account service and account routes always come from this repository.
"""
from contextlib import contextmanager
import importlib
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

from sqlalchemy.orm import declarative_base

ROOT = Path(__file__).resolve().parents[2]


def unconfigured(*args, **kwargs):
    raise AssertionError('unconfigured unrelated I/O boundary')


@contextmanager
def settings_runtime(monkeypatch):
    """Keep complete product modules separate from application startup."""
    previous = {name: module for name, module in sys.modules.items()
                if name == 'admin' or name.startswith('admin.')}
    with monkeypatch.context() as patch:
        for name in previous:
            patch.delitem(sys.modules, name)

        def module(name, **attributes):
            value = ModuleType(name)
            value.__dict__.update(attributes)
            patch.setitem(sys.modules, name, value)
            if '.' in name:
                parent, leaf = name.rsplit('.', 1)
                patch.setattr(sys.modules[parent], leaf, value, raising=False)
            return value

        for name, relative in [
            ('admin', 'admin'),
            ('admin.platform', 'admin/platform'),
            ('admin.platform.xingchi', 'admin/platform/xingchi'),
            ('admin.platform.xingchi.services', 'admin/platform/xingchi/services'),
            ('admin.platform.xingchi.routers', 'admin/platform/xingchi/routers'),
        ]:
            module(name).__path__ = [str(ROOT / relative)]

        db = module('admin.db', Base=declarative_base(), SessionLocal=unconfigured)
        security = module('admin.security', require_admin=unconfigured)
        module('admin.jobrunner', RUNNER=unconfigured)

        def unrelated(name, **attributes):
            value = module(name, **attributes)
            def missing(key):
                if key.startswith('__'):
                    raise AttributeError(key)
                return unconfigured
            value.__getattr__ = missing

        unrelated('admin.platform.xingchi.platform_gateway')
        for leaf in ('browser', 'login_capture', 'open_site'):
            unrelated('admin.platform.xingchi.services.' + leaf)
        unrelated('admin.platform.xingchi.services.rewards',
                  MAX_DRAWS_PER_RUN=20, MAX_BOXES_PER_RUN=20)
        try:
            models = importlib.import_module('admin.models')
            service = importlib.import_module('admin.platform.xingchi.services.accounts')
            routes = importlib.import_module('admin.platform.xingchi.routers.accounts')
            for native in (models, service, routes):
                assert Path(native.__file__).resolve().is_relative_to(ROOT / 'admin')
            yield SimpleNamespace(db=db, models=models, service=service, routes=routes,
                                  require_admin=security.require_admin)
        finally:
            for name in tuple(sys.modules):
                if name == 'admin' or name.startswith('admin.'):
                    sys.modules.pop(name, None)
    for name in tuple(sys.modules):
        if (name == 'admin' or name.startswith('admin.')) and name not in previous:
            sys.modules.pop(name, None)
    sys.modules.update(previous)
