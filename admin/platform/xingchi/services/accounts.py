"""xingchi 平台的账号池服务：CRUD + 轮次计数 + 冷却。

## 一个「账号」在这里是什么

星驰是「站点账号 → 站点 key」两层：账号用来签到领额度、建 key；
真正打上游的是 key。所以 `auth_json` 里同时存两样：

    {
      "email": "...", "password": "...",
      "refresh_token": "rt_...",     # 续期用（一次性，刷新后立刻覆盖）
      "key": "sk-...",               # 打上游用
      "key_id": 173414,
      "group": "GPT公益", "group_id": 3
    }

## 轮次计数为什么落库

用户的目标是「快到一个账号的上限就换号」。计数放进程内存会随重启清零，
换号节奏就乱了；放 `auth_json` 又会在高并发下被并发写覆盖。折中：进程内
计数器 + 每次请求完成后顺手把总数写回（覆盖写，容忍丢一两次，因为阈值是
100 量级而丢的是一次计数）。

真正决定「能不能用」的是 `cool_until` / `status`，这两个是 DB 字段，
选号路径每次都读，不依赖内存。
"""
from __future__ import annotations

import json
import logging
import math
import threading
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from admin.models import Account
from admin.platform.xingchi.inflight_events import INFLIGHT_EVENTS

logger = logging.getLogger("admin.platform.xingchi.accounts")

PLATFORM = "xingchi"

#: 单账号在一个「换号周期」内允许的请求数。到线即切下一个未满的号。
#: 站点自身对每个 key 的窗口限流是 rate_limit_{5h,1d,7d}（默认 0 = 不限），
#: 但上游模型侧另有轮次口径，所以这里主动留出余量、提前换。
DEFAULT_ROUND_LIMIT = 100

#: 一个账号同时能接几个在途请求。**默认 1 = 每个并发独占一个账号**。
XINGCHI_ACCOUNT_INFLIGHT = "XINGCHI_ACCOUNT_INFLIGHT"

#: 导入时从记录里认的字段（除幂等键 `email` 与展示字段 `user_id` 外的凭据/状态）。
_CREDENTIAL_KEYS = ("password", "refresh_token", "access_token", "key", "key_id",
                    "group", "group_id", "user_id", "balance")
#: system_settings 里存并发配置的 key（控制台可改，改完立刻生效）
INFLIGHT_SETTING_KEY = "xingchi:concurrency"

# 并发槽（进程内）。MiraiHub 是单进程单 worker，进程内计数就是全局真相；
# 重启归零可以接受 —— 槽只活在一次请求的生命周期内。
_INFLIGHT: dict[int, int] = {}
#: 读-改-写必须原子：hold/release 会被多个线程（流式收尾、批处理）调用，
#: 不加锁会丢计数 —— 槽漏放或漏占，单号并发上限就被绕过。
_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT_REVISION = 0
# 会话粘性：sessionKey -> (account_id, monotonic 时间)
_STICKY: dict[str, tuple[int, float]] = {}
_STICKY_TTL_S = 1800.0

#: 每个账号一把 RLock。**所有 auth_json 的读改写都必须拿它**：
#: refresh_token 是一次性的，mark_used / refresh / checkin 交错时
#: 整列覆盖写会把新 token 覆盖成旧值，账号直接报废。
_ACCOUNT_LOCKS: dict[int, threading.RLock] = {}
_ACCOUNT_LOCKS_GUARD = threading.Lock()


def account_lock(account_id: int) -> threading.RLock:
    """返回该账号的进程内写锁（可重入，refresh 与调用方嵌套安全）。"""
    try:
        aid = int(account_id or 0)
    except (TypeError, ValueError):
        aid = 0
    with _ACCOUNT_LOCKS_GUARD:
        lock = _ACCOUNT_LOCKS.get(aid)
        if lock is None:
            lock = threading.RLock()
            _ACCOUNT_LOCKS[aid] = lock
        return lock


