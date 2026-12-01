"""移动云 MobileClaw 凭证与账号池。

## 凭证形态（`Account.auth_json`）

```json
{
  "realm": "cn",
  "token": "eyJhbGciOiJSUzI1NiIs...",   // accessToken（RS256 JWT，1 小时）
  "refresh_token": "eyJhbGciOiJIUzI1...", // refreshToken（长期，续期用）
  "expires_at": 1796025223,             // epoch 秒（从 JWT exp 解出）
  "uid": "CIDC-U-3b7afdf0...",          // 移动云用户 id
  "mc_id": "mc-0bzbcw11qqp6o",          // 客户端账号 id
  "user_name": "YDY_138001_ab00",       // 上游形如 YDY_<手机号片段>_<随机串>（已脱敏示例）
  "phone": "138****0000",               // 已脱敏示例：真实文件里是明文号码
  "phone_mask": "138****0000",          // 上游自己回的手机号掩码
  "device_id": "f29cb662-...",          // 续期必需（上游按它绑定设备）
  "ai_provider": "CIDC-RP-48",          // 算力提供方（换节点后会变）
  "pkg": "FREE",                        // 权益档位，决定 pkg-types
  "config_path": "C:/Users/.../config.json",  // 本机登录态来源（写回用）
  "source": "local" | "import" | "refresh"
}
```

## 三个必须守住的口径

1. **`expires_at` 用 `time.time()` 比**，不要 `datetime.utcnow().timestamp()` ——
   后者把 naive UTC 当本地时间转 epoch，东八区凭空多 8 小时，于是每个请求
   都去续一次。这条在 `codearts` 那边已经踩过一次，这里照抄结论。
2. **续期失败不等于号坏了**：网络失败下次还能试；只有上游明确说
   refreshToken 无效才需要用户重新登录。混在一起会把「断网一瞬间」
   变成「整池号被禁用」。
3. **续期成功后要写回客户端**（`inject` / `sync_client`）：客户端的
   refreshToken 是同一份，网关这边续了而客户端那份没更新，客户端下次
   续期就会失败 —— 表现为「网关好好的，客户端掉线了」。
"""
from __future__ import annotations

import base64
import json
import logging
import time
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from admin.models import Account
from admin.security import clean_display_name
from admin.platform.mobileclaw.core import client, crypto, endpoints

logger = logging.getLogger("admin.platform.mobileclaw.accounts")

PLATFORM = endpoints.PLATFORM

#: 额度快照多久算「新鲜」。超过就走后台刷新（列表接口只读快照）。
QUOTA_TTL = 120

#: 提前多少秒续期（留出时钟偏差 + 一次网络往返）
REFRESH_AHEAD_SECONDS = 300

#: 额度归零后的冷却时长。移动云的额度是「活动发放的 token 池」，
#: 明天签到就会补 100 万，所以冷却不宜太长（否则签到领了额度还要等）。
QUOTA_COOL_SECONDS = 900


# ---------------------------------------------------------------------------
# 凭证读写
# ---------------------------------------------------------------------------
def credentials_of(account: Account) -> dict:
    try:
        data = json.loads(account.auth_json or "{}")
    except (ValueError, TypeError):
        data = {}
    return data if isinstance(data, dict) else {}


def realm_of(account: Account) -> str:
    return str(getattr(account, "domain", "") or "cn")


def token_of(data: dict) -> str:
    return str(data.get("token") or data.get("access_token") or "")


def refresh_of(data: dict) -> str:
    return str(data.get("refresh_token") or data.get("refreshToken") or "")


def uid_of(data: dict) -> str:
    return str(data.get("uid") or data.get("userId") or data.get("mc_id") or "")


def name_of(data: dict) -> str:
    return str(data.get("user_name") or data.get("name") or data.get("phone_mask") or "")


def pkg_of(data: dict) -> str:
    """当前账号该用哪个 `pkg-types`（读写都过归一，见 `endpoints.normalize_pkg`）。"""
    return endpoints.pkg_of(str(data.get("pkg") or ""))


