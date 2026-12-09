"""Bounded QIMEI recovery from an explicitly rejected, captured request identity.

This module never retries chat requests or changes account credentials/leases.
Legacy publication uses a prepared pool and one complete table replacement;
snapshot publication uses the existing revisioned writer.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import math
import os
import secrets
import threading
import time

from . import qimei_assign as qa, uskey, uskey_local

logger = logging.getLogger(__name__)
METADATA_KEY = "marvis_qimei_recovery_v1"
_REPLACE = os.replace
_OFF = frozenset(("0", "false", "no", "off"))
MAX_OBSERVATIONS = 4096
MAX_QUEUE = 64


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def error_code(payload) -> str:
    """Only a complete JSON error envelope can authorize recovery."""
    try:
        if type(payload) is str:
            if len(payload) > 65536:
                return ""
            payload = json.loads(payload, object_pairs_hook=_unique)
        if type(payload) is not dict:
            return ""
        code = payload.get("code")
        if code is None and type(payload.get("error")) is dict:
            code = payload["error"].get("code")
        return "4100404" if type(code) in (str, int) and str(code) == "4100404" else ""
    except (ValueError, TypeError):
        return ""


def _number(name, default, maximum):
    try:
        value = float(os.environ.get(name) or default)
        if math.isfinite(value) and 0 < value <= maximum:
            return value
    except (TypeError, ValueError, OverflowError):
        pass
    return default


def _enabled():
    return (os.environ.get("MIRAIHUB_QIMEI_AUTOROTATE") or "0").strip().lower() not in _OFF


def _count(name, default):
    value = _number(name, default, 100)
    return int(value) if float(value).is_integer() else default


def _signing_uses_binding():
    return (os.environ.get("QIMEI_MANAGED_IDENTITY") != "1"
            and os.environ.get("MARVIS_USKEY_FORCE_SIDECAR") != "1"
            and not (os.environ.get("MARVIS_QIMEI36") or "").strip()
            and (qa._snapshot_path() is not None
                 or (os.environ.get("MARVIS_USKEY_BACKEND") or "remote").strip().lower() == "mint"))


def _view():
    """Capture a source generation, including same-value A-to-B-to-A writes."""
    snapshot = qa._snapshot_path()
    paths = (snapshot,) if snapshot is not None else (qa._table_path(), qa._pool_path())
    for _ in range(3):
        before = tuple(qa._file_version(path, missing_ok=snapshot is None) for path in paths)
        state = qa._request_state()
        after = tuple(qa._file_version(path, missing_ok=snapshot is None) for path in paths)
        if before == after:
            return state, after
    raise qa.QimeiPoolError("QIMEI request generation changed")


@dataclass(frozen=True, repr=False)
class Observation:
    uid: str
    qimei: str
    generation: tuple
    request_id: str
    lifecycle_generation: tuple


def _strict_write(path, payload):
    """Complete replacement only: never fall back to a partial in-place write."""
    qa._guard_state_write(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(".%s.recovery.%s" % (path.name, secrets.token_hex(8)))
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=True, sort_keys=True, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        _REPLACE(temporary, path)
        qa._snapshot_support()._fsync_directory(path.parent)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _ledger_path(state):
    return state.table_path.with_name(".%s.recovery.json" % state.table_path.name)


def _day(now):
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")


def _load_ledger(state, now):
    if state.snapshot_path is not None:
        present = METADATA_KEY in state.metadata
        value = copy.deepcopy(state.metadata.get(METADATA_KEY))
    else:
        path = _ledger_path(state)
        present = True
        try:
            with path.open("rb") as stream:
                raw = stream.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError("ledger budget")
            value = json.loads(raw, object_pairs_hook=_unique)
        except FileNotFoundError:
            present = False
            value = None
    if not present:
        return {"schema": 1, "day": _day(now), "attempts": 0,
                "cooldowns": {}, "retry_after": {}, "pending": None}
    if (type(value) is not dict
            or set(value) != {"schema", "day", "attempts", "cooldowns", "retry_after", "pending"}
            or type(value["schema"]) is not int or value["schema"] != 1
            or type(value["day"]) is not str or len(value["day"]) != 10
            or type(value["attempts"]) is not int or value["attempts"] < 0
            or type(value["cooldowns"]) is not dict or type(value["retry_after"]) is not dict):
        raise ValueError("invalid recovery ledger")
    datetime.strptime(value["day"], "%Y-%m-%d")
    def timestamp(number):
        return type(number) in (int, float) and math.isfinite(number) and number >= 0
    for uid, item in value["cooldowns"].items():
        if (type(uid) is not str or type(item) is not dict or set(item) != {"qimei", "at"}
                or type(item["qimei"]) is not str or qa.QIMEI_RE.fullmatch(item["qimei"]) is None
                or not timestamp(item["at"])):
            raise ValueError("invalid recovery cooldown")
    if any(type(uid) is not str or not timestamp(at) for uid, at in value["retry_after"].items()):
        raise ValueError("invalid recovery retry")
    pending = value["pending"]
    if pending is not None and (type(pending) is not dict
            or set(pending) != {"uid", "previous", "candidate", "at"}
            or type(pending["uid"]) is not str or not pending["uid"]
            or type(pending["previous"]) is not str
            or qa.QIMEI_RE.fullmatch(pending["previous"]) is None
            or type(pending["candidate"]) is not str
            or (pending["candidate"] and qa.QIMEI_RE.fullmatch(pending["candidate"]) is None)
            or not timestamp(pending["at"])):
        raise ValueError("invalid recovery pending")
    return value


def _save_ledger(state, ledger):
    if state.snapshot_path is not None:
        state.metadata[METADATA_KEY] = copy.deepcopy(ledger)
        qa.save_state(state)
    else:
        _strict_write(_ledger_path(state), ledger)


class Recovery:
    """One lazy background consumer; injected dependencies are for isolated tests."""
    def __init__(self, *, clock=time.time, generator=None, autostart=True, lifecycle=None):
        self.clock, self.generator, self.autostart = clock, generator, autostart
        self.lifecycle = lifecycle
        self.lock = threading.Lock()
        self.hits, self.seen, self.queued = {}, {}, set()
        self.jobs, self.worker = [], None
        self.job_leases = {}
        self.last_result = None

    def _lifecycle(self):
        if self.lifecycle is not None:
            return self.lifecycle
        from admin.lifecycle import get_lifecycle
        return get_lifecycle()

    def _take_job(self):
        lifecycle = self._lifecycle()
        instance = lifecycle._readiness_token()
        lease = lifecycle.try_admit("job")
        if lease is None:
            return None
        if lifecycle._readiness_token() != instance:
            lifecycle.finish(lease)
            return None
        return lifecycle, lease, instance

    def _continuing(self, job):
        lifecycle, _lease, instance = job
        state = lifecycle.snapshot()
        return (_enabled() and state["phase"] in ("ready", "draining")
                and lifecycle._readiness_token() == instance and not lifecycle.cancel_requested)

    def begin(self, acct):
        try:
            if not _enabled() or not _signing_uses_binding():
                return None
            uid = qa.normalize_uid(uskey.account_key_of(acct))
            state, generation = _view()
            qimei = state.table.get(uid, "")
            if (not uid or uid in qa._managed_accounts(state)
                    or qa.QIMEI_RE.fullmatch(qimei) is None
                    or state.pool[qimei]["real"] is not True):
                return None
            return Observation(uid, qimei, generation, secrets.token_hex(16),
                               self._lifecycle()._readiness_token())
        except Exception:
            return None

    def _current(self, token):
        if not isinstance(token, Observation) or not _enabled() or not _signing_uses_binding():
            return False
        state, generation = _view()
        return (self._lifecycle()._readiness_token() == token.lifecycle_generation
                and generation == token.generation and state.table.get(token.uid) == token.qimei
                and token.uid not in qa._managed_accounts(state))

    def bind(self, token, headers):
        try:
            actual = json.loads(headers.get("Ual-Access-MarvisExt", ""), object_pairs_hook=_unique)
            tlv = uskey_local.decode_uskey(actual.get("uskey", ""))["tlv"]
            signed_devices = [tlv[offset:offset + 18].hex()
                              for offset in (uskey_local.OFF_QIMEI1, uskey_local.OFF_QIMEI2)]
            if (self._current(token) and actual.get("qimei36") == token.qimei
                    and signed_devices == [token.qimei, token.qimei]):
                return token
        except Exception:
            pass
        return None

    def failure(self, token, payload):
        try:
            if not error_code(payload) or not self._current(token):
                return
            now = self.clock()
            window = _number("MIRAIHUB_QIMEI_ROTATE_WINDOW", 300, 86400)
            threshold = _count("MIRAIHUB_QIMEI_ROTATE_HITS", 3)
            with self.lock:
                self.seen = {key: at for key, at in self.seen.items() if now - at <= window}
                if token.request_id in self.seen or token.uid in self.queued:
                    return
                if len(self.seen) >= MAX_OBSERVATIONS:
                    return
                self.seen[token.request_id] = now
                self.hits = {uid: (generation, [at for at in hits if now - at <= window])
                             for uid, (generation, hits) in self.hits.items() if any(now - at <= window for at in hits)}
                if token.uid not in self.hits and len(self.hits) >= MAX_QUEUE:
                    return
                generation, hits = self.hits.get(token.uid, (token.generation, []))
                hits = [at for at in hits if now - at <= window] if generation == token.generation else []
                hits.append(now)
                self.hits[token.uid] = (token.generation, hits)
                if len(hits) < threshold or len(self.jobs) >= MAX_QUEUE:
                    return
                job = self._take_job()
                if job is None:
                    return
                self.hits.pop(token.uid, None)
                self.queued.add(token.uid)
                self.job_leases[token.request_id] = job
                self.jobs.append(token)
                if self.autostart and (self.worker is None or not self.worker.is_alive()):
                    self.worker = threading.Thread(target=self._consume, name="qimei-recovery", daemon=True)
                    try:
                        self.worker.start()
                    except Exception:
                        self.worker = None
                        self.jobs.remove(token)
                        self.queued.discard(token.uid)
                        self.job_leases.pop(token.request_id, None)
                        job[0].finish(job[1])
                        raise
        except Exception:
            logger.warning("QIMEI recovery observation unavailable")

    def success(self, token):
        try:
            if self._current(token):
                with self.lock:
                    self.hits.pop(token.uid, None)
        except Exception:
            pass

    def _consume(self):
        while self.run_next():
            pass

    def run_next(self):
        with self.lock:
            if not self.jobs:
                # Clear under the queue lock so a producer cannot miss a wakeup.
                self.worker = None
                return False
            token = self.jobs.pop(0)
            job = self.job_leases.pop(token.request_id)
        try:
            self.last_result = self.recover(token, job=job)
            logger.info("QIMEI recovery result=%s", self.last_result)
        finally:
            with self.lock:
                self.queued.discard(token.uid)
        return True

    def _reconcile(self, state, ledger, now):
        pending = ledger["pending"]
        if pending is None:
            return
        current = state.table.get(pending["uid"])
        if pending["candidate"] and current == pending["candidate"]:
            ledger["cooldowns"][pending["uid"]] = {"qimei": current, "at": now}
        elif current == pending["previous"]:
            ledger["retry_after"][pending["uid"]] = now + self._retry_seconds()
        ledger["pending"] = None
        _save_ledger(state, ledger)

    def _retry_seconds(self):
        return max(_number("MIRAIHUB_QIMEI_ROTATE_RETRY", 60, 86400), qa._gen_timeout())

    def recover(self, token, *, job=None):
        admitted = job
        before = qa._PENDING_GENERATION
        try:
            admitted = admitted or self._take_job()
            if admitted is None or not self._continuing(admitted):
                return "closed"
            with qa._locked(qa._state_dir(), timeout=5):
                return self._recover_locked(token, admitted)
        except Exception:
            return "unavailable"
        finally:
            if admitted is not None:
                pending = qa._PENDING_GENERATION
                if pending is not before and pending is not None and pending.is_alive():
                    # The registration remains a visible job until transport
                    # really exits. Its late result never publishes a binding.
                    def finish_pending():
                        pending.join()
                        admitted[0].finish(admitted[1])
                    try:
                        threading.Thread(target=finish_pending, name="qimei-pending-completion", daemon=True).start()
                    except Exception:
                        logger.error("QIMEI completion observer unavailable; pending job retained")
                else:
                    admitted[0].finish(admitted[1])

    def _recover_locked(self, token, job):
        if not self._continuing(job):
            return "closed"
        if qa.generation_pending():
            return "generator_pending"
        now = self.clock()
        state = qa.load_state()
        ledger = _load_ledger(state, now)
        self._reconcile(state, ledger, now)
        if not self._current(token):
            return "stale"
        cooldown = ledger["cooldowns"].get(token.uid)
        if (cooldown and cooldown["qimei"] == token.qimei
                and now < cooldown["at"] + _number("MIRAIHUB_QIMEI_ROTATE_COOLDOWN", 21600, 604800)):
            return "cooldown"
        if now < ledger["retry_after"].get(token.uid, 0):
            return "retry_backoff"
        if qa.generation_pending():
            return "generator_pending"
        if _day(now) > ledger["day"]:
            ledger["day"], ledger["attempts"] = _day(now), 0
        if ledger["attempts"] >= _count("MIRAIHUB_QIMEI_ROTATE_MAX_PER_DAY", 3):
            return "daily_limit"
        ledger["attempts"] += 1
        ledger["pending"] = {"uid": token.uid, "previous": token.qimei,
                             "candidate": "", "at": now}
        # A durable reservation precedes any possible network registration.
        _save_ledger(state, ledger)
        publication_generation = _view()[1]
        candidate = ""
        try:
            if not self._continuing(job):
                raise ValueError("recovery admission closed")
            value = (self.generator or qa.generate_real_qimei)()
            if type(value) is not str:
                raise ValueError("invalid identity type")
            candidate = qa.normalize_qimei(value)
            if qa.QIMEI_RE.fullmatch(candidate) is None or candidate in state.pool:
                raise ValueError("invalid or existing identity")
            current, generation = _view()
            if (not self._continuing(job) or generation != publication_generation
                    or current.table.get(token.uid) != token.qimei):
                raise ValueError("binding generation changed before publication")
            ledger["pending"]["candidate"] = candidate
            _save_ledger(state, ledger)
            timestamp = qa._now()
            entry = {"owners": [token.uid], "real": True, "source": "generated",
                     "created_at": timestamp, "last_rotated": timestamp, "last_used_at": timestamp}
            if state.snapshot_path is None:
                prepared = copy.deepcopy(state.pool)
                prepared[candidate] = {**entry, "owners": []}
                _strict_write(state.pool_path, prepared)
                if not self._continuing(job):
                    raise ValueError("recovery admission closed before commit")
                _strict_write(state.table_path, {**state.table, token.uid: candidate})
                # The complete table replacement above is the binding commit.
                state = qa.load_state()
                _strict_write(state.pool_path, state.pool)
            else:
                state.pool[token.qimei]["owners"].remove(token.uid)
                state.pool[candidate] = entry
                state.table[token.uid] = candidate
            ledger["cooldowns"][token.uid] = {"qimei": candidate, "at": self.clock()}
            ledger["retry_after"].pop(token.uid, None)
            ledger["pending"] = None
            if state.snapshot_path is not None and not self._continuing(job):
                raise ValueError("recovery admission closed before commit")
            _save_ledger(state, ledger)
            return "rotated"
        except Exception:
            if qa.generation_pending():
                # Keep the durable pending reservation while the actual
                # registration thread is alive; do not pretend it was canceled.
                return "generator_pending"
            now = self.clock()
            # Never undo an observed commit, nor overwrite a concurrent mapping.
            observed = qa.load_state()
            latest = _load_ledger(observed, now)
            current = observed.table.get(token.uid)
            if candidate and candidate != token.qimei and current == candidate:
                latest["cooldowns"][token.uid] = {"qimei": candidate, "at": now}
                latest["retry_after"].pop(token.uid, None)
                latest["pending"] = None
                _save_ledger(observed, latest)
                return "rotated"
            if current == token.qimei:
                latest["retry_after"][token.uid] = now + self._retry_seconds()
                latest["pending"] = None
                _save_ledger(observed, latest)
                return "generator_pending" if qa.generation_pending() else "failed"
            return "unconfirmed"


_DEFAULT = Recovery()


def begin(acct):
    return _DEFAULT.begin(acct)


def bind(token, headers):
    return _DEFAULT.bind(token, headers)


def failure(token, payload):
    _DEFAULT.failure(token, payload)


def success(token):
    _DEFAULT.success(token)