def _fresh(db, acc: Account) -> Account:
    """在写锁内重新读一次行，避免用选号时的 detached 快照覆盖新 token。

    `db.get()` 可能命中 identity map 的旧对象；MySQL 默认 REPEATABLE READ 下，
    不结束当前事务甚至看不到别的事务刚提交的新 token。所以先 rollback 结束
    旧快照，再 SELECT + refresh；重读失败时**抛错而不是退回旧对象** ——
    宁可这次计数/刷新失败，也不能用旧快照整列写回毁号。
    """
    if not getattr(acc, "id", None):
        return acc
    try:
        # 调用方在锁内、写之前调用；这里不应有需要保留的未提交业务写入。
        db.rollback()
        try:
            db.expire(acc)
        except Exception:  # noqa: BLE001 - detached / 测试桩
            pass
        fresh = db.get(Account, acc.id)
        if fresh is None:
            raise LookupError("account row disappeared")
        db.refresh(fresh)
        return fresh
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("账号写锁内重读失败，拒绝用旧快照写回") from exc

#: 并发配置的内存缓存（避免每个请求都读一次 settings）
_inflight_cache: dict = {"value": None, "at": 0.0}
_INFLIGHT_CACHE_S = 5.0


def _read_setting(db, key: str) -> dict:
    """读 system_settings 的一条 JSON 配置（读不到返回 {}）。"""
    try:
        from admin.models import SystemSetting

        row = db.query(SystemSetting).filter(SystemSetting.key == key).first()
        if not row or not row.value:
            return {}
        return json.loads(row.value)
    except Exception:  # noqa: BLE001
        return {}


def _write_setting(db, key: str, value: dict) -> None:
    from admin.models import SystemSetting

    row = db.query(SystemSetting).filter(SystemSetting.key == key).first()
    if row is None:
        row = SystemSetting(key=key, value=json.dumps(value, ensure_ascii=False))
        db.add(row)
    else:
        row.value = json.dumps(value, ensure_ascii=False)
    db.commit()


def configured_inflight() -> int:
    """控制台配的单号并发上限。环境变量优先（部署时想强制固定就用它）。"""
    import os

    env = (os.environ.get(XINGCHI_ACCOUNT_INFLIGHT) or "").strip()
    if env:
        try:
            return max(1, int(env))
        except ValueError:
            pass
    import time

    if _inflight_cache["value"] is not None and time.monotonic() - _inflight_cache["at"] < _INFLIGHT_CACHE_S:
        return int(_inflight_cache["value"])
    value = 1
    try:
        from admin.db import SessionLocal

        db = SessionLocal()
        try:
            cfg = _read_setting(db, INFLIGHT_SETTING_KEY)
            value = max(1, int(cfg.get("account_inflight") or 1))
        finally:
            db.close()
    except Exception:  # noqa: BLE001
        value = 1
    _inflight_cache["value"] = value
    _inflight_cache["at"] = time.monotonic()
    return value


def set_configured_inflight(value: int) -> int:
    """写并发配置并让缓存立刻失效（控制台改完马上生效，不用重启）。"""
    value = max(1, int(value))
    from admin.db import SessionLocal

    db = SessionLocal()
    try:
        cfg = _read_setting(db, INFLIGHT_SETTING_KEY)
        cfg["account_inflight"] = value
        _write_setting(db, INFLIGHT_SETTING_KEY, cfg)
    finally:
        db.close()
    _inflight_cache["value"] = value
    _inflight_cache["at"] = 0.0
    return value


def account_inflight_limit() -> int:
    return configured_inflight()


def effective_inflight(acc: Account | None) -> int:
    """这个账号**实际**允许的在途请求数。

    两层配置：

      · **统一设置**（`system_settings["xingchi:concurrency"]`）—— 全局默认，
        改一次所有账号立刻生效，**以后新注册的号也自动继承**（它们的
        `max_in_flight` 是 NULL，自然落到这一层）。
      · **单号覆盖**（`accounts.max_in_flight`）—— 只对个别号生效，
        给「这个号额度大/不想用太多」这种场景留口子。

    `max_in_flight = NULL` 跟随全局；`= N` 用 N；`= 0` 视为跟随全局
    （模型里 0 的历史语义是「不限」，这里不做无限并发，避免打爆上游）。
    """
    if acc is not None:
        override = getattr(acc, "max_in_flight", None)
        if override is not None and int(override) > 0:
            return int(override)
    return configured_inflight()


