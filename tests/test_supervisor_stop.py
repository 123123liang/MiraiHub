"""Finite supervisor regressions with exact fake process handles and no product import."""
from __future__ import annotations

import ast
import math
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest


def forbidden(*_args, **_kwargs):
    raise AssertionError('unexpected side effect')


class Clock:
    def __init__(self):
        self.now = 1.0
        self.sleeps = []
        self.on_sleep = None

    def monotonic(self):
        return self.now

    def time(self):
        return self.now

    def sleep(self, delay):
        self.sleeps.append(delay)
        self.now += delay
        if len(self.sleeps) > 30:
            raise AssertionError('bounded fake clock exhausted')
        if self.on_sleep:
            self.on_sleep()


class FakePopen:
    def __init__(self, pid=101):
        self.pid = pid
        self.code = None
        self.on_poll = None
        self.polls = 0
        self.stdout = None

    def poll(self):
        self.polls += 1
        if self.on_poll:
            callback, self.on_poll = self.on_poll, None
            callback()
        return self.code

    wait = terminate = kill = forbidden


class Record:
    def __init__(self):
        self.current = None
        self.writes = []
        self.clears = []
        self.on_write = None

    def write(self, value):
        self.current = dict(value)
        self.writes.append(dict(value))
        if self.on_write:
            self.on_write(value)

    def clear(self, **identity):
        self.clears.append(dict(identity))
        if self.current is None:
            return
        keys = {'identity': 'owner_identity'}
        if all(self.current.get(keys.get(key, key)) == value
               for key, value in identity.items()):
            self.current = None


class GenerationState(Record):
    """Synthetic read/unlink storage; cleanup runs the exact production method."""
    def __init__(self, clear_definition):
        super().__init__()
        self.clear_definition = clear_definition
        self.path = SimpleNamespace(unlink=self.unlink)
        self.unlinks = 0

    def read(self):
        return dict(self.current) if self.current is not None else {}

    def clear(self, **identity):
        self.clears.append(dict(identity))
        return self.clear_definition(self, **identity)

    def unlink(self):
        if self.current is None:
            raise FileNotFoundError('synthetic absent record')
        self.current = None
        self.unlinks += 1


class ControlError(Exception):
    reason = 'synthetic'


class Unavailable(ControlError):
    pass


class Refused(ControlError):
    pass


class Worker:
    def __init__(self, process, instance):
        self.process = process
        self.instance = instance
        self.result = {'phase': 'ready', 'instance_id': instance}
        self.error = None
        self.begins = []
        self.on_status = None
        self.on_begin = None

    def status(self, **_kwargs):
        if self.on_status:
            self.on_status()
        return dict(self.result)

    def begin(self, action, operation, instance, **_kwargs):
        self.begins.append((action, operation, instance))
        if self.on_begin:
            self.on_begin()
        if self.error:
            raise self.error()
        return {'operation_id': operation}


