"""发布 CLI 的严格计数、操作身份与有界恢复；不连接服务。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.helpers.managed_imports import managed_imports

with managed_imports():
    from admin import lifecycle_control as control  # noqa: E402
    from admin.lifecycle import Lifecycle  # noqa: E402
    from scripts import upgrade_control as upgrade  # noqa: E402


def _snapshot(**changes):
    value = {
        'phase': 'draining', 'action': 'upgrade_hold',
        'operation_id': 'op-a', 'instance_id': 'instance-a',
        'active_requests': 0, 'active_jobs': 0,
    }
    value.update(changes)
    return value


class _Clock:
    def __init__(self):
        self.elapsed = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.elapsed

    def time(self):
        return 1000.0 + self.elapsed

    def sleep(self, delay):
        self.sleeps.append(delay)
        self.elapsed += delay


class _Owner:
    def __init__(self, snapshots):
        self.snapshots = list(snapshots)
        self.reads = 0
        self.begins = []
        self.resumes = []
        self.resume_error = None

    def status(self):
        value = self.snapshots[min(self.reads, len(self.snapshots) - 1)]
        self.reads += 1
        return value

    def begin(self, action, operation_id, instance_id):
        self.begins.append((action, operation_id, instance_id))
        return _snapshot(action=action)

    def resume(self, operation_id, instance_id):
        self.resumes.append((operation_id, instance_id))
        if self.resume_error is not None:
            raise self.resume_error
        return _snapshot(phase='ready', action=None, operation_id=None)


class UpgradeCountsTests(unittest.TestCase):
    def test_only_nonnegative_exact_integers_are_counts(self):
        invalid = (None, False, True, '0', '1', 0.0, 0.2, -1, [], {}, ())
        for value in invalid:
            for field, other in (('active_requests', 'active_jobs'),
                                 ('active_jobs', 'active_requests')):
                with self.subTest(value=value, field=field):
                    snapshot = _snapshot(**{field: value, other: 3})
                    expected = (None, 3) if field == 'active_requests' else (3, None)
                    self.assertEqual(upgrade.counts(snapshot), expected)
                    self.assertFalse(upgrade.is_idle(snapshot))
        for field in ('active_requests', 'active_jobs'):
            snapshot = _snapshot()
            snapshot.pop(field)
            self.assertFalse(upgrade.is_idle(snapshot))
        for value in (None, [], (), '0', 0):
            self.assertEqual(upgrade.counts(value), (None, None))
            self.assertFalse(upgrade.is_idle(value))
        self.assertEqual(upgrade.counts(_snapshot(active_requests=2)), (2, 0))
        self.assertEqual(upgrade.counts(_snapshot(active_jobs=2)), (0, 2))

    def test_idle_requires_a_supported_phase_and_two_integer_zeros(self):
        for phase in ('draining', 'stopping'):
            self.assertTrue(upgrade.is_idle(_snapshot(phase=phase)))
            self.assertFalse(upgrade.is_idle(_snapshot(phase=phase, active_requests=1)))
            self.assertFalse(upgrade.is_idle(_snapshot(phase=phase, active_jobs=1)))
        for phase in ('unreachable', 'starting', 'ready', 'stopped', 'failed', None):
            self.assertFalse(upgrade.is_idle(_snapshot(phase=phase)))
        unreachable = object.__new__(control.WorkerOwner).unreachable_snapshot('unavailable')
        self.assertEqual(upgrade.counts(unreachable), (None, None))

    def test_raw_and_flattened_snapshots_remain_supported(self):
        lifecycle = Lifecycle()
        lifecycle.reset(instance_id='instance-a')
        lifecycle.mark_ready()
        local = control.LocalControl(lifecycle, instance_id='instance-a')
        receipt = local.begin('upgrade_hold', 'op-a')
        try:
            for snapshot in (lifecycle.snapshot(), local._flatten(receipt)):
                self.assertEqual(upgrade.counts(snapshot), (0, 0))
                self.assertTrue(upgrade.is_idle(snapshot, 'op-a', 'instance-a'))
            self.assertFalse(upgrade.is_idle({'snapshot': lifecycle.snapshot()},
                                             'op-a', 'instance-a'))
        finally:
            local._cancel_hold_lease()

    def test_wait_ignores_unknown_and_nonzero_before_success(self):
        snapshots = [_snapshot(active_requests=None), _snapshot(active_jobs=1), _snapshot()]
        worker, clock, logs = _Owner(snapshots), _Clock(), []
        with mock.patch.object(upgrade, 'time', clock):
            result = upgrade.wait_until_zero(worker, 2.0, log=logs.append)
        self.assertIs(result, snapshots[-1])
        self.assertEqual(worker.reads, 3)
        self.assertEqual(clock.sleeps, [0.5, 0.5])
        self.assertIn('请求 未知', logs[0])
        self.assertTrue(all('已归零' not in line for line in logs))

    def test_wait_binds_to_expected_operation_and_generation(self):
        missing = _snapshot()
        missing.pop('instance_id')
        snapshots = [_snapshot(operation_id='op-b'),
                     _snapshot(instance_id='instance-b'), missing, _snapshot()]
        worker, clock = _Owner(snapshots), _Clock()
        with mock.patch.object(upgrade, 'time', clock):
            result = upgrade.wait_until_zero(
                worker, 3.0, log=lambda line: None,
                expected_operation_id='op-a', expected_instance_id='instance-a')
        self.assertIs(result, snapshots[-1])
        self.assertEqual(worker.reads, 4)
        self.assertEqual(clock.sleeps, [0.5] * 3)
        self.assertTrue(upgrade.is_idle(_snapshot(operation_id='op-b')))
        self.assertFalse(upgrade.is_idle(_snapshot(), '', 'instance-a'))
        self.assertFalse(upgrade.is_idle(_snapshot(), 'op-a', ''))
        self.assertFalse(upgrade.is_idle(_snapshot(operation_id=True), True, 'instance-a'))
        self.assertFalse(upgrade.is_idle(_snapshot(instance_id=True), 'op-a', True))


class UpgradeCommandTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='upgrade-control-')
        self.addCleanup(self.temporary.cleanup)
        self.marker = Path(self.temporary.name) / 'active'
        self.clock = _Clock()
        self.time_patch = mock.patch.object(upgrade, 'time', self.clock)
        self.time_patch.start()
        self.addCleanup(self.time_patch.stop)
        self.state = {'operation_id': 'op-a', 'instance_id': 'instance-a',
                      'hold_until': 1180.0, 'legacy': False, 'committed': False}
        upgrade.write_marker(self.marker, self.state['hold_until'])
        upgrade.write_state(self.marker, self.state)
        self.args = SimpleNamespace(seconds=1, operation_id=None,
                                    backend='http://127.0.0.1', gate='http://127.0.0.1')
        self.logs = []

    def _client(self, ready=True):
        def get(url):
            self.assertTrue(self.marker.exists())
            self.assertIsNotNone(upgrade.read_state(self.marker))
            return SimpleNamespace(status_code=200 if ready else 503,
                                   json=lambda: {'ready': ready})
        return SimpleNamespace(get=get)

    def test_commit_refuses_invalid_counts_and_identity_without_sending_begin(self):
        invalid = [_snapshot(active_requests=None), _snapshot(active_jobs=False),
                   _snapshot(active_requests='0'), _snapshot(active_jobs=0.2),
                   _snapshot(phase='stopping', active_jobs=None),
                   _snapshot(operation_id='op-b'), _snapshot(instance_id='instance-b')]
        for field in ('active_requests', 'active_jobs', 'operation_id', 'instance_id'):
            value = _snapshot()
            value.pop(field)
            invalid.append(value)
        for snapshot in invalid:
            with self.subTest(snapshot=snapshot):
                worker = _Owner([snapshot])
                with mock.patch.object(upgrade, 'owner', return_value=worker):
                    code = upgrade.cmd_commit(self.args, self.marker, self._client(),
                                              log=self.logs.append)
                self.assertEqual(code, upgrade.EXIT_CONFLICT)
                self.assertEqual(worker.begins, [])
                self.assertEqual(upgrade.read_state(self.marker), self.state)
                self.assertTrue(self.marker.exists())
        self.assertTrue(any('未知' in line for line in self.logs))

    def test_missing_state_identity_cannot_bind_to_the_current_generation(self):
        self.state['instance_id'] = None
        upgrade.write_state(self.marker, self.state)
        worker = _Owner([_snapshot()])
        with mock.patch.object(upgrade, 'owner', return_value=worker):
            self.assertEqual(upgrade.cmd_commit(self.args, self.marker, self._client(),
                                                log=self.logs.append), upgrade.EXIT_CONFLICT)
        self.assertEqual(worker.begins, [])

    def test_valid_commit_and_duplicate_keep_existing_exit_code(self):
        worker = _Owner([_snapshot()])
        with mock.patch.object(upgrade, 'owner', return_value=worker):
            for _ in range(2):
                code = upgrade.cmd_commit(self.args, self.marker, self._client(),
                                          log=self.logs.append)
                self.assertEqual(code, upgrade.EXIT_OK)
        self.assertEqual(worker.begins, [('stop', 'op-a', 'instance-a')])
        self.assertTrue(upgrade.read_state(self.marker)['committed'])

    def test_unknown_counts_exhaust_budget_then_resume_and_check_ready(self):
        worker = _Owner([_snapshot(active_requests=None)])
        with mock.patch.object(upgrade, 'owner', return_value=worker):
            code = upgrade.cmd_drain(self.args, self.marker, self._client(),
                                     log=self.logs.append)
        self.assertEqual(code, upgrade.EXIT_BUDGET)
        self.assertEqual(worker.reads, 2)
        self.assertEqual(self.clock.sleeps, [0.5, 0.5])
        self.assertEqual(worker.resumes, [('op-a', 'instance-a')])
        self.assertFalse(self.marker.exists())
        self.assertIsNone(upgrade.read_state(self.marker))
        self.assertTrue(any('未知' in line for line in self.logs))
        self.assertTrue(all('旧代已归零' not in line for line in self.logs))

    def test_resume_unsupported_keeps_marker_after_three_bounded_attempts(self):
        worker = _Owner([_snapshot(active_jobs=None)])
        worker.resume_error = control.ControlRefused('unsupported', reason='resume_unsupported')
        with mock.patch.object(upgrade, 'owner', return_value=worker):
            code = upgrade.cmd_drain(self.args, self.marker, self._client(),
                                     log=self.logs.append)
        self.assertEqual(code, upgrade.EXIT_ERROR)
        self.assertEqual(len(worker.resumes), 3)
        self.assertEqual(self.clock.sleeps, [0.5, 0.5, 0.5, 1.0, 1.5])
        self.assertTrue(self.marker.exists())
        self.assertEqual(upgrade.read_state(self.marker), self.state)

    def test_resume_without_ready_keeps_marker(self):
        worker = _Owner([_snapshot(active_jobs=None)])
        with mock.patch.object(upgrade, 'owner', return_value=worker):
            code = upgrade.cmd_drain(self.args, self.marker, self._client(ready=False),
                                     log=self.logs.append)
        self.assertEqual(code, upgrade.EXIT_ERROR)
        self.assertTrue(self.marker.exists())
        self.assertEqual(upgrade.read_state(self.marker), self.state)

    def test_old_hold_signature_and_legacy_result_are_preserved(self):
        class OldOwner:
            def begin_upgrade_hold(self, operation_id):
                return _snapshot(operation_id=operation_id)

        self.assertEqual(upgrade.open_hold(OldOwner(), 'op-a', 1180.0), _snapshot())
        self.marker.unlink()
        upgrade.clear_state(self.marker)
        with mock.patch.object(upgrade, 'read_health', return_value={'ok': True}), \
                mock.patch.object(upgrade, 'owner', side_effect=upgrade.LegacyCapability('IPC unavailable')):
            code = upgrade.cmd_begin(self.args, self.marker, self._client(),
                                     log=self.logs.append)
        self.assertEqual(code, upgrade.EXIT_LEGACY)
        self.assertTrue(upgrade.read_state(self.marker)['legacy'])
        self.assertTrue(self.marker.exists())