def set_account_inflight(db, acc: Account, value: int | None) -> Account:
    """设置/清除单号覆盖。传 None 表示跟随全局。"""
    acc.max_in_flight = None if value is None else max(1, int(value))
    db.add(acc)
    db.commit()
    db.refresh(acc)
    return acc


def clear_all_overrides(db) -> int:
    """把全部账号的单号覆盖清掉 —— 「统一设置」按下时用，表示所有号都跟全局。"""
    n = 0
    for acc in list_accounts(db):
        if acc.max_in_flight is not None:
            acc.max_in_flight = None
            db.add(acc)
            n += 1
    db.commit()
    return n


def inflight_of(account_id: int) -> int:
    with _INFLIGHT_LOCK:
        return _INFLIGHT.get(account_id, 0)


def inflight_snapshot() -> dict:
    """Copy the process-local sparse counts and revision atomically."""
    with _INFLIGHT_LOCK:
        return {"revision": _INFLIGHT_REVISION,
                "counts": {str(aid): int(n) for aid, n in _INFLIGHT.items() if n > 0}}


def hold(account_id: int) -> int:
    """占用一个并发槽，返回占用后的在途数。"""
    global _INFLIGHT_REVISION
    with _INFLIGHT_LOCK:
        n = _INFLIGHT.get(account_id, 0) + 1
        _INFLIGHT[account_id] = n
        _INFLIGHT_REVISION += 1
    INFLIGHT_EVENTS.notify()
    return n


def release(account_id: int) -> None:
    global _INFLIGHT_REVISION
    with _INFLIGHT_LOCK:
        current = _INFLIGHT.get(account_id, 0)
        if current <= 0:
            return
        n = current - 1
        if n <= 0:
            _INFLIGHT.pop(account_id, None)
        else:
            _INFLIGHT[account_id] = n
        _INFLIGHT_REVISION += 1
    INFLIGHT_EVENTS.notify()


def sticky_get(key: str) -> int | None:
    if not key:
        return None
    hit = _STICKY.get(key)
    if hit is None:
        return None
    acc_id, ts = hit
    import time

    if time.monotonic() - ts > _STICKY_TTL_S:
        _STICKY.pop(key, None)
        return None
    return acc_id


def sticky_set(key: str, account_id: int) -> None:
    if not key:
        return
    import time

    _STICKY[key] = (account_id, time.monotonic())


def sticky_drop_account(account_id: int) -> int:
    """把粘在这个号上的会话全部解绑（到轮次上限 / 冷却时调用）。"""
    keys = [k for k, (a, _t) in _STICKY.items() if a == account_id]
    for k in keys:
        _STICKY.pop(k, None)
    return len(keys)


def sticky_count() -> int:
    return len(_STICKY)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _load(acc: Account) -> dict:
    try:
        return json.loads(acc.auth_json or "{}")
    except Exception:  # noqa: BLE001
        return {}


def _save(db, acc: Account, data: dict) -> None:
    acc.auth_json = json.dumps(data, ensure_ascii=False)
    db.add(acc)
    db.commit()


def round_limit() -> int:
    import os

    try:
        return max(1, int(os.environ.get("XINGCHI_ROUND_LIMIT") or DEFAULT_ROUND_LIMIT))
    except (TypeError, ValueError):
        return DEFAULT_ROUND_LIMIT


def list_accounts(db) -> list[Account]:
    return list(db.execute(
        select(Account).where(Account.platform == PLATFORM).order_by(Account.id)
    ).scalars())


