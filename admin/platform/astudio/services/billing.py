"""AStudio 回合计费：`/v1/billing/turns/complete` + `/v1/billing/usage/query`。

## 为什么需要它（实测结论，2026-11-30）

上游 `/model-gateway/v1/responses` **只回 token 用量，不回积分**：

    "usage": {"input_tokens": 31, "output_tokens": 14, "total_tokens": 45,
              "input_tokens_details": {"cached_tokens": 0}, ...}

客户端消息下面那行「8:54 · 2 积分」来自**另一条链路**——回合结束后客户端把
`billing_turn_id` 打到计费服务（桌面端 `turnBillingApi`）：

    POST /v1/billing/turns/complete   {billing_turn_id, state, user_query, uid}
    POST /v1/billing/usage/query      {payload: ClientTurnUsageReport}

所以「用量记录里没有积分」的根因不是漏解析响应，而是**这条计费链路没有落到本平台**：
`complete` 的请求体里**不带 token**（只有回合 id / 状态 / uid），积分由服务端按
自己记录的用量结算。我们把这两个端点接过来，用本网关自己的 `usage_logs`
（platform='astudio'）结算，于是：

* 客户端显示的积分 = 本网关记录的积分（不再是上游账号的真实扣费）；
* `usage_logs.credits` / 控制台用量页同时有值，两边口径一致。

## 结算口径

* 计费单位：**每千 token 积分**（`ASTUDIO_POINTS_PER_1K`，默认 0.07，
  与上游「3 万 token ≈ 2 积分」的量级对齐）；
* 限免模型（`free: true`，如 `spark-x2.6-4b`）不计费，只记 token；
* 一个回合 = 该账号 `uid` 名下、**上一次结算之后**新写的 usage 行
  （回合可能有多条：正文 + 标题生成等）；
* 星火积分（`spark-` 前缀）与通用积分分池下发，和上游 `asset_code` 语义一致；
* `state == "failed"` 的回合必须 `no_charge`（客户端强校验），其余按实结算，
  0 积分也发 `settled`（客户端只接受 failed → no_charge、非 failed → 不可 no_charge）。
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from datetime import datetime, timedelta

from sqlalchemy import text

logger = logging.getLogger("admin.platform.astudio.billing")

PLATFORM = "astudio"

#: 每千 token 积分（默认值按上游量级对齐；控制台改 model_configs 倍率优先）。
DEFAULT_POINTS_PER_1K = 0.07
#: 一个回合最多回溯多久的 usage 行（分钟）。
TURN_WINDOW_MIN = 180

_TABLE_READY = False


def _env_float(name: str, default: float) -> float:
    try:
        raw = (os.getenv(name, "") or "").strip()
        return float(raw) if raw else default
    except ValueError:
        return default


def points_per_1k() -> float:
    return _env_float("ASTUDIO_POINTS_PER_1K", DEFAULT_POINTS_PER_1K)


def _free_models() -> set[str]:
    from admin.platform.astudio.core import endpoints

    models = set()
    for entry in list(endpoints.BOOTSTRAP_MODELS) + list(endpoints.EXTRA_CATALOG):
        if entry.get("free"):
            models.add(str(entry.get("slug") or ""))
    # 目录里标了 badge=Free 的也认（目录缓存行带 free 字段）
    return models


def points_for(model: str, tokens: int) -> float:
    """按模型 + token 数折积分（限免模型 0）。"""
    tokens = int(tokens or 0)
    if tokens <= 0:
        return 0.0
    if str(model or "") in _free_models():
        return 0.0
    return tokens * points_per_1k() / 1000.0


def _ensure_table(db) -> None:
    global _TABLE_READY
    if _TABLE_READY:
        return
    existed = bool(db.execute(text(
        "SHOW TABLES LIKE 'astudio_turn_settlements'")).fetchone())
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS astudio_turn_settlements (
            id INT NOT NULL AUTO_INCREMENT,
            uid VARCHAR(64) NOT NULL DEFAULT '',
            billing_turn_id VARCHAR(64) NOT NULL,
            state VARCHAR(16) NOT NULL DEFAULT '',
            status VARCHAR(16) NOT NULL DEFAULT 'settled',
            rated_points DOUBLE NOT NULL DEFAULT 0,
            charged_points DOUBLE NOT NULL DEFAULT 0,
            general_points DOUBLE NOT NULL DEFAULT 0,
            spark_points DOUBLE NOT NULL DEFAULT 0,
            prompt_tokens INT NOT NULL DEFAULT 0,
            completion_tokens INT NOT NULL DEFAULT 0,
            total_tokens INT NOT NULL DEFAULT 0,
            usage_ids TEXT,
            models_json TEXT,
            user_query TEXT,
            last_usage_id INT NOT NULL DEFAULT 0,
            created_at DATETIME NOT NULL,
            PRIMARY KEY (id),
            UNIQUE KEY uk_astudio_turn (billing_turn_id),
            KEY idx_astudio_uid (uid),
            KEY idx_astudio_created (created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """))
    db.commit()
    if not existed:
        # **首次建表时打基线**：把当前 usage_logs 的最大 id 记成每个 uid 的
        # 结算游标起点。不然平台接上计费后的第一回合会把库里所有历史行
        # （180 分钟窗口内）一起算进去，第一句话就报出几十积分。
        try:
            _seed_baseline(db)
        except Exception:  # noqa: BLE001 - 打基线失败不影响结算本身
            logger.exception("AStudio 计费基线写入失败")
    _TABLE_READY = True


