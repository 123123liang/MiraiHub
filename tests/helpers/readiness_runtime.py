"""Finite readiness fixture using complete definitions from this checkout.

The application is not cold-imported. ORM models and Lifecycle are native;
the selected server definitions retain their complete bodies. Configuration,
background services, and application initialization are explicit inert boundaries.
Schema tests create and dispose only their own temporary SQLite databases.
"""
import ast
from contextlib import contextmanager
import importlib
import logging
import os
from pathlib import Path
import sys
import threading
import time
from types import ModuleType, SimpleNamespace
from unittest import mock

from fastapi.responses import JSONResponse
from sqlalchemy.orm import declarative_base

ROOT = Path(__file__).resolve().parents[2]


def _unconfigured(*args, **kwargs):
    raise AssertionError('Unconfigured application boundary must not run')


@contextmanager
def readiness_runtime():
    saved = {name: module for name, module in sys.modules.items()
             if name == 'admin' or name.startswith('admin.')}
    for name in saved:
        sys.modules.pop(name, None)

    def module(name, **values):
        value = ModuleType(name)
        value.__dict__.update(values)
        sys.modules[name] = value
        parent, _, leaf = name.rpartition('.')
        if parent in sys.modules:
            setattr(sys.modules[parent], leaf, value)
        return value

    try:
        with mock.patch.dict(os.environ, {'APP_ENV': 'dev'}):
            module('admin', __path__=[str(ROOT / 'admin')])
            module('admin.platform', __path__=[str(ROOT / 'admin/platform')])
            module('admin.config', settings=SimpleNamespace())
            module('admin.db', Base=declarative_base(), engine=None,
                   SessionLocal=_unconfigured, get_db=_unconfigured)
            lifecycle = importlib.import_module('admin.lifecycle')
            models = importlib.import_module('admin.models')
            module('admin.pool', POOL=SimpleNamespace(configure=_unconfigured))
            module('admin.rollup', start_backfill_thread=_unconfigured)
            module('admin.wb_login', start_gc_thread=_unconfigured)
            module('admin.platform.install_paths', warmup=_unconfigured)
            module('admin.platform.marvis', check_egress=_unconfigured)
            server = module('admin.server')
            server.__dict__.update(
                JSONResponse=JSONResponse, os=os, threading=threading, time=time,
                logger=logging.getLogger('tests.readiness'),
                get_lifecycle=lifecycle.get_lifecycle, SystemSetting=models.SystemSetting,
                settings=SimpleNamespace(ADMIN_USERNAME='', ADMIN_PASSWORD='',
                    SESSION_SINGLE=False, SESSION_BIND_DEVICE=False, CSRF_ENABLED=False,
                    MAX_IN_FLIGHT=0, STICKY_ENABLED=False, STICKY_TTL_SECONDS=0,
                    STICKY_GC_SECONDS=0, MAX_ROTATE=0),
                env_guard=SimpleNamespace(APP_ENV='dev', IS_PROD=False,
                    fs_ops_allowed=lambda: False), keys=SimpleNamespace(),
                SessionLocal=_unconfigured, wait_database_ready=_unconfigured,
                init_db=_unconfigured, _init_after_database_ready=_unconfigured,
                _log_client_version=_unconfigured)
            names = {'app_ready', 'READY_REQUIRED_TABLES', 'READINESS_PROBE_TIMEOUT',
                     'READINESS_PROBE_INTERVAL', '_env_float', '_required_tables_present',
                     '_database_probe', '_probe_with_timeout', 'ReadinessProbe',
                     '_DEGRADED_PROBE', 'start_degraded_readiness_probe',
                     '_publish_readiness', '_startup'}
            source = ROOT / 'admin/server.py'
            nodes, found = [], set()
            for node in ast.parse(source.read_bytes(), filename=str(source)).body:
                name = getattr(node, 'name', None)
                if isinstance(node, ast.Assign):
                    name = next((target.id for target in node.targets
                                 if isinstance(target, ast.Name) and target.id in names), None)
                if name not in names:
                    continue
                found.add(name)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    node.decorator_list = []
                nodes.append(node)
            if found != names:
                raise AssertionError('Missing native readiness definitions')
            exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), 'exec'),
                 server.__dict__)
            yield server, lifecycle.Lifecycle
    finally:
        for name in tuple(sys.modules):
            if name == 'admin' or name.startswith('admin.'):
                sys.modules.pop(name, None)
        sys.modules.update(saved)
