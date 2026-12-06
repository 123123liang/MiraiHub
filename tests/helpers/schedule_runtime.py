"""Compile only source-owned narrow functions into process-private modules.

No application module, settings file, ORM, account store, or server is imported.
The unmodified calendar dependency is pure code; lifecycle and startup workers
use their actual selected source definitions with process-private state.
"""
import ast
import asyncio
import copy
from datetime import datetime, timedelta
import importlib.util
import json
import logging
import os
from pathlib import Path
import secrets
import sys
import threading
import time
from types import ModuleType, SimpleNamespace
from typing import Any, Callable, NamedTuple


def install(tree):
    tree = Path(tree).resolve()

    def module(name, **values):
        value = ModuleType(name)
        value.__dict__.update(values)
        value.__synthetic_schedule_test__ = True
        value.__path__ = []
        sys.modules[name] = value
        if '.' in name:
            parent, child = name.rsplit('.', 1)
            setattr(sys.modules[parent], child, value)
        return value

    for name in ('admin', 'admin.routers', 'admin.platform',
                 'admin.platform.xingchi', 'admin.platform.xingchi.services'):
        module(name)
    settings = SimpleNamespace(KEEPALIVE_HOURS=[22])
    module('admin.config', settings=settings)
    module('admin.pool', POOL=SimpleNamespace(waf=SimpleNamespace(
        active=lambda: False, remaining=lambda: 0)))
    model = type('Schedule', (), {'id': 0})
    module('admin.models', Schedule=model, SystemSetting=type('SystemSetting', (), {}))

    def selected(target, relative, names, *, required=True, **values):
        path = tree / relative
        source = path.read_text(encoding='utf-8-sig')
        parsed = ast.parse(source, filename=str(path))
        nodes = []
        found = []
        for original in parsed.body:
            defined = getattr(original, 'name', None)
            if isinstance(original, ast.Assign):
                defined = next((t.id for t in original.targets
                                if isinstance(t, ast.Name) and t.id in names), None)
            elif isinstance(original, ast.AnnAssign) and isinstance(original.target, ast.Name):
                defined = original.target.id
            if defined not in names:
                continue
            node = copy.deepcopy(original)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                node.decorator_list = []
            nodes.append(node)
            found.append(defined)
        if required:
            assert set(found) == set(names), (relative, set(names) - set(found))
        target.__dict__.update(values)
        target.__file__ = str(path)
        body = [ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0)] + nodes
        exec(compile(ast.fix_missing_locations(ast.Module(body=body, type_ignores=[])),
                     str(path), 'exec'), target.__dict__)
        return target

    timing_path = tree / 'admin/schedule_timing.py'
    spec = importlib.util.spec_from_file_location('admin.schedule_timing', timing_path)
    timing = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = timing
    setattr(sys.modules['admin'], 'schedule_timing', timing)
    spec.loader.exec_module(timing)

    lifecycle = selected(module('admin.lifecycle'), 'admin/lifecycle.py', {
        'PHASE_STARTING', 'PHASE_READY', 'PHASE_DRAINING', 'PHASE_STOPPING',
        'PHASE_STOPPED', 'PHASE_FAILED', 'PHASES', 'RESUMABLE_ACTION', 'LEASE_KINDS',
        '_FINAL_PHASES', 'INSTANCE_ENV', 'LifecycleConflict', 'Lease',
        '_new_instance_id', '_adopted_instance_id', 'Lifecycle'},
        asyncio=asyncio, os=os, secrets=secrets, threading=threading, time=time,
        Any=Any, Callable=Callable, NamedTuple=NamedTuple,
        logger=logging.getLogger('synthetic.lifecycle'))
    state = lifecycle.Lifecycle()
    lifecycle.get_lifecycle = lambda: state
    scheduler = selected(module('admin.scheduler'), 'admin/scheduler.py', {
        '_next_task_run_at', '_run_one_body', '_tz_offset', '_next_keepalive_at',
        '_short_error', '_dump_result', '_slim_detail', '_RESULT_LIMIT', '_DETAIL_FIELDS'},
        required=True, datetime=datetime, timedelta=timedelta, json=json, settings=settings,
        Schedule=model, timing_of=timing.timing_of, next_run_at=timing.next_run_at,
        run_task=lambda *_: {}, _logger=logging.getLogger('synthetic.scheduler'))
    router = selected(module('admin.routers.schedules'), 'admin/routers/schedules.py',
        {'run_now'}, datetime=datetime, timedelta=timedelta, Depends=lambda *_: None,
        require_admin=lambda: True, get_db=lambda: None, Schedule=model,
        Session=object, _dump_result=scheduler._dump_result, run_task=lambda *_: {},
        next_run_at=timing.next_run_at, start_growth_plan=lambda *_: {})
    if hasattr(scheduler, '_next_task_run_at'):
        router._next_task_run_at = scheduler._next_task_run_at

    rewards = selected(module('admin.platform.xingchi.services.rewards'),
        'admin/platform/xingchi/services/rewards.py', {'_STARTUP_LOCK', '_STARTUP_STATE',
        'STARTUP_DELAY_SECONDS', 'STARTUP_DEDUPE_SECONDS', 'start_startup_catchup',
        'stop_startup_catchup'}, threading=threading, time=time,
        logger=logging.getLogger('synthetic.rewards'), run_all=lambda *_: {},
        task_summary=lambda result: result)

    def reset_runtime_state():
        rewards.stop_startup_catchup(1.0)
        with rewards._STARTUP_LOCK:
            rewards._STARTUP_STATE.update(at=0.0, cancel=None, thread=None)
    rewards._reset_runtime_state = reset_runtime_state

    async def noop():
        pass
    server = selected(module('admin.server'), 'admin/server.py', {'graceful_shutdown'},
        get_lifecycle=lifecycle.get_lifecycle, _DEGRADED_PROBE=None,
        _shutdown_drain_timeout=lambda: 3.0, _flush_ip_activity=noop,
        _stop_upstream_connections=noop, _stop_loop_watch=noop,
        logger=logging.getLogger('synthetic.server'))
    platform_gateway = selected(module('admin.platform.xingchi.platform_gateway'),
        'admin/platform/xingchi/platform_gateway.py', {'SECRET_FIELDS', 'redact', '_run_rewards_all'})
    selected(rewards, 'admin/platform/xingchi/services/rewards.py',
        {'SCHEDULE_BUDGET_SECONDS', '_int', 'task_summary'}, pg=platform_gateway)
    return rewards