def _seed_baseline(db) -> None:
    from admin.models import Account

    max_id = int(db.execute(text(
        "SELECT COALESCE(MAX(id), 0) FROM usage_logs WHERE platform=:p"
    ), {"p": PLATFORM}).scalar() or 0)
    rows = db.query(Account).filter(Account.platform == PLATFORM).all()
    now = datetime.utcnow()
    for account in rows:
        uid = str(account.uid or "")
        if not uid:
            continue
        db.execute(text("""
            INSERT IGNORE INTO astudio_turn_settlements
                (uid, billing_turn_id, state, status, last_usage_id, created_at)
            VALUES (:uid, :turn, 'baseline', 'baseline', :last_id, :now)
        """), {"uid": uid, "turn": "baseline:" + uid, "last_id": max_id,
               "now": now})
    db.commit()
    logger.info("AStudio 计费基线已写入：last_usage_id=%s", max_id)


def _account_ids(db, uid: str) -> list[int]:
    from admin.models import Account

    query = db.query(Account).filter(Account.platform == PLATFORM)
    uid = str(uid or "").strip()
    if uid:
        rows = query.filter(Account.uid == uid).all()
        if not rows:
            # 老账号 uid 可能只在 auth_json 里
            rows = [row for row in query.all()
                    if str((json.loads(row.auth_json or "{}") or {}).get("uid") or "")
                    == uid]
        return [int(row.id) for row in rows]
    return [int(row.id) for row in query.all()]


def _cursor(db, uid: str) -> int:
    """该 uid 上一次结算走到哪一条 usage 行（回合之间按 id 单调推进）。"""
    row = db.execute(text(
        "SELECT COALESCE(MAX(last_usage_id), 0) FROM astudio_turn_settlements "
        "WHERE uid=:uid"), {"uid": str(uid or "")}).scalar()
    return int(row or 0)


def _turn_rows(db, account_ids: list[int], after_id: int, minutes: int):
    if not account_ids:
        return []
    since = datetime.utcnow() - timedelta(minutes=max(1, int(minutes)))
    ids = ",".join(str(int(i)) for i in account_ids)
    rows = db.execute(text(
        "SELECT id, model, credits, prompt_tokens, completion_tokens, total_tokens "
        "FROM usage_logs WHERE platform=:p AND account_id IN (" + ids + ") "
        "AND id > :after AND created_at >= :since ORDER BY id ASC"
    ), {"p": PLATFORM, "after": int(after_id), "since": since}).fetchall()
    return rows