class Harness:
    def __init__(self):
        self.clock = Clock()
        self.logs = []
        self.on_log = None
        self.prepare_hook = None
        self.launches = []
        self.workers = []
        self.registries = {}
        self.generations = {}
        self.sequence = 0
        self.pid_writes = 0
        self.pid_removes = 0
        control = SimpleNamespace(
            AUTHKEY_ENV='SYNTHETIC_CONTROL',
            prepare_control_secrets=self.prepare,
            WorkerOwner=self.worker,
            ControlUnavailable=Unavailable, ControlRefused=Refused,
            control_address=lambda _path: 'synthetic-control',
            control_family=lambda: 'synthetic',
            WorkerControlServer=forbidden,
        )
        self.namespace = {
            '__name__': 'isolated_supervisor', 'ROOT': Path('synthetic-root'),
            'PY': 'synthetic-python', 'SUPERVISOR_DIR_NAME': 'supervisor',
            'EXIT_OK': 0, 'EXIT_FAILURE': 1, 'EXIT_BUSY': 4,
            'EXIT_UNREACHABLE': 6, 'EXIT_UNMANAGED': 7, 'EXIT_REFUSED': 8,
            'PLANNED_RESTART_CODE': 75, 'CHILD_POLL_INTERVAL': 0.5,
            'time': self.clock, 'threading': threading,
            'secrets': SimpleNamespace(token_hex=self.token),
            'os': SimpleNamespace(getpid=lambda: 31, getcwd=lambda: 'synthetic-work', environ={}),
            'control': control, '_load_control': lambda: control,
            'OwnerRegistry': lambda port: self.registries.setdefault(port, Record()),
            'GenerationRecord': forbidden,
            '_deployment_dir': lambda port: Path('synthetic-runtime') / str(port),
            '_log': self.log, '_write_pidfile': self.write_pid,
            '_remove_pidfile': self.remove_pid, '_terminate_tree': forbidden,
            '_worker_command': lambda **_kwargs: ['synthetic-worker'],
            'subprocess': SimpleNamespace(Popen=forbidden),
            'open': forbidden,
            '_owner_client': forbidden, '_pid_alive': forbidden,
            '_wait_port_released': forbidden, '_phase_word': lambda value: str(value),
        }
        source = Path(__file__).resolve().parents[1] / 'main.py'
        parsed = ast.parse(source.read_text('utf-8'), filename='main.py')
        wanted = {'Supervisor', 'GenerationRecord', '_next_delay', '_stop_owner'}
        nodes = [node for node in parsed.body
                 if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in wanted]
        assert {node.name for node in nodes} == wanted
        # Execute the exact production definitions, excluding main.py's import-time mkdir.
        module = ast.Module(body=nodes, type_ignores=[])
        exec(compile(module, 'main.py', 'exec', dont_inherit=False), self.namespace)
        self.real_generation_clear = self.namespace['GenerationRecord'].clear
        self.namespace['GenerationRecord'] = self.generation_record
        self.Supervisor = self.namespace['Supervisor']
        self.real_launch = self.Supervisor._launch_child
        self.Supervisor._launch_child = lambda _owner, command, env: self.launch(command, env)

    def generation_record(self, port):
        if port not in self.generations:
            self.generations[port] = GenerationState(self.real_generation_clear)
        return self.generations[port]

    def token(self, _size):
        self.sequence += 1
        return '%016x' % self.sequence

    def log(self, message):
        self.logs.append(message)
        if self.on_log:
            self.on_log(message)

    def write_pid(self):
        self.pid_writes += 1

    def remove_pid(self):
        self.pid_removes += 1

    def prepare(self, _path, **kwargs):
        if self.prepare_hook:
            self.prepare_hook()
        return {'SYNTHETIC_CONTROL': '00', 'SYNTHETIC_INSTANCE': kwargs['instance_id']}

    def worker(self, _path, _key, *, timeout, popen):
        assert timeout == 1.5
        result = Worker(popen, 'gen-%016x' % self.sequence)
        self.workers.append(result)
        return result

    def launch(self, _command, _environment):
        process = FakePopen(101 + len(self.launches))
        self.launches.append(process)
        return process

    def owner(self, *, attached=True, port=9100):
        result = self.Supervisor(host='127.0.0.1', port=port, app_target='synthetic:app')
        if attached:
            process = FakePopen()
            result._popen = process
            result._generation = 1
            result._instance_id = 'gen-1'
            result._child_pid = process.pid
            result._owner = Worker(process, 'gen-1')
            result._gen_started = self.clock.now
            result._child_status = dict(result._owner.result)
            result.generations.current = {'instance_id': 'gen-1', 'child_pid': process.pid}
        return result


