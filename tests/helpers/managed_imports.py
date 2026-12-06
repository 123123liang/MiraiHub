"""Import complete managed-control modules with inert package initialization.

The lifecycle, control, and worker implementations remain native. Only package
initialization and configuration loading are outside these finite unit tests.
The prior admin module namespace is restored before the test methods run.
"""
from contextlib import contextmanager
import os
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]


@contextmanager
def managed_imports():
    saved = {name: module for name, module in sys.modules.items()
             if name == 'admin' or name.startswith('admin.')}
    for name in saved:
        sys.modules.pop(name, None)
    package = ModuleType('admin')
    package.__path__ = [str(ROOT / 'admin')]
    config = ModuleType('admin.config')
    config.settings = SimpleNamespace()
    package.config = config
    sys.modules.update({'admin': package, 'admin.config': config})
    try:
        with mock.patch.dict(os.environ, {'APP_ENV': 'dev'}):
            yield
    finally:
        for name in tuple(sys.modules):
            if name == 'admin' or name.startswith('admin.'):
                sys.modules.pop(name, None)
        sys.modules.update(saved)