def _split(rows) -> dict:
    from admin.platform.astudio.core import endpoints

    general = spark = 0.0
    prompt = completion = total = 0
    models: dict[str, dict] = {}
    usage_ids = []
    for row in rows:
        rid, model, credits, p_tok, c_tok, t_tok = row
        usage_ids.append(int(rid))
        p_tok = int(p_tok or 0)
        c_tok = int(c_tok or 0)
        t_tok = int(t_tok or (p_tok + c_tok))
        prompt += p_tok
        completion += c_tok
        total += t_tok
        points = float(credits or 0)
        if points <= 0:
            points = points_for(model, t_tok)
        if endpoints.is_spark_model(model):
            spark += points
        else:
            general += points
        bucket = models.setdefault(str(model or ""), {"tokens": 0, "points": 0.0})
        bucket["tokens"] += t_tok
        bucket["points"] += points
    return {"general": general, "spark": spark, "prompt": prompt,
            "completion": completion, "total": total, "models": models,
            "usage_ids": usage_ids}


def _deductions(general: float, spark: float) -> tuple[list[dict], int]:
    """四舍五入到整数积分，且两池之和必须等于 charged（客户端强校验）。"""
    g = int(round(general)) if general > 0 else 0
    s = int(round(spark)) if spark > 0 else 0
    items = []
    if g:
        items.append({"asset_code": "GENERAL_POINTS", "amount": g})
    if s:
        items.append({"asset_code": "SPARK_POINTS", "amount": s})
    return items, g + s


def _save(db, *, uid, billing_turn_id, state, status, rated, charged,
          general, spark, stats, user_query) -> None:
    last_usage_id = max(stats["usage_ids"]) if stats["usage_ids"] else 0
    db.execute(text("""
        INSERT INTO astudio_turn_settlements
            (uid, billing_turn_id, state, status, rated_points, charged_points,
             general_points, spark_points, prompt_tokens, completion_tokens,
             total_tokens, usage_ids, models_json, user_query, last_usage_id,
             created_at)
        VALUES (:uid, :turn, :state, :status, :rated, :charged, :general,
                :spark, :prompt, :completion, :total, :ids, :models, :query,
                :last_id, :now)
        ON DUPLICATE KEY UPDATE state=:state, status=:status, rated_points=:rated,
            charged_points=:charged, general_points=:general,
            spark_points=:spark, prompt_tokens=:prompt,
            completion_tokens=:completion, total_tokens=:total,
            usage_ids=:ids, models_json=:models, user_query=:query,
            last_usage_id=GREATEST(last_usage_id, :last_id)
    """), {"uid": str(uid or ""), "turn": str(billing_turn_id or ""),
           "state": str(state or ""), "status": status, "rated": rated,
           "charged": charged, "general": general, "spark": spark,
           "prompt": stats["prompt"], "completion": stats["completion"],
           "total": stats["total"], "ids": json.dumps(stats["usage_ids"]),
           "models": json.dumps(stats["models"], ensure_ascii=False),
           "query": str(user_query or ""), "last_id": last_usage_id,
           "now": datetime.utcnow()})
    db.commit()


def settle(db, *, uid: str, billing_turn_id: str, state: str,
           user_query: str = "") -> dict:
    """结算一个回合，返回上游 `complete` 的形状（不含 flag/code 外壳）。"""
    _ensure_table(db)
    state = str(state or "success")
    account_ids = _account_ids(db, uid)
    after_id = _cursor(db, uid)
    rows = _turn_rows(db, account_ids, after_id, TURN_WINDOW_MIN)
    stats = _split(rows)

    if state == "failed":
        # 客户端强校验：failed → 必须 no_charge 且 0 积分
        _save(db, uid=uid, billing_turn_id=billing_turn_id, state=state,
              status="no_charge", rated=0, charged=0, general=0, spark=0,
              stats={"prompt": 0, "completion": 0, "total": 0,
                     "usage_ids": [], "models": {}}, user_query=user_query)
        return {"billing_turn_id": billing_turn_id, "settlement_id": None,
                "billing_state": "no_charge", "rated_points": 0,
                "charged_points": 0, "deductions": [],
                "balance_before": None, "balance_after": None}

    deductions, charged = _deductions(stats["general"], stats["spark"])
    rated = charged
    _save(db, uid=uid, billing_turn_id=billing_turn_id, state=state,
          status="settled", rated=rated, charged=charged,
          general=round(stats["general"], 4), spark=round(stats["spark"], 4),
          stats=stats, user_query=user_query)
    logger.info("AStudio 回合结算 turn=%s uid=%s state=%s 积分=%s tokens=%s",
                billing_turn_id, uid, state, charged, stats["total"])
    return {"billing_turn_id": billing_turn_id,
            "settlement_id": "ast-" + uuid.uuid4().hex[:24],
            "billing_state": "settled", "rated_points": rated,
            "charged_points": charged, "deductions": deductions,
            "balance_before": None, "balance_after": None}