def _store(account: Account, data: dict) -> None:
    """把凭证写回账号行（**不改** `status`，那是给 _adopt 用的）。"""
    account.auth_json = json.dumps(data, ensure_ascii=False)
    account.uid = str(data.get("uid") or account.uid or "")
    account.platform = PLATFORM
    account.domain = str(data.get("realm") or "cn")
    if not account.name:
        account.name = clean_display_name(name_of(data)) or account.uid or "MobileClaw"


def jwt_payload(token: str) -> dict:
    """解出 JWT 载荷（**只解码不验签**：我们只用它读 `exp` / `mci`）。"""
    text = str(token or "")
    parts = text.split(".")
    if len(parts) < 2:
        return {}
    raw = parts[1].replace("-", "+").replace("_", "/")
    raw += "=" * (-len(raw) % 4)
    try:
        data = json.loads(base64.b64decode(raw).decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


def expires_at_of(data: dict) -> int:
    """凭证到期时刻（epoch 秒）。优先用库里的，没有就从 JWT 现解。"""
    try:
        value = int(data.get("expires_at") or 0)
    except (TypeError, ValueError):
        value = 0
    if value:
        return value
    payload = jwt_payload(token_of(data))
    try:
        return int(payload.get("exp") or 0)
    except (TypeError, ValueError):
        return 0


def needs_refresh(data: dict) -> bool:
    """凭证是否该续期了（`time.time()`，不是 `datetime.utcnow().timestamp()`）。"""
    expires = expires_at_of(data)
    if not expires:
        return False
    return expires - time.time() < REFRESH_AHEAD_SECONDS


def _credential_from_local(uid: str = "") -> dict | None:
    """读本机客户端当前登录态（读不到返回 None）。

    为什么要先读盘：客户端自己每小时续一次，**它盘上那份永远最新**。
    我们库里那份可能已经过期几分钟，先在盘上碰一下能省一次网络往返，
    也能避免「用旧 refreshToken 续期」这种无谓风险。
    """
    try:
        local = crypto.load()
    except crypto.CredentialError as exc:
        logger.debug("读取本机 MobileClaw 登录态失败 kind=%s: %s", exc.kind, exc.message)
        return None
    except Exception:  # noqa: BLE001 - 客户端目录异常绝不能挡住调用
        logger.debug("读取本机 MobileClaw 登录态异常", exc_info=True)
        return None
    local_uid = str(local.get("userId") or "")
    if uid and local_uid and local_uid != uid:
        # 客户端已经换号登录，盘上那份不属于这个账号
        return None
    return _credential_of_local(local)


def _credential_of_local(local: dict) -> dict:
    data = {
        "realm": "cn",
        "token": str(local.get("token") or ""),
        "refresh_token": str(local.get("refreshToken") or ""),
        "expires_at": expires_at_of({"token": str(local.get("token") or "")}),
        "uid": str(local.get("userId") or ""),
        "mc_id": str(local.get("mcId") or ""),
        "user_name": str(local.get("userName") or ""),
        "phone": str(local.get("phone") or ""),
        "phone_mask": str(local.get("phoneMask") or ""),
        "device_id": str(local.get("deviceId") or ""),
        "ai_provider": str(local.get("aiProvider") or ""),
        "pkg": endpoints.DEFAULT_PKG,
        "inner_staff": bool(local.get("innerStaff")),
        "config_path": str(local.get("_path") or ""),
        "source": "local",
    }
    return data


def _adopt(account: Account, data: dict, db: Session) -> dict:
    """写完凭证后**顺手修状态**：被我们判死的号，凭证一好就恢复。

    只恢复「我们自己判死」的（`last_err_msg` 前缀能对上）；人工禁用的
    保持 disabled —— 否则用户停用的号会被一次后台刷新悄悄复活。
    """
    _store(account, data)
    if account.status == "disabled" and str(account.last_err_msg or "").startswith(
            ("凭证已过期", "续期失败", "登录态被上游拒绝")):
        account.status = "active"
        account.last_err_msg = ""
        account.last_upstream_error = None
        account.err_count = 0
        logger.info("MobileClaw 账号已用本机登录态恢复 acc=%s", account.id)
    try:
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
    return data


def _apply_refresh(account: Account, data: dict, fresh: dict, db: Session) -> dict:
    """把续期响应合并进凭证（只覆盖上游真给了的字段）。"""
    merged = dict(data)
    merged["token"] = str(fresh.get("accessToken") or "")
    merged["refresh_token"] = str(fresh.get("refreshToken") or refresh_of(data))
    merged["expires_at"] = expires_at_of({"token": merged["token"]})
    if fresh.get("mcId"):
        merged["mc_id"] = str(fresh.get("mcId"))
    if fresh.get("phoneMask"):
        merged["phone_mask"] = str(fresh.get("phoneMask"))
    if fresh.get("userSubject") and isinstance(fresh["userSubject"], dict):
        subject = fresh["userSubject"]
        if subject.get("userId"):
            merged["uid"] = str(subject.get("userId"))
        if subject.get("username"):
            merged["user_name"] = str(subject.get("username"))
    provider = fresh.get("aiProvider")
    if isinstance(provider, dict):
        if provider.get("provider"):
            merged["ai_provider"] = str(provider.get("provider"))
        if provider.get("providerType"):
            merged["pkg"] = str(provider.get("providerType"))
    merged["inner_staff"] = bool(fresh.get("innerStaff", merged.get("inner_staff")))
    merged["source"] = merged.get("source") or "refresh"
    merged["refreshed_at"] = int(time.time())
    return _adopt(account, merged, db)


def ensure_token(db: Session, account: Account, *, force: bool = False,
                 sync_client: bool = True) -> dict:
    """拿到一份**可用**的 accessToken。

    顺序（这个顺序本身就是结论）：

    1. 库里还有效、且不在续期窗口内 → 直接用；
    2. 要过期了（或 force）→ **先读盘**：客户端刚续过的话盘上就是最新的，
       采纳它，一次网络都不发；
    3. 盘上也没有更新 → 拿 refreshToken 续期，成功就落库并按需写回客户端；
    4. 续期被拒（refreshToken 无效）→ 标 disabled 并抛 `auth`，
       让用户重新登录客户端；**网络失败不标死**。
    """
    data = credentials_of(account)
    if not token_of(data) and not refresh_of(data):
        # 库里没有：本机客户端可能刚登录过，给一次机会
        local = _credential_from_local()
        if local and (local.get("token") or local.get("refresh_token")):
            return _adopt(account, local, db)
        account.status = "disabled"
        account.last_err_msg = "凭证缺少 token / refreshToken，需要重新导入"
        db.commit()
        raise client.UpstreamError(
            "凭证缺少 token，请在控制台「扫描本机」重新导入",
            status=401, kind="auth", code="no_credential")

    if not force and token_of(data) and not needs_refresh(data):
        return data

    uid = uid_of(data)
    local = _credential_from_local(uid)
    if local and (local.get("token") or local.get("refresh_token")):
        local_exp = expires_at_of(local)
        if local_exp and local_exp > expires_at_of(data) + 5:
            merged = dict(data)
            merged.update({k: v for k, v in local.items() if v})
            logger.info("MobileClaw 采纳客户端更新的登录态 acc=%s", account.id)
            return _adopt(account, merged, db)

    if not refresh_of(data):
        account.status = "disabled"
        account.last_err_msg = "凭证已过期且没有 refreshToken，需重新登录客户端"
        db.commit()
        raise client.UpstreamError(
            "凭证已过期且无 refreshToken，请重新登录客户端后再导入",
            status=401, kind="auth", code="refresh_dead")

    try:
        fresh = client.refresh_token(
            refresh_of(data), device_id=str(data.get("device_id") or ""),
            hostname=crypto.hostname(), mac=crypto.mac_address(),
            os_version=crypto.os_version(), client_version=endpoints.CLIENT_VERSION,
            user_id=str(data.get("uid") or ""),
            ai_provider=str(data.get("ai_provider") or ""),
            account_id=int(account.id or 0))
    except client.UpstreamError as exc:
        if exc.kind == "network":
            # 断网不是「号坏了」：保留凭证，下次还能试
            logger.warning("MobileClaw 续期网络失败 acc=%s: %s", account.id, exc.message)
            return credentials_of(account)
        # 续期被拒：再看一眼盘上（客户端可能刚好自己续上了）
        local = _credential_from_local(uid)
        if local and (local.get("token") or local.get("refresh_token")) \
                and not needs_refresh(local):
            logger.info("MobileClaw 续期被拒但客户端登录态可用，改用它 acc=%s", account.id)
            merged = dict(data)
            merged.update({k: v for k, v in local.items() if v})
            return _adopt(account, merged, db)
        from admin import account_health

        account.last_upstream_error = json.dumps(exc.to_dict(), ensure_ascii=False)[:2000]
        account_health.note_auth_failure(db, account, ("续期失败：%s" % exc.message)[:150])
        db.commit()
        raise client.UpstreamError(
            "凭证已过期且无法续期（%s），请重新登录客户端后再导入" % exc.message,
            status=401, kind="auth", code="refresh_dead",
            detail=str(exc.detail or "")) from exc

    merged = _apply_refresh(account, data, fresh, db)
    if sync_client and str(merged.get("config_path") or ""):
        try:
            write_back_client(merged, account_id=int(account.id or 0))
        except Exception:  # noqa: BLE001 - 写回失败不能挡住本次调用
            logger.debug("MobileClaw 写回客户端失败 acc=%s", account.id, exc_info=True)
    return merged


def write_back_client(data: dict, *, account_id: int = 0) -> dict:
    """把当前凭证写回客户端 `config.json`（先备份）。

    只写 token / refreshToken / mcId / aiProvider —— 其余键保持客户端原样。
    没有 `config_path`（手工导入的号）就直接跳过：**不要**猜路径去覆盖
    别人的客户端。
    """
    path = str(data.get("config_path") or "")
    if not path:
        return {"ok": False, "skipped": True,
                "summary": "该账号来自手工导入，没有本机客户端配置可写回"}
    result = crypto.write_back(path, {
        "token": token_of(data),
        "refreshToken": refresh_of(data),
        "mcId": str(data.get("mc_id") or ""),
        "userId": str(data.get("uid") or ""),
        "aiProvider": str(data.get("ai_provider") or ""),
    })
    if not result.get("changed"):
        return {"ok": True, "skipped": False, "changed": False,
                "summary": "客户端凭证已是最新，无需写回"}
    try:
        note_injected(account_id)
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "path": result.get("path"), "backup": result.get("backup"),
            "changed": True,
            "summary": "已写回客户端（原文件备份为 %s）" % result.get("backup")}


