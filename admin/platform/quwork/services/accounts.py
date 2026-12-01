"""QuWork 凭证与账号池。

## 一个账号有两套凭证（这是本平台最大的特点）

| 字段 | 用途 | 必需 |
|---|---|---|
| `token`（`sk-…`） | `/v1/*` 模型调用 | 是 |
| `access_token` | `/api/user/*` 签到、积分、身份 | 否（签到才需要） |

两套都能单独存在：只有 key 也能转发；只有账号令牌不能调模型。所以
`import_record` 允许两种都传，`checkin` 遇到没有 `access_token` 的号时
返回**明确原因**而不是抛异常（前端据此提示「去绑账号令牌」）。

## 额度口径

上游给的是**美元**：`hard_limit_usd`（浮点）与 `total_usage`（**0.01 美元**）。
账号表的 `balance_remain` / `balance_total` 是整数列，所以统一存**美分**
（`usd × 100`）。前端看到的「额度」就是分，换成美元除以 100 —— 这样不会
出现「1067.58 被写成 1067」的静默截断。
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from datetime import datetime

from sqlalchemy.orm import Session

from admin.models import Account
from admin.platform.quwork.core import client, endpoints

logger = logging.getLogger("admin.platform.quwork.accounts")
PLATFORM = endpoints.PLATFORM

#: 额度快照新鲜窗口（秒）。TTL 内直接读快照，避免列表接口打上游。
QUOTA_TTL = 120
#: 账号令牌提前多少秒续期
REFRESH_AHEAD_SECONDS = 600


# ---------------------------------------------------------------------------
# 凭证读写
# ---------------------------------------------------------------------------
def credentials_of(account: Account) -> dict:
    try:
        data = json.loads(account.auth_json or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def token_of(data: dict) -> str:
    """模型调用用的 API Key。"""
    return str(data.get("token") or data.get("api_key") or "")


def access_token_of(data: dict) -> str:
    """账号后端用的用户令牌（签到 / 积分）。"""
    return str(data.get("access_token") or "")


def realm_of(account: Account) -> str:
    return str(getattr(account, "domain", "") or "")


def mask_key(value: str, keep: int = 6) -> str:
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= keep * 2:
        return text[:keep] + "***"
    return text[:keep] + "*" * 8 + text[-4:]


def key_identity(key: str) -> str:
    return "qw-" + hashlib.sha256(str(key or "").encode()).hexdigest()[:12]


def ensure_token(db: Session, account: Account) -> dict:
    """确认这个号有可用的 API Key。

    QuWork 的 `sk-…` **没有过期时间**（它不是 OAuth 令牌），所以这里不做
    续期 —— 只把「空 key」这种必然失败的号提前挡住，别等上游回 401 再冷却。
    """
    data = credentials_of(account)
    if not token_of(data):
        raise client.UpstreamError(
            "账号缺少 API Key（sk-…），请重新导入或粘贴凭证",
            status=401, kind="auth")
    return data


def access_token_valid(data: dict) -> bool:
    token = access_token_of(data)
    if not token:
        return False
    expires = int(data.get("access_expires_at") or 0)
    if not expires:
        return True
    # 客户端返回的 expire 可能是秒或毫秒；按位数判断，别把 1.7e12 当秒
    now = time.time()
    return expires - now > REFRESH_AHEAD_SECONDS if expires < 10 ** 11 \
        else expires / 1000.0 - now > REFRESH_AHEAD_SECONDS


def store_account_token(db: Session, account: Account, payload: dict, *,
                        phone: str = "", nickname: str = "") -> dict:
    """把登录/粘贴得到的账号令牌写进 `auth_json`。"""
    data = credentials_of(account)
    data["access_token"] = str(payload.get("token") or "")
    expire = payload.get("expire")
    data["access_expires_at"] = int(expire) if expire else 0
    user = payload.get("user") if isinstance(payload.get("user"), dict) else {}
    if phone:
        data["phone"] = phone
    elif user.get("phone"):
        data["phone"] = str(user.get("phone"))
    if nickname:
        data["nickname"] = nickname
    elif user.get("nickname") or user.get("name"):
        data["nickname"] = str(user.get("nickname") or user.get("name"))
    if user.get("id"):
        data["user_id"] = str(user.get("id"))
    account.auth_json = json.dumps(data, ensure_ascii=False)
    if not account.uid:
        account.uid = key_identity(token_of(data))
    db.commit()
    return data


def ensure_access_token(db: Session, account: Account, *,
                        force: bool = False) -> str:
    """取一个**可用**的账号令牌；缺失或过期时用 refresh 续一次。

    没有账号令牌不算错误 —— 返回空串，由调用方决定怎么说（签到会回
    `supported=False` + 原因）。
    """
    data = credentials_of(account)
    token = access_token_of(data)
    if not token:
        return ""
    if not force and access_token_valid(data):
        return token
    try:
        fresh = client.refresh_user_token(token, account_id=int(account.id or 0))
    except client.UpstreamError as exc:
        logger.info("QuWork 账号令牌续期失败 acc=%s：%s", account.id, exc.message[:120])
        return "" if exc.kind == "auth" else token
    new_token = str(fresh.get("token") or "")
    if not new_token:
        return token
    store_account_token(db, account, fresh)
    return new_token


# ---------------------------------------------------------------------------
# 额度
# ---------------------------------------------------------------------------
def quota_is_fresh(account: Account) -> bool:
    synced = getattr(account, "credits_synced_at", None)
    if synced is None:
        return False
    return (datetime.utcnow() - synced).total_seconds() < QUOTA_TTL


def snapshot_of(account: Account) -> dict:
    try:
        snap = json.loads(account.credits_snapshot or "{}")
    except (ValueError, TypeError):
        snap = {}
    return snap if isinstance(snap, dict) else {}


def apply_billing(account: Account, billing: dict) -> None:
    """美元额度 → 美分整数列（**不能直接写浮点**，整数列会静默截断）。"""
    remain_cents = int(round(float(billing.get("remain_usd") or 0) * 100))
    total_cents = int(round(float(billing.get("total_usd") or 0) * 100))
    account.balance_remain = remain_cents
    account.balance_total = total_cents
    account.credits_synced_at = datetime.utcnow()
    account.balance_synced_at = datetime.utcnow()
    account.last_sync_at = datetime.utcnow()
    account.credits_snapshot = json.dumps(billing, ensure_ascii=False)[:20000]


def sync_quota(db: Session, account: Account, *, with_self: bool = True) -> dict:
    """刷新额度（+ 可选：账号积分/手机号）。"""
    data = ensure_token(db, account)
    token = token_of(data)
    try:
        billing = client.fetch_billing(token, account_id=int(account.id or 0))
    except client.UpstreamError as exc:
        return {"ok": False, "error": exc.to_dict()}
    apply_billing(account, billing)
    result = {"ok": True, "billing": billing}

    if with_self and access_token_of(data):
        access = ensure_access_token(db, account)
        if access:
            try:
                me = client.fetch_self(access, account_id=int(account.id or 0))
                _apply_self(account, me)
                result["self"] = {"points": account_points(account)}
            except client.UpstreamError as exc:
                logger.info("QuWork /api/user/self 失败 acc=%s：%s",
                            account.id, exc.message[:120])
                result["self_error"] = exc.message[:120]
    db.commit()
    return result


def _apply_self(account: Account, me: dict) -> None:
    """把 `/api/user/self` 写回（积分 / 手机号 / 昵称）。"""
    data = credentials_of(account)
    points = _points_of(me)
    if points is not None:
        data["points"] = int(points)
    for source, key in (("phone", "phone"), ("nickname", "nickname"),
                        ("name", "nickname"), ("id", "user_id")):
        value = me.get(source)
        if value in (None, ""):
            continue
        data.setdefault(key, str(value))
    account.auth_json = json.dumps(data, ensure_ascii=False)
    account.last_sync_at = datetime.utcnow()


def _points_of(me: dict) -> int | None:
    """从 self 里取积分。字段名各版本不一，按可信度逐个试。"""
    for key in ("points", "point", "credits", "balance", "score"):
        value = me.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return int(value)
    user = me.get("user")
    if isinstance(user, dict):
        return _points_of(user)
    return None


def account_points(account: Account) -> int:
    return int(credentials_of(account).get("points") or 0)


# ---------------------------------------------------------------------------
# 账号池
# ---------------------------------------------------------------------------
def accounts_for(db: Session, realm: str = "") -> list[Account]:
    query = db.query(Account).filter(Account.platform == PLATFORM)
    if realm:
        query = query.filter(Account.domain == realm)
    return query.order_by(Account.id.asc()).all()


def select(db: Session, realm: str = "", mark_picked: bool = False) -> Account | None:
    """最简单的选号（网关热路径用 `shared.select_account`，这里只给管理接口）。"""
    now = datetime.utcnow()
    for account in accounts_for(db, realm):
        if (getattr(account, "status", "") or "") != "active":
            continue
        cool = getattr(account, "cool_until", None)
        if cool and cool > now:
            continue
        if mark_picked:
            account.last_used_at = now
            db.commit()
        return account
    return None


def public_view(account: Account, *, quota: dict | None = None) -> dict:
    """给前端的视图（**不含任何完整令牌**）。"""
    data = credentials_of(account)
    snap = quota or snapshot_of(account)
    return {
        "id": account.id,
        "name": account.name,
        "uid": account.uid,
        "realm": realm_of(account),
        "status": getattr(account, "status", "") or "",
        "api_key": mask_key(token_of(data)),
        "base_url": str(data.get("base_url") or endpoints.LLM_BASE + "/v1"),
        "balance_remain": int(getattr(account, "balance_remain", 0) or 0),
        "balance_total": int(getattr(account, "balance_total", 0) or 0),
        "remain_usd": round(float(getattr(account, "balance_remain", 0) or 0) / 100.0, 2),
        "total_usd": round(float(getattr(account, "balance_total", 0) or 0) / 100.0, 2),
        "points": account_points(account),
        "phone": str(data.get("phone") or ""),
        "has_access_token": bool(access_token_of(data)),
        "checkin_ready": bool(access_token_of(data)),
        "quota_live": bool(snap),
        "billing": snap if isinstance(snap, dict) else {},
        "last_sync_at": account.last_sync_at.isoformat()
        if account.last_sync_at else None,
    }


def summarize(rows: list[dict]) -> dict:
    total = len(rows)
    active = sum(1 for r in rows if r.get("status") == "active")
    return {
        "total": total,
        "active": active,
        "disabled": total - active,
        "balance_remain": sum(int(r.get("balance_remain") or 0) for r in rows),
        "balance_total": sum(int(r.get("balance_total") or 0) for r in rows),
        "points": sum(int(r.get("points") or 0) for r in rows),
        "checkin_ready": sum(1 for r in rows if r.get("checkin_ready")),
    }


# ---------------------------------------------------------------------------
# 导入 / 导出
# ---------------------------------------------------------------------------
def _upsert(db: Session, record: dict) -> tuple[Account, bool]:
    key = str(record.get("token") or record.get("api_key") or "")
    if not key:
        raise ValueError("凭证缺少 token（QuWork 的 sk-… API Key）")
    uid = str(record.get("uid") or key_identity(key))
    existing = (db.query(Account)
                .filter(Account.platform == PLATFORM, Account.uid == uid)
                .first())
    created = existing is None
    if created:
        existing = Account(platform=PLATFORM, uid=uid, status="active")
        db.add(existing)
    data = credentials_of(existing) if not created else {}
    data["token"] = key
    data["uid"] = uid
    if record.get("access_token"):
        data["access_token"] = str(record["access_token"])
    if record.get("phone"):
        data["phone"] = str(record["phone"])
    if record.get("base_url"):
        data["base_url"] = str(record["base_url"])
    if record.get("env"):
        data["env"] = str(record["env"])
    if record.get("version"):
        data["version"] = str(record["version"])
    if record.get("points") is not None:
        data["points"] = int(record.get("points") or 0)
    existing.auth_json = json.dumps(data, ensure_ascii=False)
    existing.name = str(record.get("name") or existing.name
                        or "QuWork %s" % str(key)[-4:])
    existing.domain = str(record.get("realm") or existing.domain or "")
    existing.status = "active"
    existing.last_sync_at = datetime.utcnow()
    db.commit()
    db.refresh(existing)
    return existing, created


def import_record(db: Session, record: dict) -> tuple[Account, bool]:
    """导入一条凭证。返回 `(账号, 是否新建)`。"""
    if not isinstance(record, dict):
        raise ValueError("凭证必须是对象")
    return _upsert(db, record)


def import_local(db: Session) -> dict:
    """把本机客户端里的 Key 全部导入（幂等：同一个 key 只更新不重复插入）。"""
    from admin.platform.quwork.services import scan

    candidates = scan.import_candidates()
    imported: list[dict] = []
    errors: list[str] = []
    for candidate in candidates:
        try:
            account, created = _upsert(db, candidate)
            imported.append({"id": account.id, "name": account.name,
                             "created": created,
                             "api_key": mask_key(candidate["token"])})
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc)[:160])
    ok = bool(imported)
    return {
        "ok": ok,
        "imported": len(imported),
        "scanned": len(candidates),
        "created": sum(1 for row in imported if row["created"]),
        "updated": sum(1 for row in imported if not row["created"]),
        "items": imported,
        "errors": errors,
        "reason": "" if ok else ("no_plain_credential" if not candidates else
                                 "import_failed"),
        "hint": "" if ok else ("没读到 API Key：在客户端设置里填一次，"
                               "或到「导入」里直接粘贴 sk-…"),
    }


def export_accounts(db: Session, ids=None) -> dict:
    """导出（含明文密钥，调用方负责 `export_guard` 脱敏）。"""
    rows = accounts_for(db)
    if ids:
        wanted = {int(i) for i in ids}
        rows = [row for row in rows if int(row.id) in wanted]
    accounts = []
    for account in rows:
        data = credentials_of(account)
        accounts.append({
            "id": account.id,
            "name": account.name,
            "uid": account.uid,
            "platform": PLATFORM,
            "realm": realm_of(account),
            "token": token_of(data),
            "access_token": access_token_of(data),
            "phone": str(data.get("phone") or ""),
            "points": account_points(account),
            "status": account.status,
            "balance_remain": account.balance_remain,
            "balance_total": account.balance_total,
        })
    return {"format": "backup", "platform": PLATFORM, "exported_at":
            datetime.utcnow().isoformat() + "Z", "accounts": accounts,
            "count": len(accounts)}


def stats(db: Session) -> dict:
    views = [public_view(row) for row in accounts_for(db)]
    return summarize(views)
