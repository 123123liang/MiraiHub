"""Readiness schema, initialization-result, and lifecycle-generation regressions.

The fixture loads complete readiness definitions from this checkout with
synthetic application boundaries; schema probes use temporary SQLite files.
This module does not cold-import or start the application.
"""
from __future__ import annotations

import contextlib
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock


class _ReadinessCase(unittest.TestCase):
    def setUp(self):
        from tests.helpers.readiness_runtime import readiness_runtime

        runtime = readiness_runtime()
        self.server, Lifecycle = runtime.__enter__()
        self.addCleanup(runtime.__exit__, None, None, None)
        self.state = Lifecycle()
        self.state.reset(instance_id="test-instance")

    def _probe(self, **kwargs):
        return self.server.ReadinessProbe(
            timeout=3.0, min_interval=0.0, lifecycle=self.state, **kwargs)

    def _ready_status(self):
        with mock.patch.object(self.server, "get_lifecycle", return_value=self.state):
            return self.server.app_ready().status_code

    def _run_poke(self, probe):
        outcome = {}
        thread = threading.Thread(
            target=lambda: outcome.setdefault("status", probe.poke()), daemon=True)
        thread.start()
        return thread, outcome

    def _assert_closed(self, probe, outcome):
        self.assertEqual(outcome["status"], "phase_closed")
        self.assertFalse(probe.recovered)
        self.assertEqual(self.state.snapshot()["phase"], "starting")
        self.assertIsNone(self.state.try_admit())


class RequiredReadinessSchemaTests(_ReadinessCase):
    @contextlib.contextmanager
    def _schema(self, missing=None):
        from admin import models
        from sqlalchemy import Column, MetaData, Table, create_engine
        from sqlalchemy.engine import URL

        required = (models.Account, models.ApiKey, models.UsageLog,
                    models.RequestAudit, models.Schedule, models.SystemSetting)
        with tempfile.TemporaryDirectory(prefix="readiness-schema-") as directory:
            engine = create_engine(URL.create("sqlite", database=str(Path(directory) / "test.sqlite3")))
            try:
                metadata = MetaData()
                for model in required:
                    source = model.__table__
                    Table(source.name, metadata, *(
                        Column(column.name, column.type, primary_key=column.primary_key)
                        for column in source.columns
                        if (source.name, column.name) != missing))
                metadata.create_all(engine)
                yield engine
            finally:
                engine.dispose()

    def test_each_required_table_rejects_a_missing_orm_column(self):
        from sqlalchemy import inspect

        omissions = (("accounts", "platform"), ("api_keys", "key_full"),
                     ("usage_logs", "platform"), ("request_audits", "path"),
                     ("schedules", "last_run_at"), ("system_settings", "value"))
        for missing in omissions:
            with self.subTest(table=missing[0]), self._schema(missing) as engine:
                before = [column["name"] for column in inspect(engine).get_columns(missing[0])]
                for check in (self.server._required_tables_present, self.server._database_probe):
                    ok, reason = check(engine)
                    self.assertFalse(ok)
                    self.assertIn(".".join(missing), reason)
                callback = mock.Mock()
                probe = self._probe(probe=lambda: self.server._database_probe(engine),
                                    on_recovered=callback)
                self.assertEqual(probe.poke(), "unavailable")
                self.assertEqual(self._ready_status(), 503)
                callback.assert_not_called()
                self.assertEqual(
                    [column["name"] for column in inspect(engine).get_columns(missing[0])], before)

    def test_complete_required_columns_do_not_require_other_tables_or_indexes(self):
        from sqlalchemy import event, inspect

        with self._schema() as engine:
            inspector = inspect(engine)
            self.assertEqual(set(inspector.get_table_names()), {
                "accounts", "api_keys", "usage_logs",
                "request_audits", "schedules", "system_settings"})
            self.assertTrue(all(not inspector.get_indexes(name)
                                for name in inspector.get_table_names()))
            statements = []
            event.listen(engine, "before_cursor_execute",
                         lambda connection, cursor, statement, parameters, context, many:
                         statements.append(statement))
            self.assertEqual(self.server._required_tables_present(engine), (True, ""))
            self.assertEqual(self.server._database_probe(engine), (True, ""))
            self.assertFalse(any(statement.lstrip().upper().startswith(
                ("CREATE", "ALTER", "DROP", "INSERT", "UPDATE", "DELETE", "REPLACE"))
                for statement in statements))

    def test_empty_schema_probe_does_not_create_tables(self):
        from sqlalchemy import create_engine, inspect
        from sqlalchemy.engine import URL

        with tempfile.TemporaryDirectory(prefix="readiness-empty-") as directory:
            engine = create_engine(URL.create("sqlite", database=str(Path(directory) / "test.sqlite3")))
            try:
                ok, reason = self.server._database_probe(engine)
                self.assertFalse(ok)
                self.assertIn("缺少必要表", reason)
                self.assertEqual(inspect(engine).get_table_names(), [])
            finally:
                engine.dispose()

    def test_column_inspection_failure_is_not_ready(self):
        inspector = mock.Mock()
        inspector.get_table_names.return_value = self.server.READY_REQUIRED_TABLES
        inspector.get_columns.side_effect = RuntimeError("synthetic column inspection failure")
        with mock.patch("sqlalchemy.inspect", return_value=inspector):
            ok, reason = self.server._required_tables_present(object())
        self.assertFalse(ok)
        self.assertIn("RuntimeError", reason)

    def test_complete_schema_connection_recovery_can_publish_ready(self):
        with self._schema() as engine:
            callback = mock.Mock(return_value={"steps": []})
            probe = self._probe(
                probe=lambda: self.server._database_probe(engine), on_recovered=callback)
            with mock.patch.object(engine, "connect", side_effect=RuntimeError(
                    "synthetic connection failure")):
                self.assertEqual(probe.poke(), "unavailable")
                self.assertEqual(self._ready_status(), 503)
                callback.assert_not_called()
            self.assertEqual(probe.poke(), "ready")
            self.assertEqual(self.state.snapshot()["phase"], "ready")
            self.assertEqual(self._ready_status(), 200)
            callback.assert_called_once_with()