def note_injected(account_id: int) -> None:
    """记录「最近一次注入时间」（面板显示用，失败静默）。"""
    if not account_id:
        return
    try:
        from admin.db import SessionLocal

        with SessionLocal() as db:
            account = db.get(Account, int(account_id))
            if account is None:
                return
            data = credentials_of(account)
            data["injected_at"] = int(time.time())
            account.auth_json = json.dumps(data, ensure_ascii=False)
            db.commit()
    except Exception:  # noqa: BLE001
        logger.debug("记录注入时间失败 acc=%s", account_id, exc_info=True)


# ---------------------------------------------------------------------------
# 额度
# ---------------------------------------------------------------------------
def apply_quota(account: Account, quota: dict) -> None:
    """把额度写回统一列（列表 / 概览 / 选号都读这些列）。"""
    remain = int(quota.get("remain") or 0)
    used = int(quota.get("used") or 0)
    total = int(quota.get("total") or 0) or (remain + used)
    account.balance_remain = remain
    account.balance_total = total
    account.balance_synced_at = datetime.utcnow()
    account.last_sync_at = datetime.utcnow()
    snapshot = snapshot_of(account)
    snapshot.update({
        "unit": "token",
        "quota_kind": "balance",
        "remain": remain,
        "used": used,
        "total": total,
        "expire_time": str(quota.get("expire_time") or ""),
    })
    models = quota.get("models")
    if models is not None:
        # 模型目录是**池级**信息：只有导入 / 手动刷新时才探，
        # 列表接口不探（否则每个号一次大 JSON，翻页就卡）
        snapshot["models"] = int(models or 0)
    account.credits_snapshot = json.dumps(snapshot, ensure_ascii=False)[:20000]