def preview(db, report: dict) -> dict:
    """按客户端上报的 `ClientTurnUsageReport` 出预估（不落账、不动游标）。"""
    from admin.platform.astudio.core import endpoints

    report = report if isinstance(report, dict) else {}
    turn_id = str(report.get("billing_turn_id") or "")
    billing = report.get("billing") if isinstance(report.get("billing"), dict) else {}
    if str(billing.get("billing_state") or "") == "not_billable":
        return {"billing_turn_id": turn_id, "settlement_id": "ast-preview",
                "billing_state": "no_charge", "rated_points": 0,
                "charged_points": 0, "deductions": [],
                "balance_before": None, "balance_after": None}
    general = spark = 0.0
    for usage in report.get("model_usages") or []:
        if not isinstance(usage, dict):
            continue
        model = str(usage.get("effective_model") or usage.get("requested_model") or "")
        tokens = int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
        points = points_for(model, tokens)
        if endpoints.is_spark_model(model):
            spark += points
        else:
            general += points
    deductions, charged = _deductions(general, spark)
    return {"billing_turn_id": turn_id, "settlement_id": "ast-preview",
            "billing_state": "settled", "rated_points": charged,
            "charged_points": charged, "deductions": deductions,
            "balance_before": None, "balance_after": None}


def query(db, turn_id: str) -> dict | None:
    """按回合 id 读回已结算记录（`/v1/billing/usage/query` 的查询分支）。"""
    _ensure_table(db)
    row = db.execute(text(
        "SELECT billing_turn_id, status, rated_points, charged_points, "
        "general_points, spark_points FROM astudio_turn_settlements "
        "WHERE billing_turn_id=:turn AND status <> 'baseline' LIMIT 1"),
        {"turn": str(turn_id or "")}).fetchone()
    if row is None:
        return None
    deductions, charged = _deductions(float(row[4] or 0), float(row[5] or 0))
    return {"billing_turn_id": row[0], "settlement_id": "ast-" + str(row[0]),
            "billing_state": row[1] if row[1] in ("settled", "no_charge") else "settled",
            "rated_points": float(row[2] or 0), "charged_points": charged,
            "deductions": deductions, "balance_before": None,
            "balance_after": None}


def summary(db, *, uid: str = "", days: int = 7, limit: int = 200) -> dict:
    """控制台「用量查询」：结算流水 + 合计。"""
    _ensure_table(db)
    since = datetime.utcnow() - timedelta(days=max(1, int(days)))
    clause = "WHERE created_at >= :since AND status <> 'baseline'"
    params = {"since": since, "limit": max(1, min(int(limit), 1000))}
    if uid:
        clause += " AND uid = :uid"
        params["uid"] = str(uid)
    rows = db.execute(text(
        "SELECT billing_turn_id, uid, state, status, charged_points, "
        "general_points, spark_points, prompt_tokens, completion_tokens, "
        "total_tokens, models_json, created_at FROM astudio_turn_settlements "
        + clause + " ORDER BY id DESC LIMIT :limit"), params).fetchall()
    items = [{"billing_turn_id": r[0], "uid": r[1], "state": r[2],
              "billing_state": r[3], "charged_points": float(r[4] or 0),
              "general_points": float(r[5] or 0),
              "spark_points": float(r[6] or 0),
              "prompt_tokens": int(r[7] or 0),
              "completion_tokens": int(r[8] or 0),
              "total_tokens": int(r[9] or 0),
              "models": json.loads(r[10] or "{}"),
              "created_at": r[11].isoformat() if r[11] else None}
             for r in rows]
    total_points = sum(item["charged_points"] for item in items)
    total_tokens = sum(item["total_tokens"] for item in items)
    return {"platform": PLATFORM, "unit": "credits", "days": days,
            "points_per_1k": points_per_1k(), "total_points": total_points,
            "total_tokens": total_tokens, "count": len(items), "items": items}