class ReadinessGenerationTests(_ReadinessCase):
    def test_mark_ready_rejects_old_token_when_instance_id_is_reused(self):
        token = self.state._readiness_token()
        before = self.state.snapshot()
        self.state.reset(instance_id=before["instance_id"])
        snapshot = self.state.mark_ready(expected_token=token)
        self.assertEqual(snapshot["phase"], "starting")
        self.assertEqual(snapshot["instance_id"], before["instance_id"])
        self.assertEqual(set(snapshot), set(before))
        self.assertNotEqual(self.state._readiness_token(), token)
        self.assertEqual(self.state.mark_ready()["phase"], "ready")

    def test_mark_ready_accepts_current_token(self):
        token = self.state._readiness_token()
        self.assertEqual(self.state.mark_ready(expected_token=token)["phase"], "ready")

    def test_repeated_injected_instance_id_still_advances_private_generation(self):
        with mock.patch.dict("os.environ", {"WB_LIFECYCLE_INSTANCE_ID": "test-instance"}):
            self.state.reset()
            token = self.state._readiness_token()
            self.state.reset()
        self.assertEqual(self.state.snapshot()["instance_id"], token[0])
        self.assertNotEqual(self.state._readiness_token(), token)
        self.assertEqual(self.state.mark_ready(expected_token=token)["phase"], "starting")

    def test_reset_default_return_is_unchanged_and_capture_binds_same_reset(self):
        self.assertIsNone(self.state.reset(instance_id="test-instance"))
        token = self.state.reset(instance_id="test-instance", _capture_readiness_token=True)
        self.assertEqual(token, self.state._readiness_token())
        self.state.reset(instance_id="test-instance")
        self.assertEqual(self.state.mark_ready(expected_token=token)["phase"], "starting")

    def test_explicit_false_callback_keeps_recovery_retryable(self):
        callback = mock.Mock(side_effect=[False, {"steps": []}])
        probe = self._probe(probe=lambda: True, on_recovered=callback)
        self.assertEqual(probe.poke(), "recovery_failed")
        self.assertFalse(probe.recovered)
        self.assertEqual(self.state.snapshot()["phase"], "starting")
        self.assertEqual(probe.poke(), "ready")
        self.assertEqual(callback.call_count, 2)
        self.assertTrue(probe.recovered)

    def test_callback_exception_keeps_recovery_retryable(self):
        callback = mock.Mock(side_effect=[RuntimeError("synthetic initialization failure"), None])
        probe = self._probe(probe=lambda: True, on_recovered=callback)
        self.assertEqual(probe.poke(), "recovery_failed")
        self.assertEqual(self.state.snapshot()["phase"], "starting")
        self.assertEqual(probe.poke(), "ready")
        self.assertEqual(callback.call_count, 2)

    def test_callback_none_remains_compatible(self):
        probe = self._probe(probe=lambda: True, on_recovered=lambda: None)
        self.assertEqual(probe.poke(), "ready")

    def test_callback_drain_does_not_publish_ready(self):
        def callback():
            self.state.begin("stop", "test-operation")
            return {"steps": []}

        probe = self._probe(probe=lambda: True, on_recovered=callback)
        self.assertEqual(probe.poke(), "phase_closed")
        self.assertEqual(self.state.snapshot()["phase"], "draining")
        self.assertFalse(probe.recovered)
        self.assertIsNone(self.state.try_admit())

    def test_callback_reset_with_same_instance_cannot_publish_new_generation(self):
        def callback():
            self.state.reset(instance_id="test-instance")
            return {"steps": []}

        probe = self._probe(probe=lambda: True, on_recovered=callback)
        self.assertEqual(probe.poke(), "phase_closed")
        self.assertFalse(probe.recovered)
        self.assertEqual(self.state.snapshot()["phase"], "starting")
        self.assertEqual(self._probe(probe=lambda: True).poke(), "ready")

    def test_reset_before_atomic_publication_rejects_old_token(self):
        mark_ready = self.state.mark_ready

        def reset_then_mark_ready(**kwargs):
            self.state.reset(instance_id="test-instance")
            return mark_ready(**kwargs)

        probe = self._probe(probe=lambda: True)
        with mock.patch.object(self.state, "mark_ready", side_effect=reset_then_mark_ready):
            self.assertEqual(probe.poke(), "phase_closed")
        self.assertEqual(self.state.snapshot()["phase"], "starting")
        self.assertFalse(probe.recovered)

    def test_stop_during_database_probe_prevents_callback_and_publication(self):
        entered, release = threading.Event(), threading.Event()

        def database_probe():
            entered.set()
            if not release.wait(2):
                raise AssertionError("synthetic probe gate was not released")
            return True

        callback = mock.Mock()
        probe = self._probe(probe=database_probe, on_recovered=callback)
        thread, outcome = self._run_poke(probe)
        try:
            self.assertTrue(entered.wait(1))
            probe.stop()
        finally:
            release.set()
            thread.join(2)
        self.assertFalse(thread.is_alive())
        self._assert_closed(probe, outcome)
        callback.assert_not_called()
        self.assertFalse(probe.kick())

    def test_stop_during_callback_prevents_late_publication(self):
        entered, release = threading.Event(), threading.Event()

        def callback():
            entered.set()
            if not release.wait(2):
                raise AssertionError("synthetic callback gate was not released")
            return {"steps": []}

        probe = self._probe(probe=lambda: True, on_recovered=callback)
        thread, outcome = self._run_poke(probe)
        try:
            self.assertTrue(entered.wait(1))
            probe.stop()
        finally:
            release.set()
            thread.join(2)
        self.assertFalse(thread.is_alive())
        self._assert_closed(probe, outcome)

    def test_timed_out_database_result_does_not_publish_later(self):
        release, finished = threading.Event(), threading.Event()

        def database_probe():
            try:
                if not release.wait(2):
                    raise AssertionError("synthetic timeout gate was not released")
                return True
            finally:
                finished.set()

        callback = mock.Mock()
        workers = []

        def observed_thread(**kwargs):
            thread = threading.Thread(**kwargs)
            workers.append(thread)
            return thread

        probe = self.server.ReadinessProbe(
            probe=database_probe, on_recovered=callback, timeout=0.01,
            min_interval=0.0, lifecycle=self.state)
        with mock.patch.object(self.server, "threading",
                               SimpleNamespace(Thread=observed_thread, Lock=threading.Lock)):
            try:
                self.assertEqual(probe.poke(), "unavailable")
            finally:
                release.set()
                for thread in workers:
                    thread.join(2)
                    self.assertFalse(thread.is_alive())
        self.assertTrue(finished.wait(1))
        self.assertEqual(self.state.snapshot()["phase"], "starting")
        self.assertFalse(probe.recovered)
        callback.assert_not_called()

    def test_old_running_singleton_does_not_block_new_generation(self):
        entered, release = threading.Event(), threading.Event()
        callback = mock.Mock(return_value={"steps": []})
        old = new = None

        def database_probe():
            entered.set()
            if not release.wait(2):
                raise AssertionError("synthetic generation gate was not released")
            return True

        with mock.patch.object(self.server, "_DEGRADED_PROBE", None):
            try:
                old = self.server.start_degraded_readiness_probe(
                    probe=database_probe, on_recovered=callback, timeout=1.0,
                    min_interval=0.0, lifecycle=self.state)
                self.assertTrue(entered.wait(1))
                self.state.reset(instance_id="test-instance")
                new = self.server.start_degraded_readiness_probe(
                    probe=lambda: True, timeout=1.0, min_interval=0.0, lifecycle=self.state)
                self.assertIsNot(old, new)
                self.assertTrue(old.stopped)
                new._thread.join(2)
                self.assertFalse(new.running)
                self.assertEqual(self.state.snapshot()["phase"], "ready")
            finally:
                release.set()
                for probe in (old, new):
                    if probe is not None:
                        probe.stop()
                        probe._thread.join(2)
            self.assertFalse(old.running)
            self.assertFalse(old.recovered)
            callback.assert_not_called()

    def test_expected_token_does_not_recapture_a_new_generation(self):
        token = self.state._readiness_token()
        self.state.reset(instance_id="test-instance")
        database_probe = mock.Mock(return_value=True)
        callback = mock.Mock()
        with mock.patch.object(self.server, "_DEGRADED_PROBE", None):
            probe = self.server.start_degraded_readiness_probe(
                probe=database_probe, on_recovered=callback,
                lifecycle=self.state, expected_token=token)
            self.assertFalse(probe.running)
            self.assertEqual(probe.poke(), "phase_closed")
        self.assertEqual(self._ready_status(), 503)
        self.assertIsNone(self.state.try_admit())
        database_probe.assert_not_called()
        callback.assert_not_called()