def snapshot_of(account: Account) -> dict:
    try:
        value = json.loads(account.credits_snapshot or "{}")
    except (ValueError, TypeError):
        value = {}
    return value if isinstance(value, dict) else {}


def quota_is_fresh(account: Account) -> bool:
    synced = getattr(account, "balance_synced_at", None) or getattr(
        account, "credits_synced_at", None)
    if synced is None:
        return False
    return (datetime.utcnow() - synced).total_seconds() < QUOTA_TTL


def sync_quota(db: Session, account: Account, *, with_models: bool = False) -> dict:
    """同步额度（可选带一次模型目录计数）。失败不抛，返回 `{ok: False}`。"""
    try:
        data = ensure_token(db, account)
    except client.UpstreamError as exc:
        return {"ok": False, "error": exc.to_dict()}
    try:
        quota = client.fetch_credits(token_of(data), realm=realm_of(account),
                                     account_id=int(account.id or 0))
    except client.UpstreamError as exc:
        account.last_err_msg = str(exc.message or "")[:250]
        account.last_upstream_error = json.dumps(exc.to_dict(), ensure_ascii=False)[:2000]
        if exc.kind == "auth":
            from admin import account_health

            account_health.note_auth_failure(db, account, str(exc.message or "")[:150])
        db.commit()
        return {"ok": False, "error": exc.to_dict()}

    if with_models:
        try:
            quota["models"] = len(client.fetch_model_list(
                token_of(data), realm=realm_of(account),
                account_id=int(account.id or 0)))
        except client.UpstreamError:
            quota.setdefault("models", 0)
    apply_quota(account, quota)
    if int(account.balance_remain or 0) <= 0:
        # 额度是活动发放的 token；发完就得等明天签到，先冷却避免白撞 429
        account.cool_until = datetime.utcnow() + timedelta(seconds=QUOTA_COOL_SECONDS)
        account.cool_kind = "quota"
    else:
        if str(getattr(account, "cool_kind", "") or "") == "quota":
            account.cool_until = None
            account.cool_kind = ""
        if str(account.status or "") == "disabled" \
                and str(getattr(account, "cool_kind", "") or "") != "manual_disabled":
            account.status = "active"
    from admin import account_health

    account_health.clear_auth_failure(account)
    db.commit()
    return {"ok": True, "quota": quota}