def usable(db) -> list[Account]:
    """可参与选号的账号：active + 不在冷却 + 本轮未到上限 + 还有空闲并发槽。"""
    now = _now()
    limit = round_limit()
    out = []
    for acc in list_accounts(db):
        if acc.status != "active":
            continue
        if acc.cool_until and acc.cool_until > now:
            continue
        if acc.breaker_until and acc.breaker_until > now:
            continue
        if acc.max_in_flight is not None and acc.max_in_flight < 0:
            continue
        info = _load(acc)
        if not info.get("key"):
            continue
        if int(info.get("round_used") or 0) >= limit:
            continue
        # 并发槽：在途数已达该号上限（单号覆盖 or 全局统一）就不再参与分配。
        # 这就是「一个并发一个账号」的落点：并发超过单号上限时自动摊到多个号。
        if inflight_of(acc.id) >= effective_inflight(acc):
            continue
        out.append(acc)
    return out


def pick(db, *, exclude: set[int] | None = None, session_key: str = "") -> Account | None:
    """选号。优先会话粘性，其次「本轮用量最少 + 有空闲槽」。

    `session_key` 由调用方给出（X-Session-Id 头或首两条消息摘要）。
    粘性命中但该号已满/已冷却/到线时自动落到下一步，不会卡住。
    """
    exclude = exclude or set()
    cands = [a for a in usable(db) if a.id not in exclude]
    if not cands:
        return None
    if session_key:
        want = sticky_get(session_key)
        if want is not None:
            for a in cands:
                if a.id == want:
                    return a
    cands.sort(key=lambda a: (int(_load(a).get("round_used") or 0), a.last_picked_at or datetime.min))
    return cands[0]


def mark_used(db, acc: Account) -> None:
    info = _load(acc)
    info["round_used"] = int(info.get("round_used") or 0) + 1
    info["last_used_at"] = _now().isoformat(timespec="seconds")
    acc.last_picked_at = _now()
    _save(db, acc, info)
    # 到线即解绑粘在这个号上的会话，下一个请求会挑新号 —— 对客户端是无缝换号
    if int(info["round_used"]) >= round_limit():
        sticky_drop_account(acc.id)


def reset_round(db, acc: Account) -> None:
    info = _load(acc)
    info["round_used"] = 0
    _save(db, acc, info)


def reactivate(db, acc: Account) -> Account:
    """登录抓取 / 重新登录成功后显式恢复账号（用户动作，不是自动复活）。"""
    if acc is None or not getattr(acc, "id", None):
        return acc
    with account_lock(acc.id):
        fresh = _fresh(db, acc)
        fresh.status = "active"
        fresh.cool_until = None
        fresh.cool_kind = ""
        fresh.breaker_until = None
        fresh.last_err_msg = ""
        db.add(fresh)
        db.commit()
        return fresh


def reset_all_rounds(db) -> int:
    n = 0
    for acc in list_accounts(db):
        info = _load(acc)
        if int(info.get("round_used") or 0) != 0:
            info["round_used"] = 0
            _save(db, acc, info)
            n += 1
    _STICKY.clear()
    return n


def cooldown(db, acc: Account, minutes: int, reason: str = "") -> None:
    acc.cool_until = _now() + timedelta(minutes=max(1, minutes))
    acc.cool_kind = "soft_rate"
    acc.last_err_at = _now()
    acc.last_err_msg = (reason or "")[:250]
    db.add(acc)
    db.commit()
    sticky_drop_account(acc.id)


def kill(db, acc: Account, reason: str = "") -> None:
    acc.status = "disabled"
    acc.last_err_msg = (reason or "")[:250]
    db.add(acc)
    db.commit()