class StartupReadinessResultTests(_ReadinessCase):
    @contextlib.contextmanager
    def _startup(self, callback, *, run=True):
        from admin import pool, rollup, wb_login
        from admin.platform import install_paths, marvis

        class DeferredThread:
            def __init__(self, **kwargs):
                pass

            def start(self):
                pass

        with contextlib.ExitStack() as stack:
            for target, name, value in (
                    (self.server, "get_lifecycle", lambda: self.state),
                    (self.server, "wait_database_ready", lambda: True),
                    (self.server, "init_db", lambda: True),
                    (self.server, "_required_tables_present", lambda: (True, "")),
                    (self.server, "_init_after_database_ready", callback),
                    (self.server, "threading", SimpleNamespace(Thread=DeferredThread)),
                    (self.server, "keys", SimpleNamespace()),
                    (wb_login, "start_gc_thread", lambda: None),
                    (rollup, "start_backfill_thread", lambda: None),
                    (pool.POOL, "configure", lambda **kwargs: None),
                    (install_paths, "warmup", lambda: None),
                    (marvis, "check_egress", lambda **kwargs: None)):
                stack.enter_context(mock.patch.object(target, name, value))
            degraded = stack.enter_context(mock.patch.object(
                self.server, "start_degraded_readiness_probe"))
            if run:
                self.server._startup()
            yield degraded

    def _startup_thread(self):
        errors = []

        def run():
            try:
                self.server._startup()
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread, errors

    def test_explicit_false_initialization_does_not_publish_ready(self):
        with self._startup(lambda: False) as degraded:
            self.assertEqual(self.state.snapshot()["phase"], "starting")
            self.assertIsNone(self.state.try_admit())
            degraded.assert_called_once()

    def test_initialization_exception_does_not_publish_ready(self):
        def callback():
            raise RuntimeError("synthetic initialization failure")

        with self._startup(callback) as degraded:
            self.assertEqual(self.state.snapshot()["phase"], "starting")
            self.assertIsNone(self.state.try_admit())
            degraded.assert_called_once()

    def test_partial_step_dictionary_remains_compatible(self):
        with self._startup(lambda: {"steps": ["runtime_settings"]}) as degraded:
            self.assertEqual(self.state.snapshot()["phase"], "ready")
            degraded.assert_not_called()

    def test_none_initialization_result_remains_compatible(self):
        with self._startup(lambda: None) as degraded:
            self.assertEqual(self.state.snapshot()["phase"], "ready")
            degraded.assert_not_called()

    def test_startup_callback_reset_with_same_instance_keeps_new_generation_closed(self):
        entered, release = threading.Event(), threading.Event()

        def callback():
            entered.set()
            if not release.wait(2):
                raise AssertionError("synthetic startup gate was not released")
            return {"steps": []}

        with self._startup(callback, run=False) as degraded:
            thread, errors = self._startup_thread()
            try:
                self.assertTrue(entered.wait(1))
                instance_id = self.state.snapshot()["instance_id"]
                self.state.reset(instance_id=instance_id)
            finally:
                release.set()
                thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(self.state.snapshot()["phase"], "starting")
            self.assertEqual(self._ready_status(), 503)
            self.assertIsNone(self.state.try_admit())
            degraded.assert_not_called()

    def test_startup_callback_replaces_object_with_same_token_keeps_new_object_closed(self):
        entered, release = threading.Event(), threading.Event()
        original = self.state

        def callback():
            entered.set()
            if not release.wait(2):
                raise AssertionError("synthetic startup object gate was not released")
            return {"steps": []}

        with self._startup(callback, run=False) as degraded:
            thread, errors = self._startup_thread()
            try:
                self.assertTrue(entered.wait(1))
                token = original._readiness_token()
                replacement = type(original)()
                for _ in range(token[1]):
                    replacement.reset(instance_id=token[0])
                self.assertEqual(replacement._readiness_token(), token)
                self.state = replacement
            finally:
                release.set()
                thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(self.state.snapshot()["phase"], "starting")
            self.assertEqual(self._ready_status(), 503)
            self.assertIsNone(self.state.try_admit())
            degraded.assert_not_called()

    def test_failed_old_startup_does_not_create_probe_for_new_generation(self):
        def callback():
            self.state.reset(instance_id=self.state.snapshot()["instance_id"])
            return False

        with self._startup(callback) as degraded:
            self.assertEqual(self.state.snapshot()["phase"], "starting")
            self.assertEqual(self._ready_status(), 503)
            self.assertIsNone(self.state.try_admit())
            degraded.assert_not_called()

    def test_startup_final_publication_rejects_reset_token(self):
        mark_ready = self.state.mark_ready

        def reset_then_mark_ready(**kwargs):
            self.assertIsNotNone(kwargs.get("expected_token"))
            self.state.reset(instance_id=self.state.snapshot()["instance_id"])
            return mark_ready(**kwargs)

        with self._startup(lambda: {"steps": []}, run=False) as degraded:
            with mock.patch.object(self.state, "mark_ready", side_effect=reset_then_mark_ready):
                self.server._startup()
            self.assertEqual(self.state.snapshot()["phase"], "starting")
            self.assertEqual(self._ready_status(), 503)
            self.assertIsNone(self.state.try_admit())
            degraded.assert_not_called()

    def test_startup_token_capture_failure_keeps_readiness_closed(self):
        reset = self.state.reset

        def reset_without_token(**kwargs):
            reset()
            return None

        with self._startup(lambda: {"steps": []}, run=False) as degraded:
            with mock.patch.object(self.state, "reset", side_effect=reset_without_token):
                self.server._startup()
            self.assertEqual(self.state.snapshot()["phase"], "starting")
            self.assertEqual(self._ready_status(), 503)
            self.assertIsNone(self.state.try_admit())
            degraded.assert_not_called()

    def test_reset_failure_closes_previous_ready_state(self):
        self.state.mark_ready()
        lease = self.state.try_admit()
        self.assertIsNotNone(lease)
        with self._startup(lambda: {"steps": []}, run=False) as degraded:
            with mock.patch("admin.lifecycle._adopted_instance_id", side_effect=RuntimeError(
                    "synthetic instance capture failure")):
                self.server._startup()
            self.assertEqual(self.state.snapshot()["phase"], "starting")
            self.assertEqual(self._ready_status(), 503)
            self.assertIsNone(self.state.try_admit())
            self.assertEqual(self.state.snapshot()["active_requests"], 1)
            self.assertEqual(self.state.finish(lease)["active_requests"], 0)
            degraded.assert_not_called()

    def test_reset_immediately_after_startup_reset_does_not_recapture_new_token(self):
        reset = self.state.reset
        tokens = []

        def reset_twice(**kwargs):
            token = reset(**kwargs)
            tokens.append(token)
            reset(instance_id=token[0])
            return token

        with self._startup(lambda: {"steps": []}, run=False) as degraded:
            with mock.patch.object(self.state, "reset", side_effect=reset_twice):
                self.server._startup()
            self.assertEqual(len(tokens), 1)
            self.assertNotEqual(self.state._readiness_token(), tokens[0])
            self.assertEqual(self.state.snapshot()["phase"], "starting")
            self.assertEqual(self._ready_status(), 503)
            self.assertIsNone(self.state.try_admit())
            degraded.assert_not_called()

    def test_reset_during_init_db_prevents_old_startup_callback(self):
        entered, release = threading.Event(), threading.Event()
        callback = mock.Mock(return_value={"steps": []})

        def init_db():
            entered.set()
            if not release.wait(2):
                raise AssertionError("synthetic database gate was not released")
            return True

        with self._startup(callback, run=False) as degraded:
            with mock.patch.object(self.server, "init_db", side_effect=init_db):
                thread, errors = self._startup_thread()
                try:
                    self.assertTrue(entered.wait(1))
                    instance_id = self.state.snapshot()["instance_id"]
                    self.state.reset(instance_id=instance_id)
                finally:
                    release.set()
                    thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            callback.assert_not_called()
            degraded.assert_not_called()
            self.assertEqual(self.state.snapshot()["phase"], "starting")
            self.assertEqual(self._ready_status(), 503)
            self.assertIsNone(self.state.try_admit())

    def test_init_db_barrier_in_current_generation_initializes_once(self):
        entered, release = threading.Event(), threading.Event()
        callback = mock.Mock(return_value={"steps": []})

        def init_db():
            entered.set()
            if not release.wait(2):
                raise AssertionError("synthetic database gate was not released")
            return True

        with self._startup(callback, run=False) as degraded:
            with mock.patch.object(self.server, "init_db", side_effect=init_db):
                thread, errors = self._startup_thread()
                try:
                    self.assertTrue(entered.wait(1))
                finally:
                    release.set()
                    thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            callback.assert_called_once_with()
            degraded.assert_not_called()
            self.assertEqual(self.state.snapshot()["phase"], "ready")
            self.assertEqual(self._ready_status(), 200)