# ---------------------------------------------------------------------------
# 账号池
# ---------------------------------------------------------------------------
def accounts_for(db: Session, realm: str = "") -> list[Account]:
    query = db.query(Account).filter(Account.platform == PLATFORM)
    if realm:
        query = query.filter(Account.domain == realm)
    return query.order_by(Account.id.asc()).all()


def select(db: Session, realm: str = "", mark_picked: bool = False) -> Account | None:
    from admin.platform import shared

    account = shared.select_account(db, storage=PLATFORM, realm=realm,
                                   min_balance=0)
    if account is not None and mark_picked:
        account.last_picked_at = datetime.utcnow()
        db.commit()
    return account


def _upsert(db: Session, data: dict, *, name: str = "") -> tuple[Account, bool]:
    """按 uid 落库（存在则更新凭证，不存在则新建）。"""
    uid = uid_of(data)
    account = None
    if uid:
        account = (db.query(Account)
                   .filter(Account.platform == PLATFORM, Account.uid == uid)
                   .first())
    created = account is None
    if account is None:
        account = Account(platform=PLATFORM)
        if name:
            account.name = clean_display_name(name)
    elif name:
        account.name = clean_display_name(name)
    _store(account, data)
    if created:
        db.add(account)
        db.flush()
    return account, created