class SupervisorStopTests(unittest.TestCase):
    def accept_stop(self, owner, operation='stop-1'):
        receipt = owner._request_action('stop', operation, 'test')
        self.assertTrue(receipt['accepted'])
        self.assertFalse(receipt['duplicate'])
        return receipt

    def test_stop_survives_elapsed_time_and_every_exit_code(self):
        for elapsed in (119.0, 120.0, 121.0, 600.0):
            for code in (0, 75, 7, -9):
                with self.subTest(elapsed=elapsed, code=code):
                    harness = Harness()
                    owner = harness.owner()
                    process = owner._popen
                    self.accept_stop(owner)
                    harness.clock.now += elapsed
                    owner._tick()
                    self.assertFalse(owner._finished)
                    self.assertIs(owner._popen, process)
                    self.assertEqual(owner.snapshot()['intent'], 'stop')
                    self.assertEqual(owner.snapshot()['operation_id'], 'stop-1')
                    self.assertEqual(harness.launches, [])
                    self.assertEqual(owner.generations.clears, [])
                    process.code = code
                    owner._tick()
                    self.assertTrue(owner._finished)
                    self.assertIsNone(owner._popen)
                    self.assertEqual(harness.launches, [])
                    self.assertEqual(owner.generations.clears, [
                        {'instance_id': 'gen-1', 'child_pid': process.pid}])
                    self.assertTrue(any('code=%d' % code in item for item in harness.logs))
                    self.assertFalse(any('无损' in item or '排空成功' in item for item in harness.logs))

    def test_unavailable_invalid_and_refused_worker_keep_pending_stop(self):
        for status, error in (({'phase': 'unreachable'}, Unavailable), ({}, Unavailable),
                              ({'phase': 'ready', 'instance_id': 'gen-1'}, Refused)):
            with self.subTest(status=status, error=error):
                harness = Harness()
                owner = harness.owner()
                worker = owner._owner
                worker.result, worker.error = status, error
                self.accept_stop(owner)
                for _ in range(3):
                    harness.clock.now += 121
                    owner._tick()
                    self.assertFalse(owner._finished)
                    self.assertEqual(owner._action, 'stop')
                    self.assertEqual(owner._intent, 'stop')
                    self.assertIsNotNone(owner._popen)
                self.assertEqual(len(worker.begins), 1 if error is Refused else 3)
                self.assertEqual(harness.launches, [])
                self.assertEqual(owner.generations.clears, [])

    def test_no_child_stop_is_idempotent_and_conflicts_remain(self):
        harness = Harness()
        owner = harness.owner(attached=False)
        self.accept_stop(owner)
        context = owner._stop_context
        self.assertTrue(owner._request_action('stop', 'stop-1')['duplicate'])
        self.assertIs(owner._stop_context, context)
        for action, operation in (('stop', 'stop-2'), ('restart', 'restart-1')):
            self.assertEqual(owner._request_action(action, operation)['reason'], 'conflict')
        owner._tick()
        self.assertTrue(owner._finished)
        self.assertEqual(harness.launches, [])
        other = harness.owner()
        self.assertTrue(other._request_action('restart', 'restart-1')['accepted'])
        self.assertEqual(other._request_action('stop', 'stop-2')['reason'], 'conflict')
        self.assertEqual(other._intent, 'run')

    def test_planned_restart_spawns_once_and_clears_old_restart(self):
        for requested in (False, True):
            with self.subTest(requested=requested):
                harness = Harness()
                owner = harness.owner()
                if requested:
                    self.assertTrue(owner._request_action('restart', 'restart-1')['accepted'])
                owner._popen.code = 75
                owner._tick()
                self.assertEqual(len(harness.launches), 1)
                self.assertIs(owner._popen, harness.launches[0])
                self.assertIs(owner._owner.process, owner._popen)
                self.assertIsNone(owner._action)
                self.assertIsNone(owner._operation_id)
                self.assertEqual(owner._crashes, 0)
                self.assertEqual(harness.clock.sleeps, [])
                harness.clock.now += 1
                owner._tick()
                self.assertEqual(harness.workers[0].begins, [])
                self.assertEqual(len(harness.launches), 1)

    def test_stop_before_exit_decision_or_after_planned_decision_suppresses_spawn(self):
        for boundary in ('poll', 'decision'):
            with self.subTest(boundary=boundary):
                harness = Harness()
                owner = harness.owner()
                owner._popen.code = 75
                if boundary == 'poll':
                    owner._popen.on_poll = lambda: self.accept_stop(owner)
                else:
                    def on_log(message):
                        if '跳过崩溃退避' in message:
                            self.accept_stop(owner)
                    harness.on_log = on_log
                owner._tick()
                owner._tick()
                self.assertEqual(owner._action, 'stop')
                self.assertEqual(owner._intent, 'stop')
                self.assertTrue(owner._finished)
                self.assertEqual(harness.launches, [])

    def test_crash_backoff_is_preserved_and_stop_wins_at_each_boundary(self):
        for boundary in ('none', 'before', 'during', 'after'):
            with self.subTest(boundary=boundary):
                harness = Harness()
                owner = harness.owner()
                owner._popen.code = 7
                if boundary == 'before':
                    harness.on_log = lambda message: (self.accept_stop(owner)
                        if '判定为崩溃' in message else None)
                elif boundary == 'during':
                    def on_sleep():
                        harness.clock.on_sleep = None
                        self.accept_stop(owner)
                    harness.clock.on_sleep = on_sleep
                elif boundary == 'after':
                    original = owner._spawn_generation
                    def spawn():
                        self.accept_stop(owner)
                        return original()
                    owner._spawn_generation = spawn
                owner._tick()
                if boundary == 'none':
                    self.assertEqual(len(harness.launches), 1)
                    self.assertGreaterEqual(math.fsum(harness.clock.sleeps), 1.0)
                    self.assertEqual(owner._crashes, 1)
                else:
                    owner._tick()
                    self.assertTrue(owner._finished)
                    self.assertEqual(owner._action, 'stop')
                    self.assertEqual(harness.launches, [])

    def test_stop_before_prepare_and_during_prepare_do_not_launch(self):
        for boundary in ('before', 'prepare'):
            with self.subTest(boundary=boundary):
                harness = Harness()
                owner = harness.owner(attached=False)
                if boundary == 'before':
                    self.accept_stop(owner)
                else:
                    harness.prepare_hook = lambda: self.accept_stop(owner)
                self.assertTrue(owner._spawn_generation())
                owner._tick()
                self.assertTrue(owner._finished)
                self.assertEqual(harness.launches, [])
                self.assertIsNone(owner._spawn_context)

    def test_created_unpublished_child_is_adopted_and_receives_stop(self):
        harness = Harness()
        owner = harness.owner(attached=False)
        created, release = threading.Event(), threading.Event()
        errors = []
        results = []
        def on_write(record):
            if record['child_pid'] is not None:
                created.set()
                if not release.wait(2.0):
                    raise AssertionError('publication barrier timed out')
        owner.generations.on_write = on_write
        def spawn():
            try:
                results.append(owner._spawn_generation())
            except BaseException as exc:
                errors.append(exc)
        thread = threading.Thread(target=spawn, daemon=True)
        thread.start()
        try:
            self.assertTrue(created.wait(2.0))
            self.assertEqual(len(harness.launches), 1)
            process = harness.launches[0]
            self.assertIsNone(owner._popen)
            self.accept_stop(owner)
            self.assertIs(owner._stop_context['popen'], process)
            owner._tick()
            self.assertFalse(owner._finished)
            self.assertEqual(owner.snapshot()['intent'], 'stop')
            self.assertEqual(owner.generations.clears, [])
        finally:
            release.set()
            thread.join(2.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(results, [True])
        self.assertIs(owner._popen, process)
        self.assertIs(owner._owner.process, process)
        self.assertIs(owner._stop_context['popen'], process)
        self.assertIsNone(owner._spawn_context)
        self.assertEqual(owner._owner.begins, [('stop', 'stop-1', None)])
        owner._tick()
        self.assertFalse(owner._finished)
        process.code = 0
        owner._tick()
        self.assertTrue(owner._finished)
        self.assertEqual(len(harness.launches), 1)

    def test_stale_exit_handle_generation_instance_and_owner_are_ignored(self):
        for stale in ('handle', 'generation', 'instance', 'identity'):
            with self.subTest(stale=stale):
                harness = Harness()
                owner = harness.owner()
                self.accept_stop(owner)
                process = owner._popen
                process.code = 0
                target = dict(popen=process, generation=1, instance='gen-1',
                              owner_identity=owner.identity)
                if stale == 'handle':
                    previous = FakePopen(process.pid)
                    previous.code = 0
                    target['popen'] = previous
                elif stale == 'generation':
                    target['generation'] = 0
                elif stale == 'instance':
                    target['instance'] = 'gen-0'
                else:
                    target['owner_identity'] = 'owner-0'
                before = owner.snapshot()
                owner._handle_child_exit(0, **target)
                self.assertEqual(owner.snapshot(), before)
                self.assertIs(owner._popen, process)
                self.assertEqual(owner.generations.clears, [])
                self.assertEqual(harness.launches, [])

    def test_output_pump_failure_retains_created_child_and_stop(self):
        harness = Harness()
        owner = harness.owner(attached=False)
        process = FakePopen()
        launches = []
        def popen(*args, **kwargs):
            launches.append((args, kwargs))
            return process
        def fail_start():
            self.accept_stop(owner)
            raise RuntimeError('synthetic')
        harness.namespace.update({
            'LOGS': Path('synthetic-logs'), '_pump': forbidden,
            'sys': SimpleNamespace(stdout=SimpleNamespace(isatty=lambda: True)),
            'subprocess': SimpleNamespace(Popen=popen, PIPE='pipe', STDOUT='stdout'),
            'threading': SimpleNamespace(Thread=lambda **_kwargs: SimpleNamespace(start=fail_start)),
        })
        owner._launch_child = lambda command, env: harness.real_launch(owner, command, env)
        self.assertTrue(owner._spawn_generation())
        self.assertEqual(len(launches), 1)
        self.assertIs(owner._popen, process)
        self.assertIs(owner._stop_context['popen'], process)
        self.assertEqual(owner._owner.begins, [('stop', 'stop-1', None)])
        owner._tick()
        self.assertFalse(owner._finished)
        self.assertTrue(any('输出转发未启动（RuntimeError）' in item for item in harness.logs))
        process.code = 0
        owner._tick()
        self.assertTrue(owner._finished)
        self.assertEqual(len(launches), 1)

    def test_post_create_registration_failures_retain_exact_child(self):
        for boundary in ('generation', 'owner'):
            with self.subTest(boundary=boundary):
                harness = Harness()
                owner = harness.owner(attached=False)
                def fail_write(record):
                    if boundary == 'generation' and record['child_pid'] is None:
                        return
                    if owner._action is None:
                        self.accept_stop(owner)
                    raise OSError('synthetic')
                target = owner.generations if boundary == 'generation' else owner.registry
                target.on_write = fail_write
                self.assertTrue(owner._spawn_generation())
                self.assertEqual(len(harness.launches), 1)
                process = harness.launches[0]
                self.assertIs(owner._popen, process)
                self.assertIs(owner._owner.process, process)
                self.assertIs(owner._stop_context['popen'], process)
                self.assertEqual(owner._owner.begins, [('stop', 'stop-1', None)])
                harness.clock.now += 121
                owner._tick()
                self.assertFalse(owner._finished)
                self.assertFalse(owner._finalized)
                self.assertIs(owner._popen, process)
                self.assertTrue(any('OSError' in item for item in harness.logs))
                process.code = 0
                owner._tick()
                self.assertTrue(owner._finished)
                self.assertEqual(len(harness.launches), 1)

    def test_late_status_and_begin_cannot_overwrite_new_target(self):
        for boundary in ('status', 'begin'):
            with self.subTest(boundary=boundary):
                harness = Harness()
                owner = harness.owner()
                self.accept_stop(owner)
                old_worker = owner._owner
                replacement = FakePopen(102)
                def replace():
                    owner._popen = replacement
                    owner._generation = 2
                    owner._instance_id = 'gen-2'
                    owner._child_pid = replacement.pid
                    owner._owner = Worker(replacement, 'gen-2')
                    owner._child_status = dict(owner._owner.result)
                if boundary == 'status':
                    old_worker.on_status = replace
                    owner._refresh_child_status()
                else:
                    old_worker.on_begin = replace
                    owner._send_worker_intent()
                self.assertEqual(owner._child_status['instance_id'], 'gen-2')
                self.assertIsNone(owner._stop_sent_for)
                self.assertEqual(owner._operation_id, 'stop-1')
                self.assertFalse(owner._finished)

    def test_client_timeout_keeps_alive_owner_and_true_exit_precedes_finalize(self):
        harness = Harness()
        owner = harness.owner()
        process = owner._popen
        client = SimpleNamespace(
            status=owner.snapshot,
            begin=lambda action, operation: owner._request_action(action, operation, 'test'),
            force=forbidden,
        )
        harness.namespace['_owner_client'] = lambda *_args, **_kwargs: client
        harness.namespace['_pid_alive'] = lambda _pid: True
        code = harness.namespace['_stop_owner'](
            {'port': 9100, 'host': '127.0.0.1', 'owner_pid': 31},
            SimpleNamespace(force=False, confirm=False, wait_timeout=0.5))
        self.assertEqual(code, 4)
        operation = owner._operation_id
        owner._tick()
        self.assertFalse(owner._finished)
        self.assertFalse(owner._finalized)
        self.assertIs(owner._popen, process)
        self.assertEqual(owner.snapshot()['intent'], 'stop')
        self.assertEqual(owner.snapshot()['operation_id'], operation)
        self.assertEqual(harness.pid_removes, 0)
        process.code = 0
        owner._tick()
        self.assertTrue(owner._finished)
        self.assertEqual(owner.finalize(), 0)
        self.assertTrue(owner._finalized)
        self.assertEqual(harness.pid_removes, 1)

    def test_new_owner_starts_run_and_old_messages_preserve_new_registry(self):
        harness = Harness()
        old = harness.owner()
        old_process, old_identity = old._popen, old.identity
        self.accept_stop(old)
        old_process.code = 0
        old._tick()
        new = harness.owner(attached=False)
        self.assertNotEqual(old.identity, new.identity)
        self.assertEqual(new._intent, 'run')
        self.assertIsNone(new._stop_context)
        new.write_registry()
        saved = dict(new.registry.current)
        new.generations.write({'instance_id': 'gen-next', 'child_pid': None})
        saved_generation = dict(new.generations.current)
        self.assertEqual(old._request_action('stop', 'stop-1')['reason'], 'already_stopped')
        self.assertEqual(old._request_force({'operation_id': 'stop-1',
                                          'instance_id': 'gen-1'})['reason'], 'already_stopped')
        old._handle_child_exit(0, popen=old_process, generation=1,
                               instance='gen-1', owner_identity=old_identity)
        self.assertEqual(old.finalize(), 0)
        self.assertEqual(new.registry.current, saved)
        self.assertEqual(new.generations.current, saved_generation)
        self.assertEqual(old.generations.clears[-1],
                         {'instance_id': 'gen-1', 'child_pid': None})
        self.assertEqual(new._intent, 'run')
        self.assertFalse(new._finished)
        self.assertTrue(new._request_action('stop', 'stop-1')['accepted'])
        self.assertEqual(new._stop_context['owner_identity'], new.identity)
        self.assertNotEqual(old._stop_context['owner_identity'], new.identity)

    def test_generation_clear_preserves_other_instance_with_empty_or_reused_pid(self):
        for child_pid in (None, 0, 101):
            with self.subTest(child_pid=child_pid):
                harness = Harness()
                record = harness.generation_record(9100)
                record.write({'instance_id': 'gen-next', 'child_pid': child_pid})
                saved = dict(record.current)
                self.assertFalse(record.clear(instance_id='gen-1', child_pid=child_pid))
                self.assertEqual(record.current, saved)
                self.assertEqual(record.unlinks, 0)

    def test_generation_clear_rejects_empty_identity_and_invalid_pid_only_values(self):
        for instance in (None, ''):
            for child_pid in (None, 0, -1, True, 1.0, '101'):
                with self.subTest(instance=instance, child_pid=child_pid):
                    harness = Harness()
                    record = harness.generation_record(9100)
                    record.write({'instance_id': 'gen-next', 'child_pid': child_pid})
                    saved = dict(record.current)
                    self.assertFalse(record.clear(instance_id=instance, child_pid=child_pid))
                    self.assertEqual(record.current, saved)
                    self.assertEqual(record.unlinks, 0)
        for recorded_pid in (None, 0, True, 101.0, '101'):
            with self.subTest(recorded_pid=recorded_pid):
                harness = Harness()
                record = harness.generation_record(9100)
                record.write({'instance_id': 'gen-next', 'child_pid': recorded_pid})
                self.assertFalse(record.clear(instance_id=None, child_pid=101))
                self.assertEqual(record.unlinks, 0)

    def test_generation_clear_preserves_exact_instance_and_positive_pid_only_cleanup(self):
        for recorded_pid, child_pid in ((None, None), (None, 101), (101, 101)):
            with self.subTest(recorded_pid=recorded_pid, child_pid=child_pid):
                harness = Harness()
                record = harness.generation_record(9100)
                record.write({'instance_id': 'gen-1', 'child_pid': recorded_pid})
                self.assertTrue(record.clear(instance_id='gen-1', child_pid=child_pid))
                self.assertIsNone(record.current)
                self.assertEqual(record.unlinks, 1)
        for instance in (None, ''):
            with self.subTest(instance=instance):
                harness = Harness()
                record = harness.generation_record(9100)
                record.write({'child_pid': 101})
                self.assertTrue(record.clear(instance_id=instance, child_pid=101))
                self.assertIsNone(record.current)
                self.assertEqual(record.unlinks, 1)
        harness = Harness()
        record = harness.generation_record(9100)
        record.write({'child_pid': 102})
        self.assertFalse(record.clear(instance_id=None, child_pid=101))
        self.assertEqual(record.current, {'child_pid': 102})

    def test_finalize_without_instance_or_process_skips_generation_cleanup(self):
        harness = Harness()
        owner = harness.owner(attached=False)
        owner.generations.write({'instance_id': 'gen-next', 'child_pid': None})
        saved = dict(owner.generations.current)
        self.assertEqual(owner.finalize(), 0)
        self.assertEqual(owner.generations.current, saved)
        self.assertEqual(owner.generations.clears, [])
        self.assertEqual(harness.launches, [])


    def test_force_requires_confirmation_and_current_operation_and_generation(self):
        harness = Harness()
        owner = harness.owner()
        self.accept_stop(owner)
        harness.namespace['_owner_client'] = lambda *_args, **_kwargs: SimpleNamespace(
            status=owner.snapshot, force=forbidden)
        result = harness.namespace['_stop_owner'](
            {'port': 9100, 'host': '127.0.0.1', 'owner_pid': 31},
            SimpleNamespace(force=True, confirm=False))
        self.assertEqual(result, 8)
        self.assertFalse(owner._force_requested)
        self.assertEqual(owner._request_force({'operation_id': 'stop-2',
            'instance_id': 'gen-1'})['reason'], 'not_current_operation')
        self.assertEqual(owner._request_force({'operation_id': 'stop-1',
            'instance_id': 'gen-0'})['reason'], 'stale_generation')
        self.assertFalse(owner._force_requested)
        accepted = owner._request_force({'operation_id': 'stop-1', 'instance_id': 'gen-1'})
        self.assertTrue(accepted['accepted'])
        self.assertFalse(accepted['duplicate'])
        self.assertTrue(owner._request_force({'operation_id': 'stop-1',
            'instance_id': 'gen-1'})['duplicate'])
        self.assertTrue(owner._force_requested)
        self.assertFalse(owner._finished)
        self.assertEqual(harness.launches, [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