class _ImportRecordError(ValueError):
    """Safe import classification; never carries record values or DB parameters."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _provided(value) -> bool:
    # Importing an incomplete backup must not erase stored credentials.
    return value is not None and (not isinstance(value, str) or bool(value.strip()))


def _first_nonempty(record: dict, names: tuple[str, ...]) -> str:
    for name in names:
        value = record.get(name)
        if _provided(value):
            return str(value).strip()
    return ""


def upsert(db, record: dict) -> tuple[Account, bool]:
    """Import by platform/email; preserve existing status and fresh credentials."""
    email = str(record.get("email") or "").strip()
    if not email:
        raise _ImportRecordError("missing_identity")
    # Validate before assigning ORM fields: a later good row must never commit
    # a failed row's dirty auth_json. Keep the existing finite number -> int rule.
    balance = None
    if _provided(record.get("balance")):
        try:
            number = float(record["balance"])
            if not math.isfinite(number):
                raise ValueError
            balance = int(number)
        except (TypeError, ValueError, OverflowError):
            raise _ImportRecordError("invalid_balance") from None
    acc = db.execute(
        select(Account).where(Account.platform == PLATFORM, Account.uid == email)
    ).scalar_one_or_none()
    created = acc is None
    if created:
        acc = Account(platform=PLATFORM, uid=email, name=email, auth_json="{}")

    def apply() -> Account:
        fresh = acc if created else _fresh(db, acc)
        info = _load(fresh)
        for key in _CREDENTIAL_KEYS:
            if _provided(record.get(key)):
                info[key] = record[key]
        # Shared raw exports serialize auth_json, not export_record().
        info["email"] = email
        fresh.auth_json = json.dumps(info, ensure_ascii=False)
        if balance is not None:
            fresh.balance_remain = fresh.balance_total = balance
        if created and record.get("status"):
            fresh.status = record["status"]
        db.add(fresh)
        db.commit()
        return fresh

    if created:
        acc = apply()
    else:
        with account_lock(acc.id):
            acc = apply()
    db.refresh(acc)
    return acc, created


def _records_of(text: str) -> list[dict]:
    """One parsing source for Xingchi service and shared async job totals.

    Invalid items retain their logical record position with safe placeholders.
    Async supplies its chunk offset separately; input cannot spoof an error index.
    """
    body = (text or "").strip()
    if not body:
        return []

    def item_of(value, error: str = "invalid_record") -> dict:
        return dict(value) if isinstance(value, dict) else {"__parse_error__": error}

    try:
        parsed = json.loads(body)
    except (ValueError, TypeError, RecursionError):
        parsed = None
    else:
        if isinstance(parsed, dict):
            for name in ("accounts", "items"):
                if isinstance(parsed.get(name), list):
                    return [item_of(row) for row in parsed[name]]
            return [item_of(parsed)]
        if isinstance(parsed, list):
            return [item_of(row) for row in parsed]
        return [item_of(parsed)]

    items = []
    for line in body.splitlines():
        line = line.strip().rstrip(",")
        if not line or line in ("[", "]"):
            continue
        try:
            row = json.loads(line)
        except (ValueError, TypeError, RecursionError):
            items.append(item_of(None, "invalid_json"))
        else:
            items.append(item_of(row))
    return items


def import_batch(db, text: str, *, probe: bool = False,
                 workers: int = 8, on_progress=None, _record_offset: int = 0) -> dict:
    """Import JSON/object/wrapped/JSONL records without network probing.

    probe/workers retain the caller signature; imports never probe upstream.
    """
    items = _records_of(text)
    total = len(items)
    added = updated = failed = 0
    errors: list[str] = []
    if not items:
        return {"ok": False, "added": 0, "updated": 0, "failed": 0,
                "total": 0, "errors": ["没有解析出任何账号记录（应为 JSONL 或 JSON 数组）"]}
    for index, item in enumerate(items, 1):
        position = index + (_record_offset if type(_record_offset) is int and _record_offset >= 0 else 0)
        if "__parse_error__" in item:
            failed += 1
            if len(errors) < 20:
                category = "invalid_json" if item["__parse_error__"] == "invalid_json" else "invalid_record"
                errors.append("第 %d 条格式错误（%s）" % (position, category))
        else:
            try:
                _account, created = import_record(db, item)
                if created:
                    added += 1
                else:
                    updated += 1
            except Exception as exc:  # noqa: BLE001 - isolate every failed row
                failed += 1
                try:
                    db.rollback()
                except Exception:  # noqa: BLE001
                    pass
                if len(errors) < 20:
                    code = exc.code if isinstance(exc, _ImportRecordError) else "import_failed"
                    errors.append("第 %d 条导入失败（%s）" % (position, code))
        if on_progress is not None:
            try:
                on_progress(index, total, "")
            except TypeError:
                try:
                    on_progress(index, total)
                except Exception:  # noqa: BLE001
                    pass
            except Exception:  # noqa: BLE001 - callback failure is not an import failure
                pass
    return {"ok": failed == 0, "added": added, "updated": updated,
            "failed": failed, "total": total, "errors": errors}


def _record_of(item: dict) -> dict:
    """Normalize aliases while retaining upstream account/key-id/key-only input."""
    if not isinstance(item, dict):
        raise _ImportRecordError("invalid_record")
    record = dict(item)
    for name, aliases in (
        ("key", ("key", "upstream_key", "api_key", "apiKey")),
        ("refresh_token", ("refresh_token", "refreshToken")),
        ("access_token", ("access_token", "accessToken")),
    ):
        value = _first_nonempty(record, aliases)
        if value:
            record[name] = value
        else:
            record.pop(name, None)
    email = _first_nonempty(record, ("email", "account", "uid"))
    if not email:
        key_id = record.get("key_id")
        if _provided(key_id):
            email = "xingchi-key-%s" % str(key_id).strip()
        elif record.get("key"):
            # Preserve upstream identity and idempotence; no hash migration here.
            email = "xingchi-key-%s" % record["key"]
        else:
            raise _ImportRecordError("missing_identity")
    record["email"] = email
    return record


def import_record(db, record: dict) -> tuple[Account, bool]:
    """Single safe import boundary shared by service, AccountOps and manual HTTP."""
    try:
        return upsert(db, _record_of(record))
    except Exception as exc:  # noqa: BLE001 - never expose DB exception parameters
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        code = exc.code if isinstance(exc, _ImportRecordError) else "import_failed"
        raise _ImportRecordError(code) from None


def export_record(acc: Account) -> dict:
    info = _load(acc)
    return {
        "email": acc.uid,
        "password": info.get("password"),
        "refresh_token": info.get("refresh_token"),
        "access_token": info.get("access_token"),
        "key": info.get("key"),
        "key_id": info.get("key_id"),
        "group": info.get("group"),
        "group_id": info.get("group_id"),
        "balance": acc.balance_remain,
        "round_used": int(info.get("round_used") or 0),
        "status": acc.status,
    }


# ---------------------------------------------------------------------------
# 边封边蹬（自动补号）
# ---------------------------------------------------------------------------
#: 配置写在 system_settings，控制台「星驰公益站 → 边封边蹬」读写
AUTOFILL_SETTING_KEY = "xingchi:autofill"

_AUTOFILL_DEFAULTS: dict = {
    "enabled": False,          # 默认关：要人工在控制台点开才会自动建号
    "target": 10,              # 维持多少个**真实可用**的号
    "max_per_round": 10,       # 单次最多补几个
    "min_interval_s": 300,     # 两次补号的最小间隔（防止站点清号时无脑刷）
    "cleanup_inactive": True,  # 边封边蹬同时清理被上游停用的号
    "cleanup_mode": "disable", # disable=标停用（可逆）/ delete=直接删
    "last_register_at": 0.0,   # 上次建号时间戳（内部用）
}

_AUTOFILL_LIMITS = {
    "target": (1, 200),
    "max_per_round": (1, 50),
    "min_interval_s": (0, 86400),
}


def _normalize_autofill(cfg: dict) -> dict:
    out = dict(_AUTOFILL_DEFAULTS)
    out.update({k: v for k, v in (cfg or {}).items() if v is not None})
    out["enabled"] = bool(out.get("enabled"))
    for key, (low, high) in _AUTOFILL_LIMITS.items():
        try:
            value = int(out.get(key))
        except (TypeError, ValueError):
            value = _AUTOFILL_DEFAULTS[key]
        out[key] = max(low, min(high, value))
    mode = str(out.get("cleanup_mode") or "disable").strip().lower()
    out["cleanup_mode"] = mode if mode in ("disable", "delete") else "disable"
    out["cleanup_inactive"] = bool(out.get("cleanup_inactive", True))
    try:
        out["last_register_at"] = float(out.get("last_register_at") or 0.0)
    except (TypeError, ValueError):
        out["last_register_at"] = 0.0
    return out


def get_autofill_config(db) -> dict:
    """读「边封边蹬」配置；缺项用默认值补齐，越界值就地纠正。"""
    return _normalize_autofill(_read_setting(db, AUTOFILL_SETTING_KEY))


def set_autofill_config(db, patch: dict) -> dict:
    """改配置（只覆盖传入字段）。控制台改完立刻生效，不用重启。"""
    cfg = get_autofill_config(db)
    for key in _AUTOFILL_DEFAULTS:
        if key in (patch or {}):
            cfg[key] = patch[key]
    cfg = _normalize_autofill(cfg)
    _write_setting(db, AUTOFILL_SETTING_KEY, cfg)
    return cfg


def touch_autofill_register_at(db) -> None:
    """记下「本轮尝试过建号」的时间（节流用，成功失败都记）。"""
    import time as _time

    cfg = get_autofill_config(db)
    cfg["last_register_at"] = _time.time()
    _write_setting(db, AUTOFILL_SETTING_KEY, cfg)


def probe_usability(db, *, timeout: float = 12.0, workers: int = 3) -> dict:
    """真实探活：拿每个 active 号的 key 打一次上游 `/v1/models`。

    `usable()` 只看 DB 字段（status / cool_until / round_used / inflight）——
    账号被上游标成 `USER_INACTIVE` 时它**依然算可用**。补号判断必须用这个函数，
    否则号全废了池子还显示「满员」，永远不会触发补号。
    """
    from concurrent.futures import ThreadPoolExecutor

    from admin.platform.xingchi.core import client as xclient

    accs = [a for a in list_accounts(db) if a.status == "active"]

    def _one(acc):
        info = _load(acc)
        key = info.get("key") or ""
        if not key:
            return acc.id, "no_key"
        try:
            xclient.list_models(key, timeout=timeout)
            return acc.id, "ok"
        except Exception as exc:  # noqa: BLE001
            text = str(exc)
            return acc.id, "inactive" if "USER_INACTIVE" in text else f"error:{text[:60]}"

    if not accs:
        return {"total": 0, "usable": 0, "inactive": 0, "details": {},
                "inactive_ids": [], "no_key_ids": []}
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        results = list(pool.map(_one, accs))
    details: dict = {}
    inactive_ids: list[int] = []
    no_key_ids: list[int] = []
    for acc_id, tag in results:
        details[tag] = details.get(tag, 0) + 1
        if tag == "inactive":
            inactive_ids.append(acc_id)
        elif tag == "no_key":
            no_key_ids.append(acc_id)
    return {
        "total": len(accs),
        "usable": details.get("ok", 0),
        "inactive": details.get("inactive", 0),
        "details": details,
        "inactive_ids": inactive_ids,
        "no_key_ids": no_key_ids,
    }


def cleanup_inactive_accounts(db, account_ids, *, mode: str = "disable") -> dict:
    """清理被上游停用（或压根没有 key）的号。

    `mode="disable"`（默认，可逆）：标 `disabled` + `site_status=banned`，
        `usable()` 立刻不再把它放进候选；
    `mode="delete"`：直接从库里删掉，号池不会越攒越长。

    只动传进来的 id，其它号一个都不碰。
    """
    ids = {int(i) for i in (account_ids or [])}
    if not ids:
        return {"mode": mode, "disabled": 0, "deleted": 0, "accounts": []}
    touched: list[dict] = []
    for acc in list_accounts(db):
        if acc.id not in ids:
            continue
        touched.append({"id": acc.id, "email": acc.uid})
        if mode == "delete":
            db.delete(acc)
            continue
        acc.status = "disabled"
        try:
            info = _load(acc)
            info["site_status"] = "banned"
            info["ban_reason"] = "上游 USER_INACTIVE（边封边蹬探活）"
            acc.auth_json = json.dumps(info, ensure_ascii=False)
        except Exception:  # noqa: BLE001 - 字段坏了也别挡清理
            pass
    db.commit()
    return {
        "mode": mode,
        "disabled": 0 if mode == "delete" else len(touched),
        "deleted": len(touched) if mode == "delete" else 0,
        "accounts": touched,
    }