def import_record(db: Session, record: dict) -> dict:
    """导入一条记录（导出文件的单条 / 手工粘贴的对象）。

    接受两种写法：
      * 网关导出格式：`{"name","uid","credential":{token,refresh_token,...}}`
      * 裸凭证：`{"token": "...", "refresh_token": "..."}`
    """
    if not isinstance(record, dict):
        raise ValueError("记录必须是对象")
    payload = record.get("credential") if isinstance(record.get("credential"), dict) else record
    token = token_of(payload)
    refresh = refresh_of(payload)
    if not token and not refresh:
        raise ValueError("缺少 token / refresh_token（两者至少一个）")
    data = {
        "realm": str(payload.get("realm") or "cn"),
        "token": token,
        "refresh_token": refresh,
        "expires_at": int(payload.get("expires_at") or payload.get("expiresAt") or 0),
        "uid": str(payload.get("uid") or payload.get("userId") or ""),
        "mc_id": str(payload.get("mc_id") or payload.get("mcId") or ""),
        "user_name": str(payload.get("user_name") or payload.get("userName") or ""),
        "phone": str(payload.get("phone") or ""),
        "phone_mask": str(payload.get("phone_mask") or payload.get("phoneMask") or ""),
        "device_id": str(payload.get("device_id") or payload.get("deviceId") or ""),
        "ai_provider": str(payload.get("ai_provider")
                           or payload.get("aiProvider") or ""),
        "pkg": str(payload.get("pkg") or endpoints.DEFAULT_PKG),
        "config_path": str(payload.get("config_path") or ""),
        "source": str(payload.get("source") or "import"),
    }
    if not data["expires_at"] and data["token"]:
        data["expires_at"] = expires_at_of(data)
    if not data["uid"]:
        payload_jwt = jwt_payload(data["token"] or data["refresh_token"])
        data["uid"] = str(payload_jwt.get("uid") or payload_jwt.get("sub") or "")
        data["mc_id"] = data["mc_id"] or str(payload_jwt.get("mci") or "")
        data["ai_provider"] = data["ai_provider"] or str(payload_jwt.get("aip") or "")
    if isinstance(payload.get("aiProvider"), dict):
        data["ai_provider"] = str(payload["aiProvider"].get("provider")
                                 or data["ai_provider"])

    account, created = _upsert(db, data, name=str(record.get("name") or ""))
    result = {"account_id": account.id, "uid": account.uid,
              "name": account.name, "created": created}
    try:
        sync = sync_quota(db, account)
        result["quota"] = sync.get("quota")
        result["quota_ok"] = bool(sync.get("ok"))
        if not sync.get("ok"):
            result["error"] = (sync.get("error") or {}).get("message")
    except Exception as exc:  # noqa: BLE001 - 额度失败不影响导入
        result["error"] = str(exc)[:160]
        db.rollback()
    return result


def import_local(db: Session) -> dict:
    """从本机客户端登录态导入（**主路径**：不需要用户粘贴任何东西）。"""
    try:
        local = crypto.load()
    except crypto.CredentialError as exc:
        return {"ok": False, "imported": 0, "error": exc.message,
                "kind": exc.kind, "detail": exc.detail}
    data = _credential_of_local(local)
    if not data.get("token") and not data.get("refresh_token"):
        return {"ok": False, "imported": 0,
                "error": "客户端登录态里没有 token，请先在 MobileClaw 里登录",
                "kind": "no_login"}
    account, created = _upsert(db, data, name=name_of(data))
    try:
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        raise
    sync = sync_quota(db, account, with_models=True)
    return {"ok": True, "imported": 1, "created": created,
            "account": {
                "id": account.id, "name": account.name, "uid": account.uid,
                "mc_id": data.get("mc_id"), "phone_mask": data.get("phone_mask"),
                "has_refresh": bool(data.get("refresh_token")),
                "config_path": data.get("config_path"),
                "expires_at": expires_at_of(data) or None,
            },
            "quota": sync.get("quota"),
            "quota_ok": bool(sync.get("ok")),
            "error": (sync.get("error") or {}).get("message") if not sync.get("ok") else ""}


