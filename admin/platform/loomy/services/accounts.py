"""Loomy 凭证与账号池。

## 凭证形态

`<configRoot>/userData/auth-session.json`（明文）：

```json
{"session": "...", "userid": "...", "phone": "...", "updatedAt": 1793...}
```

存进 `Account.auth_json` 后归一成：

```json
{"realm": "cn", "token": "<session>", "uid": "<userid>",
 "phone": "...", "expires_at": 0}
```

`expires_at = 0` 表示「上游不告诉我们有效期」—— Loomy 确实没有。

## 额度怎么算

Loomy **没有额度接口**，计费信息在每轮对话的 `usage.points_consumed`。
所以：
  * `balance_total` 存**累计消耗**（本网关记账）
  * 没有「剩余额度」概念 —— 不要伪造一个数字

`public_view` 里明确标注 `quota_kind = "metered"`，
前端据此显示「已用 N points」而不是「剩余 N」。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from admin.models import Account
from admin.security import clean_display_name
from admin.platform.loomy.core import client, endpoints

logger = logging.getLogger("admin.platform.loomy.accounts")
PLATFORM = endpoints.PLATFORM
QUOTA_TTL = 60

#: 「账号 × 模型」能力快照的保鲜期（秒）。
#:
#: 上游的模型目录是**按号**的：实测同一个池子里 10 个号只有
#: `spark-x2.6-*`，只有 1 个号有 `DeepSeek-V4.1-Flash`。而 Loomy 对
#: 「这个号没有这个模型」**不报错**，而是用默认模型冒充回包 —— 于是网关
#: 只能「连上去 → 等首帧 → 发现回包 model 不对 → 换号」，每个错号白等
#: 一次首包（实测 3~40 秒）。缓存这张表就是为了**在建连之前**把错号排掉。
#:
#: 30 分钟：上游改目录不频繁，但也不能永久缓存（活动送的号会变）。
MODEL_TTL_SECONDS = 1800
#: 402（积分不足）的号冷却多久。Loomy 的当日额度**每天重置**，
#: 10 分钟后重试一次足以发现「是不是刚好跨天了」，又不至于空转。
QUOTA_COOL_SECONDS = 600


def credentials_of(account: Account) -> dict:
    try:
        data = json.loads(account.auth_json or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def token_of(data: dict) -> str:
    return str(data.get("token") or data.get("session") or "")


def realm_of(account: Account) -> str:
    return str(getattr(account, "domain", "") or "cn")


def quota_is_fresh(account: Account) -> bool:
    synced = getattr(account, "credits_synced_at", None)
    if synced is None:
        return False
    return (datetime.utcnow() - synced).total_seconds() < QUOTA_TTL


# ---------------------------------------------------------------------------
# 「账号 × 模型」能力快照
#
# 存进 `Account.credits_snapshot` 的 JSON（键 `model_ids` / `models_synced_at`），
# 不新开表：这张表只有几十行、只由本次新增的 sync_models 写，
# 用现有字段既不用迁移，也不会和 `apply_quota` 的合并逻辑打架。
# ---------------------------------------------------------------------------
def _snapshot_of(account: Account) -> dict:
    try:
        snapshot = json.loads(getattr(account, "credits_snapshot", "") or "{}")
    except (ValueError, TypeError):
        return {}
    return snapshot if isinstance(snapshot, dict) else {}


def model_ids_of(account: Account) -> set[str]:
    """这个号**实测能用**的模型 id 集合（没同步过 = 空集）。

    空集 ≠ 「什么都不能用」，而是「不知道」—— 调用方必须区分这两种情况，
    否则第一次部署就会把所有号都排掉。判断「知不知道」用
    `models_synced_at()`。
    """
    ids = _snapshot_of(account).get("model_ids")
    if not isinstance(ids, list):
        return set()
    return {str(item).strip() for item in ids if str(item or "").strip()}


def models_synced_at(account: Account) -> float:
    """能力快照的写入时刻（unix 秒；0 = 从没同步过）。"""
    try:
        return float(_snapshot_of(account).get("models_synced_at") or 0)
    except (TypeError, ValueError):
        return 0.0


def models_snapshot_fresh(account: Account,
                          ttl: float = MODEL_TTL_SECONDS) -> bool:
    stamp = models_synced_at(account)
    return bool(stamp) and (time.time() - stamp) < ttl


def remember_models(account: Account, model_ids) -> None:
    """把一次 `/models` 的真实结果写进快照（**不提交**，由调用方 commit）。"""
    snapshot = _snapshot_of(account)
    clean = []
    for item in model_ids or []:
        text = str(item or "").strip()
        if text and text not in clean:
            clean.append(text)
    snapshot["model_ids"] = clean[:200]
    snapshot["models"] = len(clean)
    snapshot["models_synced_at"] = int(time.time())
    account.credits_snapshot = json.dumps(snapshot, ensure_ascii=False)[:20000]


def forget_model(account: Account, model: str) -> bool:
    """从快照里删掉一个模型（上游静默替换时调用）。

    返回是否真的删掉了 —— 用于判断「这次失败有没有带来新知识」，
    没有新知识就不必再写库。
    """
    text = str(model or "").strip()
    if not text:
        return False
    snapshot = _snapshot_of(account)
    ids = snapshot.get("model_ids")
    if not isinstance(ids, list):
        return False
    remaining = [item for item in ids if str(item or "").strip() != text]
    if len(remaining) == len(ids):
        return False
    snapshot["model_ids"] = remaining
    snapshot["models"] = len(remaining)
    snapshot["models_synced_at"] = int(time.time())
    account.credits_snapshot = json.dumps(snapshot, ensure_ascii=False)[:20000]
    return True


def sync_models(db: Session, *, realm: str = "", account_ids=None,
                workers: int = 8, limit: int | None = None) -> dict:
    """逐号拉一次 `/models`，把**真实目录**写进能力快照。

    为什么要逐号拉（而不是像「模型数」那样整池拉一次）：模型目录是
    **按号**的 —— 同一个池子里有的号只有 `spark-x2.6-*`，有的号有全套
    `DeepSeek-V4.1-Flash`。只拉一次等于拿一个号的能力代表整池，
    请求就会持续被派到根本不能服务的号上。

    `/models` 不消耗积分，代价只有 RTT；池子几十个号时按 8 并发跑。
    每个线程独立 Session（SQLAlchemy Session 不是线程安全的）。
    """
    query = db.query(Account.id).filter(Account.platform == PLATFORM,
                                        Account.status == "active")
    if realm:
        query = query.filter(Account.domain == realm)
    if account_ids:
        query = query.filter(Account.id.in_([int(i) for i in account_ids]))
    ids = [int(row[0]) for row in query.order_by(Account.id.asc()).all()]
    if limit:
        ids = ids[:int(limit)]
    if not ids:
        return {"ok": True, "synced": 0, "failed": 0,
                "models": {}, "note": "没有 active 账号"}

    def _one(account_id: int) -> tuple[int, list, str]:
        from admin.db import SessionLocal

        session = SessionLocal()
        try:
            account = (session.query(Account)
                       .filter(Account.id == account_id).first())
            if account is None:
                return account_id, [], "账号不存在"
            data = ensure_token(session, account)
            models = client.fetch_models(
                token_of(data), realm_of(account), account_id)
            model_ids = [str((m or {}).get("id") or "").strip()
                         for m in models if isinstance(m, dict)]
            remember_models(account, model_ids)
            session.commit()
            return account_id, [m for m in model_ids if m], ""
        except client.UpstreamError as exc:
            try:
                session.rollback()
            except Exception:  # noqa: BLE001
                pass
            return account_id, [], str(exc.message or exc.kind)
        except Exception as exc:  # noqa: BLE001 - 单号失败不影响整批
            try:
                session.rollback()
            except Exception:  # noqa: BLE001
                pass
            return account_id, [], repr(exc)[:200]
        finally:
            session.close()

    synced = failed = 0
    catalog: dict[str, int] = {}
    errors: dict[int, str] = {}
    sizes: dict[int, int] = {}
    with ThreadPoolExecutor(max_workers=max(1, min(int(workers), 16))) as pool:
        for account_id, model_ids, error in pool.map(_one, ids):
            if error:
                failed += 1
                errors[account_id] = error
                continue
            synced += 1
            sizes[int(account_id)] = len([m for m in model_ids if m])
            for model_id in model_ids:
                catalog[model_id] = catalog.get(model_id, 0) + 1
    degraded = _mark_catalog_health(sizes)
    logger.info("Loomy 模型目录同步：%d 个号成功 / %d 失败，模型 %d 个"
                "（目录缩水=疑似被上游降级：%d 个）",
                synced, failed, len(catalog), degraded)
    return {"ok": True, "synced": synced, "failed": failed,
            "models": catalog, "errors": errors, "degraded": degraded}


#: 判定「目录缩水」的最少池内模型数：池子本身只有 3 个模型时，
#: 「少」反而正常，不能把大家都标成降级。
_CATALOG_MIN_PEER = 4


def _mark_catalog_health(sizes: dict[int, int]) -> int:
    """把「池内最大目录」写进每个号的快照，并标出被上游降级的号。

    ## 为什么这是信号，不是查询技巧（2026-11-30 实测）

    Loomy 对受限账号**不会报错**，而是把 `/models` 缩成 `spark-x2.6-*` 两个。
    当天 11 个 active 号里 10 个缩了、1 个还是完整的 9 个；这 10 个号的历史
    成功调用全部落在 `spark-x2.6-low`（被上游静默替换）。也就是说：

        目录缩水 == 这个号已经被上游降权/降级，继续按原并发打只会更糟。

    把结论落进快照（`catalog_peer_max` / `catalog_degraded`），控制台与
    诊断脚本才能一眼看出「池子里还有几个号是真健康的」。返回本次标出的个数。
    """
    if not sizes:
        return 0
    full = max(sizes.values())
    if full < _CATALOG_MIN_PEER:
        return 0
    threshold = max(3, full // 2)
    degraded = sum(1 for size in sizes.values() if size < threshold)
    if not degraded:
        return 0
    from admin.db import SessionLocal

    session = SessionLocal()
    try:
        rows = (session.query(Account)
                .filter(Account.id.in_(list(sizes.keys())))
                .all())
        for account in rows:
            size = int(sizes.get(int(account.id or 0), 0))
            snapshot = _snapshot_of(account)
            snapshot["catalog_peer_max"] = int(full)
            snapshot["catalog_size"] = size
            snapshot["catalog_degraded"] = bool(size and size < threshold)
            account.credits_snapshot = json.dumps(snapshot, ensure_ascii=False)[:20000]
        session.commit()
    except Exception:  # noqa: BLE001 - 标记失败不能影响同步结果
        try:
            session.rollback()
        except Exception:  # noqa: BLE001
            pass
        logger.debug("Loomy 目录健康标记失败", exc_info=True)
        return 0
    finally:
        session.close()
    return degraded


def catalog_health(account: Account) -> dict:
    """这个号的目录健康度：`{"models": n, "peer_max": n, "degraded": bool}`。

    `degraded=True` 表示池里其它号能看到更多模型，这个号很可能已被上游
    降权（只剩 `spark-x2.6-*`）。**不影响能不能用**，只影响预期与告警。
    """
    snapshot = _snapshot_of(account)
    return {
        "models": len(model_ids_of(account)),
        "peer_max": int(snapshot.get("catalog_peer_max") or 0),
        "degraded": bool(snapshot.get("catalog_degraded")),
    }


#: 后台同步的节流（避免每个请求都踢一次全量同步）。
_model_sync_lock = threading.Lock()
_model_sync_last: dict[str, float] = {}


def schedule_model_sync(realm: str = "",
                        ttl: float = MODEL_TTL_SECONDS) -> bool:
    """需要时**后台**跑一次全池模型同步（不阻塞请求）。返回是否真的踢了。"""
    key = realm or "all"
    now = time.time()
    with _model_sync_lock:
        if now - _model_sync_last.get(key, 0.0) < ttl:
            return False
        _model_sync_last[key] = now

    def _run() -> None:
        from admin.db import SessionLocal

        session = SessionLocal()
        try:
            sync_models(session, realm=realm)
        except Exception:  # noqa: BLE001 - 后台任务不能把异常抛给调用方
            logger.exception("Loomy 后台模型同步失败")
        finally:
            session.close()

    threading.Thread(target=_run, name="loomy-model-sync", daemon=True).start()
    return True


def ensure_token(db: Session, account: Account) -> dict:
    """Loomy 没有续期机制 —— token 只能用现有的。

    这里只做「有没有」检查，不做「是否过期」猜测：
    过期与否由上游返回的 `100002` 决定，那时 raise 让上层提示重新登录。

    ## 顺带兜底设备串（2026-11-30）

    `auth_json.devid` 为空时，上游那条链路会回落到 `xfyun.DEFAULT_DEVID`
    = `web` —— **所有号共用一个设备标识**，这是最明显的「同一设备多开」特征。
    这里只做**内存态**补全（派生值确定性，重启/换机器都不漂移），不写库：
    `ensure_token` 在每次请求的热路径上，不能在这里 commit。
    真正落库交给 `core.device.ensure_device_id`（续期、绑邀请码时调）。
    """
    data = credentials_of(account)
    if not token_of(data):
        raise client.UpstreamError(
            "账号缺少 session，请在客户端登录后重新扫描",
            status=401, kind="auth")
    if not str(data.get("devid") or "").strip():
        from admin.platform.loomy.core.device import device_id_for

        data = dict(data)
        data["devid"] = device_id_for(account)
    return data


def accounts_for(db: Session, realm: str = "") -> list[Account]:
    query = db.query(Account).filter(Account.platform == PLATFORM)
    if realm:
        query = query.filter(Account.domain == realm)
    return query.order_by(Account.id.asc()).all()


def select(db: Session, realm: str = "", mark_picked: bool = False) -> Account | None:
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


def export_record(account: Account, *, reveal: bool = False) -> dict:
    """单个号 → 可导出记录（与 `import_record` 对称）。

    `reveal=True` 时带上 `token`（完整登录态），导出的 JSONL 能直接喂回
    `/api/loomy/import-batch` 完成「换机器搬号池」。
    `reveal=False` 只给台账字段：uid / 手机号打码 / 余额 / 到期时间，
    不含任何可用于登录的东西 —— 这种文件发给别人也不会泄号。
    """
    data = credentials_of(account)
    token = token_of(data)
    record: dict = {
        "platform": PLATFORM,
        "realm": realm_of(account),
        "uid": str(account.uid or data.get("uid") or ""),
        "status": getattr(account, "status", "") or "",
        "balance_remain": int(getattr(account, "balance_remain", 0) or 0),
        "balance_total": int(getattr(account, "balance_total", 0) or 0),
        "session_expires_at": session_expires_at(data) or None,
    }
    phone = str(data.get("phone") or "")
    if phone:
        record["phone"] = phone if reveal else (
            phone[:3] + "****" + phone[-4:] if len(phone) >= 7 else "***")
    if reveal:
        if not token:
            return {}
        record["token"] = token
        if data.get("password"):
            record["password"] = data["password"]
        if data.get("loginid"):
            record["loginid"] = data["loginid"]
    return record


def apply_quota(account: Account, quota: dict) -> None:
    """写回统一列。

    ## 额度口径（实测 2026-10-28）

        GET {base}/points/balance
        → {"balance": 5500, "dailyBalance": 4960, "availableBalance": 10460}

    `availableBalance` 才是「可用余额」（基础 + 当日额度）。
    第一版误以为 Loomy 没有额度接口，做了「计量制」——
    现在换成正常口径：`balance_remain = availableBalance`。

    `dailyBalance` 每日重置，所以它天然是「会过期的额度」，
    这里映射到 `credits_expiring_soon` 让「积分到期」面板也能看到。

    ## `models` 缺省时**沿用旧值**

    模型清单是**池级**信息（同一 realm 每个号看到的目录一样），批量导入时
    只探一次（见 `import_batch`）。探活不带 `models` 时必须保留上次的数字，
    否则每刷一次余额，池子的「可用模型」就被清零一次。
    """
    available = int(quota.get("available") or 0)
    daily = int(quota.get("daily_balance") or 0)
    account.balance_remain = available
    account.balance_total = available
    account.credits_expiring_soon = daily
    account.credits_synced_at = datetime.utcnow()
    account.last_sync_at = datetime.utcnow()
    try:
        previous_snapshot = json.loads(account.credits_snapshot or "{}") or {}
    except (ValueError, TypeError, AttributeError):
        previous_snapshot = {}
    if not isinstance(previous_snapshot, dict):
        previous_snapshot = {}
    try:
        previous_models = int(previous_snapshot.get("models") or 0)
    except (TypeError, ValueError):
        previous_models = 0
    fetched_models = quota.get("models")
    # ⚠️ **合并**而不是整段重写：`credits_snapshot` 里还存着别的东西
    # （邀请码状态 `invite` 就是由 `services/invite.py` 写在这里的）。
    # 原来这里 `json.dumps({...})` 一把覆盖 —— 每次刷余额都会把邀请状态抹掉，
    # 表现就是「同步完邀请状态，点一下刷新额度又全变未同步」。
    snapshot = dict(previous_snapshot)
    snapshot.update({
        "unit": "points",
        "quota_kind": "balance",
        "balance": int(quota.get("balance") or 0),
        "daily_balance": daily,
        "available": available,
        "models": int(fetched_models) if fetched_models is not None
                  else previous_models,
    })
    # 模型**id 清单**（不是数量）：选号要靠它判断「这个号到底能不能服务
    # 请求的模型」。只有真的探到目录时才写，避免把未知写成「什么都没有」。
    fetched_ids = quota.get("model_ids")
    if isinstance(fetched_ids, (list, tuple, set)):
        clean_ids = []
        for item in fetched_ids:
            text = str(item or "").strip()
            if text and text not in clean_ids:
                clean_ids.append(text)
        snapshot["model_ids"] = clean_ids[:200]
        snapshot["models"] = len(clean_ids)
        snapshot["models_synced_at"] = int(time.time())
    account.credits_snapshot = json.dumps(snapshot, ensure_ascii=False)[:20000]


def sync_quota(db: Session, account: Account, *,
               with_models: bool = True) -> dict:
    """同步 = 探一次积分接口（可选再探模型目录）。

    `with_models=False` 专供**批量导入**：模型清单是池级的，100 个号逐个拉
    等于 100 次大 JSON 下载 + 解析（每次几十到几百 KB，重复内容 100 份），
    这是「导 100 个号要 24 秒」里最没意义的那一半开销。
    """
    data = ensure_token(db, account)
    realm = realm_of(account)
    token = token_of(data)
    quota: dict = {}
    try:
        points = client.fetch_points_balance(token, realm, account.id)
        quota.update(points)
    except client.UpstreamError as exc:
        account.last_err_msg = str(exc.message or "")[:500]
        if exc.kind == "auth":
            # D7-6.4：一次 401 不再永久停用 —— 先冷却，连续达到阈值才停用，
            # 停用后由 ban_recheck 用平台健康检查复核恢复。
            from admin import account_health
            account_health.note_auth_failure(db, account, str(exc.message or exc)[:150])
        elif exc.kind == "quota_exceeded":
            # 402 不是坏号，是暂时没钱。冷却一段时间把它从选号队列里挪开，
            # 比留在池子里被反复选中、反复 402 好得多。
            account.cool_until = datetime.utcnow() + timedelta(
                seconds=QUOTA_COOL_SECONDS)
            account.cool_kind = "quota"
        db.commit()
        return {"ok": False, "error": exc.to_dict()}
    if with_models:
        try:
            models = client.fetch_models(token, realm, account.id)
            quota["models"] = len(models)
            quota["model_ids"] = [str((m or {}).get("id") or "").strip()
                                  for m in models if isinstance(m, dict)]
        except client.UpstreamError:
            quota.setdefault("models", 0)
    from admin import account_health
    account_health.clear_auth_failure(account)   # 积分接口 200：登录态有效，清 401 计数
    apply_quota(account, quota)
    # 余额为 0 的号**主动冷却**：它的凭证是好的（积分接口 200），但发对话
    # 一定被上游 402 打回。留在选号队列里只会让请求先失败一次再换号 ——
    # 实测 100 个号里有 25 个是这种空号，用户看到的就是「一直 402」。
    if int(account.balance_remain or 0) <= 0:
        account.cool_until = datetime.utcnow() + timedelta(
            seconds=QUOTA_COOL_SECONDS)
        account.cool_kind = "quota"
    db.commit()
    return {"ok": True, "quota": quota}


#: 「余额被误清零」的自愈重同步最小间隔（秒）。
#: 一次请求最多修几个号，避免把一次 402 放大成 50 次积分接口调用。
HEAL_MIN_INTERVAL = 30.0
HEAL_MAX_ACCOUNTS = 8
_heal_lock: dict[str, float] = {}


def heal_stale_zero(db: Session, realm: str = "",
                    limit: int = HEAL_MAX_ACCOUNTS) -> dict:
    """把「余额是 0 但上游确实发过配额」的号重新同步一次。

    ## 为什么需要它（2026-11-09 实测）

    `shared.note_failure(zero_balance=True)` 历史上只要碰到一次 402 就把
    `balance_remain` 写成 0。于是号池里出现大量
    `balance_remain = 0` 而 `balance_total = 4800` 的号 —— 它们**其实有额度**，
    只是被那一次失败永久摘出了候选集。等所有号都被这么摘掉之后，
    请求就统一回「所有 Loomy 账号的积分都已用尽」，
    而用户在控制台看到的是「号池这么多账号，怎么可能都没额度」。

    这里按 `balance_total > 0 and balance_remain <= 0` 挑出这类号，
    重新拉一次 `/points/balance`（`apply_quota` 会把真实数字写回来），
    号自动回池。带最小间隔与数量上限，热路径上不会变成风暴。
    """
    now = time.time()
    stamp_key = "global"
    last = _heal_lock.get(stamp_key) or 0.0
    if now - last < HEAL_MIN_INTERVAL:
        return {"ok": True, "skipped": True, "healed": 0, "attempted": 0}
    query = db.query(Account).filter(
        Account.platform == PLATFORM,
        Account.status == "active",
        Account.balance_total > 0,
        Account.balance_remain <= 0)
    if realm:
        query = query.filter(Account.domain == realm)
    # 从没同步过的优先：`IS NULL` 排在前面（用布尔表达式，不用
    # `NULLS FIRST` —— MySQL 不认那个语法，SQLAlchemy 会原样发出去）。
    rows = query.order_by(Account.last_sync_at.is_(None).desc(),
                          Account.last_sync_at.asc()).limit(
        max(1, int(limit))).all()
    if not rows:
        return {"ok": True, "skipped": False, "healed": 0, "attempted": 0}
    _heal_lock[stamp_key] = now
    healed, failed = 0, 0
    for account in rows:
        try:
            result = sync_quota(db, account, with_models=False)
        except Exception:  # noqa: BLE001 - 单个号失败不影响其余
            db.rollback()
            failed += 1
            continue
        if result.get("ok") and int(account.balance_remain or 0) > 0:
            healed += 1
        else:
            failed += 1
    if healed:
        logger.info("Loomy 余额自愈：%d 个被误清零的号已恢复（%d 个仍然无额度）",
                    healed, failed)
    return {"ok": True, "skipped": False, "healed": healed,
            "attempted": len(rows), "failed": failed}


#: 上游 session 的有效期。**客户端登录时传的就是这个值**
#: （`electron/xfyun/account-service.js` 的 `expire: 14 * 24 * 3600`），
#: 所以「签发时间 + 14 天」就是这张票的死线。
SESSION_TTL_SECONDS = 14 * 24 * 3600


def session_expires_at(data: dict | None) -> float:
    """从凭证里推算 session 到期时间（UTC 秒）；算不出来返回 0。

    ## 为什么要自己算（2026-11-06）

    上游**不回传**有效期，我们原来把它记成 `expires_at = 0`（「未知」），
    结果就是「某天突然一大批号全废了」—— 用户直到调用失败才知道票过期。

    但有效期其实是可以推出来的：
      * 客户端 `auth-session.json` 里有 `updatedAt`（**写入时间 = 登录时间**，
        毫秒时间戳）；
      * 登录接口的 `expire` 是固定的 14 天。

    于是「登录时间 + 14 天」就是死线。优先级：
      `updatedAt` → `expires_at`（导入时写过）→ `first_seen_at`
      （我们第一次确认它有效的时间，**保守下界**）。都没有就返回 0，
      不瞎猜。
    """
    payload = data if isinstance(data, dict) else {}
    for key in ("updatedAt", "updated_at", "first_seen_at"):
        raw = payload.get(key)
        if not raw:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        # 毫秒时间戳（客户端写的是 Date.now()）
        if value > 1e12:
            value /= 1000.0
        if value > 0:
            return value + SESSION_TTL_SECONDS
    try:
        stored = float(payload.get("expires_at") or 0)
    except (TypeError, ValueError):
        stored = 0
    return stored if stored > 0 else 0.0


def stamp_first_seen(data: dict) -> dict:
    """给没有 `updatedAt` 的老凭证补一个 `first_seen_at` 锚点。

    老数据（导入时还没保留 updatedAt）本来算不出死线。但**只要它现在还能用**，
    就说明「至少从这一刻起还有 14 天」—— 这是保守下界，比「未知」有用得多：
    用户至少会收到「这张票最晚 X 号到期」的提醒，而不是某天突然发现全挂了。
    """
    payload = dict(data or {})
    if payload.get("updatedAt") or payload.get("first_seen_at"):
        return payload
    payload["first_seen_at"] = int(time.time() * 1000)
    return payload


# ---------------------------------------------------------------------------
# 密码续期（唯一能真正「延长」session 的方式）
# ---------------------------------------------------------------------------
#: 剩余多少天开始自动续期。比预警阈值略早，留出重试余量。
SESSION_RENEW_BEFORE_DAYS = 3.0


def has_password(data: dict | None) -> bool:
    """这个号存了手机号 + 密码吗（没有就只能等它过期后手动重扫）。"""
    payload = data if isinstance(data, dict) else {}
    return bool(str(payload.get("loginid") or "").strip()
                and str(payload.get("password") or "").strip())


def set_password(account: Account, loginid: str, password: str) -> dict:
    """保存登录凭据（供到期自动续期）。

    ⚠️ 密码是**明文存进 auth_json** 的，和 `loomy2api` 那类工具一致 ——
    没有密码就没法换新 session（服务端没有 refresh 接口）。导出账号备份时
    这份凭据会一起被带走，提醒用户按凭据对待。
    """
    data = credentials_of(account)
    data["loginid"] = str(loginid or "").strip()
    data["password"] = str(password or "")
    return data


def needs_renewal(data: dict | None) -> bool:
    """该不该现在续期：有密码 + 剩余天数不足阈值（或已过期）。"""
    if not has_password(data):
        return False
    days = session_days_left(data)
    if days is None:
        # 算不出死线但有密码 —— 顺手续一次没坏处（幂等：新票还是 14 天）
        return False
    return days <= SESSION_RENEW_BEFORE_DAYS


def renew_with_password(db: Session, account: Account) -> dict:
    """用存好的手机号 + 密码重登，换一张新 session。

    这是「自动续期」的全部实现 —— 服务端没有 refresh token，
    只能用同一套登录接口重新签发一张 14 天的票。

    成功时同时刷新 `updatedAt` / `expires_at`，并把新 session 落库；
    失败（密码错 / 需要短信二次验证）**不动原凭据**，原票还能用到过期那天。
    """
    from admin.platform.loomy.core import xfyun

    data = credentials_of(account)
    loginid = str(data.get("loginid") or "").strip()
    password = str(data.get("password") or "")
    if not loginid or not password:
        raise ValueError("账号没有保存手机号/密码，无法自动续期")

    # 每个号一个设备标识：缺失时**按号派生一个稳定值**，登录成功后才随凭据一起落库。
    #
    # 2026-11-30 改：原来缺 devid 时用 `xfyun.new_device_id()`（随机），
    # 结果同一个号每次续期都换一台「设备」；而 `auth_json.devid` 为空的号
    # 在续期前一律回落到常量 `web`，N 个号共用一个设备标识。
    #
    # ⚠ 这里只**派生**、不写库：续期失败时 `auth_json` 必须原样不动
    # （测试 `test_failure_keeps_old_credentials` 锁的就是这条）。落库由下面
    # 成功分支的 `data.update({... "devid": devid})` 一并完成。
    devid = str(data.get("devid") or "").strip()
    if not devid or devid.lower() == "web":
        from admin.platform.loomy.core.device import device_id_for

        devid = device_id_for(account)

    got = xfyun.login_by_password(loginid, password, devid=devid)
    now_ms = int(time.time() * 1000)
    data.update({
        "token": got["session"],
        "uid": got.get("userid") or data.get("uid") or "",
        "phone": got.get("phone") or data.get("phone") or "",
        "devid": devid,
        "updatedAt": now_ms,
        "expires_at": int(now_ms / 1000 + xfyun.SESSION_EXPIRE_SECONDS),
        "renewed_at": now_ms,
        "renew_count": int(data.get("renew_count") or 0) + 1,
    })
    # 老的 first_seen_at 锚点已经没用了（有真实 updatedAt 了），清掉避免混淆
    data.pop("first_seen_at", None)
    account.auth_json = json.dumps(data, ensure_ascii=False)
    account.status = "active"
    account.last_err_msg = ""
    account.session_dead_fails = 0
    db.commit()
    return {"ok": True, "session": got["session"][:8] + "…",
            "days_left": session_days_left(data),
            "renewed_at": now_ms}


def session_days_left(data: dict | None, now: float | None = None) -> float | None:
    """还剩多少天（负数=已过期；算不出来返回 None）。"""
    expires = session_expires_at(data)
    if expires <= 0:
        return None
    now = now if now is not None else time.time()
    return round((expires - now) / 86400.0, 1)


#: 剩余多少天算「快到期」—— 提前 3 天足够把号重新扫一遍。
SESSION_WARN_DAYS = 3.0


def _expiring_soon(data: dict | None) -> bool:
    days = session_days_left(data)
    return days is not None and days <= SESSION_WARN_DAYS


def _invite_state(account: Account) -> dict:
    """邀请码状态的**本地快照**（列表渲染用，不发上游请求）。

    数据由 `services/invite.py` 写入 `credits_snapshot['invite']`：
    同步任务、绑定动作、兑换动作都会更新它。列表一次可能拉几百个号，
    逐号打 `GET /points/activation` 是不现实的。
    """
    try:
        snap = json.loads(account.credits_snapshot or "{}")
    except (ValueError, TypeError):
        return {"activated": False, "code": "", "known": False}
    state = (snap or {}).get("invite") if isinstance(snap, dict) else None
    if not isinstance(state, dict):
        return {"activated": False, "code": "", "known": False}
    return {
        "activated": bool(state.get("activated")),
        "code": str(state.get("code") or ""),
        "note": str(state.get("note") or ""),
        "at": int(state.get("at") or 0),
        # known=False 表示还没同步过 —— 前端据此显示「未同步」而不是「未激活」
        "known": True,
    }


def public_view(account: Account, *, quota: dict | None = None) -> dict:
    """给前端的视图（**不含 token**）。

    `models` 优先取本次实时探活的结果，没有就回落到快照里的值 ——
    批量导入只拉一次模型目录（见 `import_batch` 第 5 步），其余号的
    快照里是上一次的数字，不能因为「这次没探」就显示 0。
    """
    data = credentials_of(account)
    try:
        snapshot = json.loads(account.credits_snapshot or "{}")
    except (ValueError, TypeError):
        snapshot = {}
    if not isinstance(snapshot, dict):
        snapshot = {}
    models = (quota or {}).get("models")
    if models is None:
        models = snapshot.get("models")
    return {
        "id": account.id,
        # 前端按账号归属平台选接口（刷新/删除/禁用），少了这个字段就会
        # 一律退回 WorkBuddy 的 `/api/accounts/*`，报「账号凭证缺少 auth」。
        "platform": PLATFORM,
        "name": account.name,
        "uid": account.uid,
        "realm": realm_of(account),
        "status": getattr(account, "status", "") or "",
        "balance_remain": int(getattr(account, "balance_remain", 0) or 0),
        "balance_total": int(getattr(account, "balance_total", 0) or 0),
        "daily_balance": int(getattr(account, "credits_expiring_soon", 0) or 0),
        "quota_kind": "balance",
        "quota_live": bool(quota),
        "models": int(models or 0),
        "phone": str(data.get("phone") or ""),
        "has_refresh": False,
        # ---- 邀请码状态（读本地快照，**不发上游请求**）----
        # 用户要求「账号池里把账号的邀请状态显示出来」。上游要逐号查，
        # 列表一次拉 85 个号不可能打 85 次请求，所以由
        # `invite.sync_all()` / 绑定/兑换时写进 credits_snapshot，这里只读。
        "invite": _invite_state(account),
        # 能不能自动续期：只有存了手机号+密码才可以（服务端无 refresh 接口）
        "renewable": has_password(data),
        "renew_before_days": SESSION_RENEW_BEFORE_DAYS,
        "renew_count": int(data.get("renew_count") or 0),
        # ---- 目录健康度（2026-11-30 新增）----
        # 上游对受限账号会把 `/models` 缩成 `spark-x2.6-*` 两个，且**不报错**。
        # 账号池里要能一眼看出「这个号已被降级」，否则用户会以为 11 个号
        # 都能用 DeepSeek，实际只有 1 个能服务（就是 503 all_cooling 的成因）。
        "catalog": catalog_health(account),
        # ---- session 有效期（我们按客户端规则自己算的，见 session_expires_at）----
        # 上游没有 refresh 接口，14 天一到必失效；把死线和剩余天数透出给前端，
        # 用户在「还剩 3 天」时就能安排重新扫描，而不是某天突然全挂。
        "session_expires_at": session_expires_at(data) or None,
        "session_days_left": session_days_left(data),
        "session_expiring": _expiring_soon(data),
        # 入库时间：**全平台统一字段**，账号池表格直接渲染这一列。
        # 没有它，用户只能靠 id 顺序猜「哪几个是刚导进来的」。
        "created_at": account.created_at.isoformat()
        if account.created_at else None,
        "last_used_at": account.last_used_at.isoformat()
        if account.last_used_at else None,
        "last_sync_at": account.last_sync_at.isoformat()
        if account.last_sync_at else None,
        "cool_until": account.cool_until.isoformat()
        if getattr(account, "cool_until", None) else None,
        "cool_kind": getattr(account, "cool_kind", "") or "",
        "last_err_msg": getattr(account, "last_err_msg", "") or "",
    }


def summarize(rows: list[dict]) -> dict:
    total = len(rows)
    active = sum(1 for r in rows if r.get("status") == "active")
    return {
        "total": total,
        "active": active,
        "disabled": total - active,
        "balance_remain": 0,
        "balance_total": sum(int(r.get("balance_total") or 0) for r in rows),
        "quota_kind": "metered",
    }


def import_from_local(db: Session, uids: list[str] | None = None) -> dict:
    """从本机 auth-session.json 导入。

    ## uids 过滤（「导入」不再是静默全导）

    前端已改为「扫描 → 弹窗展示 → 用户点确认」两步；uids 是用户在
    弹窗里**明确勾选**的账号（扫描结果里的 userid）。为 None 时保持
    旧行为（全部导入）—— 兼容老调用方（platform_gateway/定时任务）。

    本机通常只有一份 auth-session.json，但过滤语义必须存在：将来
    FALLBACK_DIRS 里出现多份凭证时，不该再把「用户没选的」也灌进号池。
    """
    from admin.platform.loomy.services import scan

    creds = scan.read_credentials()
    if not creds:
        return {"ok": False, "imported": 0,
                "reason": "no_plain_credential",
                "hint": "预期位置：%s" % scan.cred_path()}
    record = {
        "realm": "cn",
        "token": str(creds.get("session") or ""),
        "uid": str(creds.get("userid") or ""),
        "phone": str(creds.get("phone") or ""),
        "name": "Loomy %s" % (str(creds.get("phone") or "")[-4:] or "account"),
        # 保留客户端写入时间：14 天有效期的**唯一锚点**（见 session_expires_at）。
        # 之前这里丢掉了 updatedAt，结果 expires_at 永远是 0 = 「有效期未知」，
        # 也就没法提醒「再过几天这张票就废了」。
        "updatedAt": creds.get("updatedAt"),
        "expires_at": session_expires_at({
            "updatedAt": creds.get("updatedAt"),
            "expires_at": 0,
        }),
    }
    if uids is not None:
        wanted = {str(u or "").strip() for u in uids}
        wanted.discard("")
        # 前端勾选框携带的是**扫描结果里的打码 uid**（discover 不回完整
        # token/uid），所以这里同时接受完整 uid 与打码形态的匹配。
        if wanted and record["uid"] and record["uid"] not in wanted:
            from admin.platform.loomy.services import scan as _scan

            masked_uid = _scan.mask(record["uid"])
            masked_phone = _scan.mask(record["phone"]) if record["phone"] else ""
            if masked_uid not in wanted and masked_phone not in wanted:
                return {"ok": False, "imported": 0, "reason": "not_selected",
                        "hint": "本机凭证（uid %s…）不在勾选范围内，未导入"
                                % record["uid"][:6]}
    result = import_record(db, record)
    return {"ok": True, "imported": 1, **result}


def import_record(db: Session, record: dict) -> dict:
    """导入一条凭证。按 uid 幂等。"""
    if not isinstance(record, dict):
        raise ValueError("凭证必须是对象")
    token = token_of(record)
    if not token:
        raise ValueError("凭证缺少 session/token")
    realm = str(record.get("realm") or "cn")
    uid = str(record.get("uid") or record.get("userid") or "")

    existing = None
    if uid:
        existing = db.query(Account).filter(Account.platform == PLATFORM,
                                            Account.uid == uid).first()
    created = existing is None
    if existing is None:
        existing = Account(platform=PLATFORM,
                           name=clean_display_name(str(record.get("name") or uid or "Loomy")),
                           uid=uid, status="active")
        db.add(existing)

    existing.name = clean_display_name(str(record.get("name") or existing.name or uid or "Loomy"))
    existing.uid = uid or existing.uid
    existing.domain = realm
    # ⚠️ **旧的 auth_json 必须合并，不能整段重写**。
    #
    # 这里原来只写 realm/token/uid/phone/updatedAt/expires_at，把
    # `devid` / `loginid` / `password` 全丢了 —— 而这三样正是「到期自动续期」
    # 依赖的全部信息：
    #   · 没有 loginid+password → `renew_with_password()` 直接判不可续，
    #     14 天后 session 报废就只能人工再收一次短信；
    #   · 没有 devid → 续期会用默认 `web` 重新登录，上游看到「同一账号换设备」。
    # 于是在控制台走一次「手机号登录/注册」看起来成功，实际续期链是断的。
    previous = credentials_of(existing)
    payload = dict(previous)
    payload.update({
        "realm": realm,
        "token": token,
        "uid": uid,
        "phone": str(record.get("phone") or previous.get("phone") or ""),
        # 保留客户端写入时间 + 推算出的死线（见 session_expires_at）
        "updatedAt": record.get("updatedAt") or previous.get("updatedAt"),
        "expires_at": int(session_expires_at({**previous, **record}) or 0),
    })
    for key in ("devid", "loginid", "password"):
        value = str(record.get(key) or "").strip()
        if value:
            payload[key] = value
        elif key in previous:
            payload[key] = previous[key]
    existing.auth_json = json.dumps(payload, ensure_ascii=False)
    # 导入的 token 一律标「未验证」：probe 会把它刷成 active/disabled。
    existing.status = "active"
    existing.session_dead_fails = 0
    existing.consecutive_fails = 0
    existing.cool_until = None
    existing.cool_kind = ""
    existing.last_err_msg = ""
    existing.last_sync_at = datetime.utcnow()
    db.commit()
    db.refresh(existing)

    # 立刻探一次，确认凭证可用
    probe = sync_quota(db, existing)
    return {"ok": bool(probe.get("ok")) or True,
            "account_id": existing.id, "uid": uid, "created": created,
            "probe": probe}


def import_batch(db: Session, text: str, *, probe: bool = True,
                 workers: int = 16, on_progress=None) -> dict:
    """从手机版备份（JSONL / JSON 数组）批量导入 Loomy 账号。

    ## 为什么不用 `import_record` 逐条跑

    第一版就是 `for rec: import_record(db, rec)`，而 `import_record` 里：

        db.commit()          # 每条一次事务
        sync_quota(db, acc)  # 每条 1~2 次上游 HTTP（积分 + 模型列表）

    100 个号 = 100 次提交 + 100~200 次**串行**网络往返，实测 **24 秒还没完**。
    用户看到的「导入太慢、内存是不是炸了」就是这里 —— 不是内存，
    是串行 I/O 加上每条都 `db.refresh()` 的会话 churn。

    ## 现在的做法

      1. 一次解析完（JSON 数组 / JSONL 都认）；
      2. **一次** `IN` 查询把已存在的 uid 全捞出来（分块 500，避免 SQL 过长）；
      3. 在内存里建/改 ORM 对象，**一次 commit** 落库；
      4. 探活改成**并发**（默认 16 线程，每线程独立 Session），且**只探积分**
         —— 模型目录是池级的，100 个号逐个拉就是 100 次几十~几百 KB 的
         重复 JSON 下载（占掉一半时间的正是它）。整池统一拉一次即可；
         `probe=False` 可完全跳过（大批量导入时交给保活任务）。
      5. 进度通过 `on_progress(done, total, note)` 上报，前端进度条不再是死的。

    ## 保留的语义

      * 按 `(platform, uid)` 幂等：同 uid 更新，不新增；
      * 没有 uid 的记录一律新建（与旧行为一致）；
      * 单条坏数据只计数，不阻断其余；
      * 返回 `added / updated / failed / total / errors`（前端就认这几个）。
    """
    from concurrent.futures import ThreadPoolExecutor

    def _progress(done: int, total: int, note: str = "") -> None:
        """把「入库 / 探活到第几条」报给调用方（任务面板的进度条）。

        签名故意容错：调用方（`admin/routers/accounts.py` 的异步导入）
        只关心 (done, total)；第三个参数是给人看的阶段文案。
        """
        if on_progress is None:
            return
        try:
            on_progress(done, total, note)
        except TypeError:
            try:
                on_progress(done, total)
            except Exception:  # noqa: BLE001 - 进度失败绝不影响导入
                pass
        except Exception:  # noqa: BLE001
            pass

    started = time.time()
    text = (text or "").strip()
    if not text:
        return {"ok": False, "added": 0, "updated": 0, "failed": 0,
                "total": 0, "errors": ["没有提供任何凭证"], "elapsed_ms": 0}

    # ---- 1) 解析 ----
    records: list[dict] = []
    try:
        parsed = json.loads(text)
    except Exception:
        parsed = None
    if isinstance(parsed, list):
        records = [r for r in parsed if isinstance(r, dict)]
    else:
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if isinstance(obj, dict):
                records.append(obj)

    if not records:
        return {"ok": False, "added": 0, "updated": 0, "failed": 0,
                "total": 0, "errors": ["没有解析出任何账号记录（应为 JSONL 或 JSON 数组）"],
                "elapsed_ms": int((time.time() - started) * 1000)}

    # ---- 2) 预取已存在账号（一次查询，分块） ----
    uids = [str(r.get("uid") or r.get("userid") or "") for r in records]
    uids = [u for u in uids if u]
    existing_map: dict[str, Account] = {}
    for i in range(0, len(uids), 500):
        chunk = list(dict.fromkeys(uids[i:i + 500]))
        if not chunk:
            continue
        for row in (db.query(Account)
                    .filter(Account.platform == PLATFORM,
                            Account.uid.in_(chunk))
                    .all()):
            existing_map[str(row.uid)] = row

    # ---- 3) 内存里建/改，最后一次 commit ----
    added = updated = failed = 0
    errors: list[str] = []
    touched: list[int] = []          # 待探活的 account id
    seen: set[str] = set()

    for rec in records:
        try:
            token = token_of(rec)
            if not token:
                failed += 1
                errors.append("跳过一条：缺少 token/session")
                continue
            realm = str(rec.get("realm") or "cn")
            uid = str(rec.get("uid") or rec.get("userid") or "")
            # 同一文件里重复的 uid 只算一次（后者覆盖前者，与逐条导入一致）
            if uid and uid in seen:
                updated += 1
            elif uid and uid in existing_map:
                updated += 1
            else:
                added += 1
            if uid:
                seen.add(uid)

            account = existing_map.get(uid) if uid else None
            if account is None:
                account = Account(platform=PLATFORM,
                                  name=clean_display_name(
                                      str(rec.get("name") or uid or "Loomy")),
                                  uid=uid, status="active")
                db.add(account)
                if uid:
                    existing_map[uid] = account
            account.name = clean_display_name(
                str(rec.get("name") or account.name or uid or "Loomy"))
            account.uid = uid or account.uid
            account.domain = realm
            account.auth_json = json.dumps({
                "realm": realm,
                "token": token,
                "uid": uid,
                "phone": str(rec.get("phone") or ""),
                # 同 import_record：留下客户端写入时间与推算死线
                "updatedAt": rec.get("updatedAt"),
                "expires_at": int(session_expires_at(rec) or 0),
            }, ensure_ascii=False)
            account.status = "active"
            account.session_dead_fails = 0
            account.consecutive_fails = 0
            account.cool_until = None
            account.cool_kind = ""
            account.last_err_msg = ""
            account.last_sync_at = datetime.utcnow()
        except Exception as exc:  # noqa: BLE001 - 单条坏数据不阻断
            failed += 1
            errors.append("跳过一条：%s" % str(exc)[:120])

    try:
        db.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        return {"ok": False, "added": 0, "updated": 0, "failed": len(records),
                "total": len(records),
                "errors": ["批量入库失败（已回滚）：%s" % str(exc)[:160]],
                "elapsed_ms": int((time.time() - started) * 1000)}

    # 新建对象 commit 后才有 id
    touched = [int(a.id) for a in existing_map.values() if a.id]

    # ---- 4) 并发探活（可选） ----
    probe_ok = probe_failed = 0
    if probe and touched:
        def _probe_one(account_id: int) -> bool:
            # 每线程独立 Session：SQLAlchemy Session 不是线程安全的，
            # 共享一个会让探活写回互相踩（表现为偶发的「余额不更新」）。
            from admin.db import SessionLocal

            session = SessionLocal()
            try:
                account = (session.query(Account)
                           .filter(Account.id == account_id).first())
                if account is None:
                    return False
                # **只探积分**：模型目录是池级的，逐号拉 100 次纯属重复下载
                # （每次几十~几百 KB 的 JSON）。下面探完再统一拉一次。
                return bool(sync_quota(session, account,
                                       with_models=False).get("ok"))
            except Exception:  # noqa: BLE001 - 单条探活失败不影响导入结果
                return False
            finally:
                session.close()

        _progress(0, len(touched), "已入库，正在探测凭证可用性")
        # 16 并发：探活是纯 I/O（每个号 1 次 HTTP），8 线程时 100 个号要排
        # 十几轮 RTT。上限压住 16 是为了别把上游打出 429。
        with ThreadPoolExecutor(max_workers=max(1, min(int(workers), 16))) as pool:
            for idx, ok_flag in enumerate(pool.map(_probe_one, touched), start=1):
                if ok_flag:
                    probe_ok += 1
                else:
                    probe_failed += 1
                if idx % 10 == 0 or idx == len(touched):
                    _progress(idx, len(touched),
                              "探活 %d/%d（可用 %d）" % (idx, len(touched), probe_ok))

        # ---- 5) 模型数：整池只拉一次 ----
        # 号池的「可用模型」是 `max(各号 models)`（见 overview_cards），
        # 所以只要**一个**探活成功的号把真实数字写进快照就够，其余号沿用。
        # 这样 100 个号的模型开销从 100 次降到 1 次。
        if probe_ok:
            from admin.db import SessionLocal

            session = SessionLocal()
            try:
                for account_id in touched:
                    account = (session.query(Account)
                               .filter(Account.id == account_id).first())
                    if account is None or not account.balance_remain:
                        continue
                    result = sync_quota(session, account, with_models=True)
                    if result.get("ok"):
                        break
            except Exception:  # noqa: BLE001 - 模型数拿不到不影响导入
                try:
                    session.rollback()
                except Exception:  # noqa: BLE001
                    pass
            finally:
                session.close()

    return {"ok": failed == 0,
            "added": added, "updated": updated, "failed": failed,
            "total": len(records), "errors": errors[:20],
            "probe_ok": probe_ok, "probe_failed": probe_failed,
            "elapsed_ms": int((time.time() - started) * 1000)}