def import_batch(db: Session, text: str, *, probe: bool = True,
                 on_progress=None) -> dict:
    """批量导入（导出文件 / JSON 数组 / JSONL）。"""
    import re

    items: list[dict] = []
    text = (text or "").strip()
    if not text:
        return {"ok": False, "added": 0, "updated": 0, "errors": ["内容为空"]}
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            if isinstance(parsed.get("accounts"), list):
                items = [row for row in parsed["accounts"] if isinstance(row, dict)]
            elif isinstance(parsed.get("items"), list):
                items = [row for row in parsed["items"] if isinstance(row, dict)]
            else:
                items = [parsed]
        elif isinstance(parsed, list):
            items = [row for row in parsed if isinstance(row, dict)]
    except ValueError:
        for line in re.split(r"[\r\n]+", text):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                items.append(row)

    added = updated = 0
    errors: list[str] = []
    total = len(items)
    refresh_ids: list[int] = []
    for index, item in enumerate(items, start=1):
        try:
            payload = item.get("credential") if isinstance(item.get("credential"), dict) else item
            token = token_of(payload)
            refresh = refresh_of(payload)
            if not token and not refresh:
                errors.append("第 %d 条缺少 token / refresh_token" % index)
                continue
            data = {
                "realm": str(payload.get("realm") or "cn"),
                "token": token,
                "refresh_token": refresh,
                "expires_at": int(payload.get("expires_at")
                                  or payload.get("expiresAt") or 0),
                "uid": str(payload.get("uid") or payload.get("userId") or ""),
                "mc_id": str(payload.get("mc_id") or payload.get("mcId") or ""),
                "user_name": str(payload.get("user_name")
                                 or payload.get("userName") or ""),
                "phone": str(payload.get("phone") or ""),
                "phone_mask": str(payload.get("phone_mask")
                                  or payload.get("phoneMask") or ""),
                "device_id": str(payload.get("device_id")
                                 or payload.get("deviceId") or ""),
                "ai_provider": str(payload.get("ai_provider")
                                   or payload.get("aiProvider") or ""),
                "pkg": str(payload.get("pkg") or endpoints.DEFAULT_PKG),
                "config_path": str(payload.get("config_path") or ""),
                "source": "import",
            }
            if not data["expires_at"]:
                data["expires_at"] = expires_at_of(data)
            if not data["uid"]:
                claim = jwt_payload(data["token"] or data["refresh_token"])
                data["uid"] = str(claim.get("uid") or claim.get("sub") or "")
                data["mc_id"] = data["mc_id"] or str(claim.get("mci") or "")
            account, created = _upsert(db, data, name=str(item.get("name") or ""))
            if created:
                added += 1
                refresh_ids.append(int(account.id or 0))
            else:
                updated += 1
        except Exception as exc:  # noqa: BLE001 - 单条失败不影响整批
            errors.append("第 %d 条：%s" % (index, str(exc)[:120]))
            db.rollback()
        if on_progress and total:
            try:
                on_progress(index, total)
            except Exception:  # noqa: BLE001
                pass
    try:
        db.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        errors.append("收尾提交失败：%s" % str(exc)[:160])
    if refresh_ids:
        try:
            from admin.platform import shared as _shared

            # 新建的号排队后台补刷额度（列表接口只读快照，不等上游）
            _shared.schedule_import_refresh(PLATFORM, refresh_ids)
        except Exception:  # noqa: BLE001 - 补刷排队失败不影响导入结果
            logger.debug("排队补刷失败", exc_info=True)
    return {"ok": True, "added": added, "updated": updated,
            "total": total, "probe": probe, "errors": errors[:50]}


def export_accounts(db: Session, ids=None) -> dict:
    """导出（**含完整凭证**，可再次导入；请按密钥对待）。"""
    rows = accounts_for(db)
    if ids:
        wanted = {int(i) for i in ids}
        rows = [row for row in rows if int(row.id) in wanted]
    out = []
    for account in rows:
        data = credentials_of(account)
        out.append({
            "name": account.name,
            "uid": account.uid,
            "realm": realm_of(account),
            "credential": data,
            "status": account.status,
            "balance_remain": int(account.balance_remain or 0),
            "balance_total": int(account.balance_total or 0),
        })
    return {"format": "miraihub.mobileclaw.v1", "platform": PLATFORM,
            "exported_at": datetime.utcnow().isoformat() + "Z",
            "accounts": out}


def public_view(account: Account, *, quota: dict | None = None) -> dict:
    """给前端的视图（**不含 token**）。"""
    data = credentials_of(account)
    snapshot = snapshot_of(account)
    models = (quota or {}).get("models")
    if models is None:
        models = snapshot.get("models")
    return {
        "id": account.id,
        # 前端按账号归属平台选接口（刷新 / 删除 / 禁用）。少了它，
        # 一律退回 WorkBuddy 的 `/api/accounts/*`，报「账号凭证缺少 auth」。
        "platform": PLATFORM,
        "name": account.name,
        "uid": account.uid,
        "realm": realm_of(account),
        "status": getattr(account, "status", "") or "",
        "balance_remain": int(getattr(account, "balance_remain", 0) or 0),
        "balance_total": int(getattr(account, "balance_total", 0) or 0),
        "quota_kind": "token",
        "quota_live": bool(quota),
        "models": int(models or 0),
        "mc_id": str(data.get("mc_id") or ""),
        "phone_mask": str(data.get("phone_mask") or ""),
        "user_name": name_of(data),
        "pkg": pkg_of(data),
        "ai_provider": str(data.get("ai_provider") or ""),
        "credential_expires_at": expires_at_of(data) or None,
        "has_refresh": bool(refresh_of(data)),
        "config_path": str(data.get("config_path") or ""),
        "source": str(data.get("source") or ""),
        "created_at": account.created_at.isoformat() if account.created_at else None,
        "last_used_at": account.last_used_at.isoformat() if account.last_used_at else None,
        "last_sync_at": account.last_sync_at.isoformat() if account.last_sync_at else None,
        "cool_until": account.cool_until.isoformat()
        if getattr(account, "cool_until", None) else None,
        "cool_kind": str(getattr(account, "cool_kind", "") or ""),
        "last_err_msg": str(getattr(account, "last_err_msg", "") or ""),
    }


def summarize(rows: list[dict]) -> dict:
    active = sum(1 for row in rows if row.get("status") == "active")
    return {
        "total": len(rows),
        "active": active,
        "disabled": len(rows) - active,
        "balance_remain": sum(int(row.get("balance_remain") or 0) for row in rows),
        "balance_total": sum(int(row.get("balance_total") or 0) for row in rows),
    }


def model_catalog_of(db: Session, realm: str = "") -> dict:
    """`{模型名: [pkgTypes]}` —— 供 `client.pkg_candidates()` 用（失败返回空）。"""
    account = select(db, realm)
    if account is None:
        return {}
    try:
        data = ensure_token(db, account, sync_client=False)
        rows = client.fetch_model_list(token_of(data), realm=realm,
                                       account_id=int(account.id or 0))
    except Exception:  # noqa: BLE001 - 目录拿不到就用兜底顺序
        return {}
    out: dict = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("modelName") or "")
        if name:
            out[name] = list(row.get("pkgTypes") or [])
    return out
