"""Account ownership shared by key management and every gateway selection path."""
import json

from fastapi import HTTPException
from sqlalchemy import false, func, or_, select, tuple_

from admin.models import Account, ApiKey


_MISSING_KEY = object()
_REROUTE_PROOF = "_wb_account_reroute_proof"
_REROUTE_TOKEN = object()


def _source_key(key):
    """Resolve delegated views without accepting cycles or unbounded chains."""
    seen = set()
    for _ in range(16):
        if key is None or id(key) in seen:
            return None
        seen.add(id(key))
        try:
            source = getattr(key, "_key", _MISSING_KEY)
        except Exception:  # noqa: BLE001 - malformed views fail closed
            return None
        if source is _MISSING_KEY:
            return key
        key = source
    return None


def _storage_platform(value):
    platform = str(value or "").strip().lower()
    if platform:
        try:
            from admin.platform import registry

            spec = registry.get(platform)
            if spec is not None:
                return spec.storage()
        except Exception:  # noqa: BLE001 - keep the restrictive raw platform
            pass
    return platform


def _binding_signature(key):
    return (getattr(key, "id", None), getattr(key, "platform", None),
            getattr(key, "account_id", None), getattr(key, "account_ids", None))


def _has_account_binding(key):
    if getattr(key, "account_id", None):
        return True
    raw = getattr(key, "account_ids", "") or ""
    if not raw:
        return False
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return True
    return value != []


class _RerouteProbeKey:
    """Candidate-only view; it never authorizes execution on another platform."""
    __slots__ = ("_key",)

    def __init__(self, key):
        self._key = key

    @property
    def platform(self):
        return ""

    def __getattr__(self, name):
        return getattr(self._key, name)


class _AuthorizedRerouteKey(_RerouteProbeKey):
    __slots__ = ("_scope", "_target", "_signature")


def reroute_probe_key(key):
    """Keep main's candidate search while retaining the original binding scope."""
    original = _source_key(key)
    if original is None:
        raise ValueError("改道候选缺少有效 API Key")
    return _RerouteProbeKey(original)


def authorized_reroute_key(request, key, target_platform):
    """Issue a request-local view only after dispatch confirms its target."""
    original = _source_key(key)
    scope = request.scope
    target = _storage_platform(target_platform)
    if (original is None or key is not original or not target
            or scope.get("_wb_api_key") is not original):
        raise ValueError("改道授权缺少原始 API Key 或请求来源")
    if (str(request.headers.get("x-platform") or "").strip()
            or str(request.query_params.get("platform") or "").strip()):
        raise ValueError("显式平台选择不能获得自动改道授权")
    platform = _storage_platform(getattr(original, "platform", ""))
    if platform and platform != target and _has_account_binding(original):
        raise ValueError("独占账号不能跨越 API Key 的原平台范围")
    view = _AuthorizedRerouteKey(original)
    view._scope = scope
    view._target = target
    view._signature = _binding_signature(original)
    scope[_REROUTE_PROOF] = (_REROUTE_TOKEN, view, original, target, view._signature)
    return view


def _valid_reroute(key, original, target=None, request_scope=None):
    if type(key) is not _AuthorizedRerouteKey or key._key is not original:
        return False
    scope = key._scope
    if request_scope is not None and request_scope is not scope:
        return False
    proof = scope.get(_REROUTE_PROOF)
    return bool(
        isinstance(proof, tuple) and len(proof) == 5
        and proof[0] is _REROUTE_TOKEN and proof[1] is key and proof[2] is original
        and proof[3] == key._target and proof[4] == key._signature
        and _binding_signature(original) == key._signature
        and scope.get("_wb_api_key") is key
        and (target is None or target == key._target)
    )


def key_platform_allowed(key, target_platform, *, request_scope=None):
    """Apply the original platform or a valid dispatch authorization for this target."""
    if key is None:
        return True  # management calls can omit a key; gateways authenticate first
    original = _source_key(key)
    target = _storage_platform(target_platform)
    if original is None or not target or type(key) is _RerouteProbeKey:
        return False
    if type(key) is _AuthorizedRerouteKey:
        return _valid_reroute(key, original, target, request_scope)
    platform = _storage_platform(getattr(original, "platform", ""))
    return not platform or platform == target


def _owned_pairs(db):
    """每个 Key 独占的账号：`{key_id: set(account_id)}`。

    两种独占形态都要收进来：
      * `account_id`（单选，旧行为）
      * `account_ids`（JSON 数组，多选）

    ## 为什么必须合起来看（这是个真实事故）

    选号时"排除别人独占的号"那段只检查 `ApiKey.account_id`（单选），
    **完全没看 `account_ids`（多选）**。于是只要一个账号是通过「多选」
    绑定的，公共池和平台独占的 Key 都还能照常打到它 ——
    用户实测：「设置了独占，其他 Key 还能打到这个账号」。
    """
    out: dict[int, set[int]] = {}

    def add(key_id, acc_id):
        try:
            aid = int(acc_id)
        except (TypeError, ValueError):
            return
        if aid > 0:
            out.setdefault(int(key_id), set()).add(aid)

    for key in (db.query(ApiKey)
                .filter(or_(ApiKey.account_id.is_not(None),
                            ApiKey.account_ids.is_not(None),
                            ApiKey.account_ids != ""))
                .all()):
        add(key.id, key.account_id)
        for aid in _multi_ids(key):
            add(key.id, aid)
    return out


def _uid_set(db, account_ids) -> set[tuple[str, str]]:
    """同一上游身份由落库平台和 UID 共同确定。"""
    if not account_ids:
        return set()
    rows = (db.query(Account.platform, Account.uid)
            .filter(Account.id.in_(list(account_ids)), Account.uid.is_not(None),
                    Account.uid != "").all())
    return {(platform or "workbuddy", uid) for platform, uid in rows if uid}


def scope_accounts(query, account_id=None, key_id=None, key=None):
    """按 API Key 的绑定约束收窄账号池。

    ## 优先级（从高到低）

        1. `account_ids` 非空   -> 只用这些账号（多选独占）
        2. `account_id` 非空    -> 单账号独占（旧行为）
        3. `platform` 非空      -> 只在该平台的公共池里选
        4. 都不设               -> 全平台公共池

    ## 为什么要 `key` 参数

    调用点很多（_select_account / _transient_cool_fallback /
    _no_account_reason / 模型列表 …），逐个加散参数要改十几处。
    传整个 ApiKey 对象最省，以后新增约束也不用再改签名。
    """
    view = key
    if key is not None:
        key = _source_key(key)
        if key is None:
            return query.filter(false())
        if type(view) is _AuthorizedRerouteKey and not _valid_reroute(view, key):
            return query.filter(false())
    try:
        own_id = int((getattr(key, "id", 0) if key is not None else key_id) or 0)
        if key is not None and key_id and int(key_id) != own_id:
            return query.filter(false())
    except (TypeError, ValueError, OverflowError):
        return query.filter(false())
    # With a key, explicit selectors can only narrow its original account pool.
    # Without a key, retain the administrator's account/key diagnostic pair.
    if key is not None and account_id:
        query = query.filter(Account.id == account_id)

    def not_others(query):
        """排除**别的 Key** 独占的账号（两种绑定形态 + 同 UID 都算）。"""
        pairs = _owned_pairs(query.session)
        foreign: set[int] = set()
        for owner_key, acc_ids in pairs.items():
            if owner_key == own_id:
                continue                      # 自己独占的留着
            foreign |= acc_ids
        # 同 UID 的重复记录也一起排除：否则换个 id 就能绕过独占
        foreign_uids = _uid_set(query.session, foreign)
        if not foreign and not foreign_uids:
            return query
        cond = []
        if foreign:
            cond.append(~Account.id.in_(list(foreign)))
        if foreign_uids:
            identity = tuple_(func.coalesce(func.nullif(Account.platform, ""),
                                            "workbuddy"), Account.uid)
            cond.append(or_(Account.uid.is_(None), Account.uid == "",
                            ~identity.in_(list(foreign_uids))))
        return query.filter(*cond)

    # Bindings always intersect the original platform. Only an unbound probe
    # can explore other pools; execution requires dispatch's request-local proof.
    platform = _storage_platform(getattr(key, "platform", "")) if key is not None else ""
    if key is not None and not account_id and not _has_account_binding(key):
        if type(view) is _RerouteProbeKey:
            platform = ""
        elif type(view) is _AuthorizedRerouteKey:
            platform = view._target
    if platform:
        query = query.filter(func.coalesce(func.nullif(Account.platform, ""),
                                            "workbuddy") == platform)

    # ---- 1) 多选独占 ----
    ids = _multi_ids(key) if key is not None else []
    if ids:
        return query.filter(Account.id.in_(ids))

    # ---- 2) 单账号独占；有 Key 时不能用散参替换原绑定 ----
    bound = getattr(key, "account_id", None) if key is not None else account_id
    if bound:
        owner = select(ApiKey.id).where(
            ApiKey.id == own_id,
            ApiKey.account_id == bound,
            ApiKey.status == "active").exists()
        return query.filter(Account.id == bound, owner)

    # Nonempty invalid multi-bindings cannot silently become a public key.
    # A valid single binding above remains the restricted legacy fallback.
    if key is not None and _has_account_binding(key):
        return query.filter(false())

    # ---- 3/4) 平台公共池或全平台公共池 ----
    return not_others(query)


def _multi_ids(key) -> list[int]:
    """解析 Key 的 `account_ids`（JSON 字符串）。"""
    raw = getattr(key, "account_ids", "") or ""
    if not raw:
        return []
    try:
        import json

        value = json.loads(raw)
        if isinstance(value, list):
            ids = []
            for item in value:
                if isinstance(item, bool) or not str(item).isdigit():
                    continue
                try:
                    aid = int(item)
                except (ValueError, TypeError, OverflowError):
                    continue
                if aid > 0:
                    ids.append(aid)
            return ids
    except (ValueError, TypeError):
        pass
    return []


def lock_account_bindings(db):
    """Keep SQLite reservation reads and the caller's commit in one write slot.

    SQLite ignores SELECT FOR UPDATE. A no-row write also works after the
    caller has opened a transaction; it leaves all account data unchanged.
    The caller must commit or roll back to release the reservation.
    """
    if db.get_bind().dialect.name == "sqlite":
        db.connection().exec_driver_sql("UPDATE accounts SET id = id WHERE 0")


def validate_binding(db, account_id, key_id=None):
    if account_id in (None, 0, "0", ""):
        return None
    try:
        aid = int(account_id)
        if isinstance(account_id, bool) or str(aid) != str(account_id) or aid < 1:
            raise ValueError
    except (ValueError, TypeError, OverflowError):
        raise HTTPException(400, "账号 ID 必须是正整数或 0（不绑定）") from None
    lock_account_bindings(db)
    account = db.query(Account).filter(Account.id == aid).populate_existing().first()
    if not account:
        raise HTTPException(400, f"账号 #{aid} 不存在")
    # Serialize reservations even when legacy rows share the same upstream UID.
    peers = db.query(Account).filter(
        or_(Account.id == aid,
            (func.coalesce(func.nullif(Account.platform, ""), "workbuddy")
             == (account.platform or "workbuddy"))
            & (Account.uid == account.uid) & (Account.uid != ""))
    ).order_by(Account.id).populate_existing().with_for_update().all()
    if not any(a.id == aid for a in peers):
        raise HTTPException(400, f"账号 #{aid} 不存在")
    peer_ids = {a.id for a in peers}
    conflicts = (db.query(ApiKey)
                 .filter(or_(ApiKey.account_id.in_(peer_ids),
                             ApiKey.account_ids != ""))
                 .populate_existing().with_for_update().all())
    for owner in conflicts:
        if key_id and owner.id == key_id:
            continue
        owned_ids = set(_multi_ids(owner))
        if owner.account_id:
            owned_ids.add(owner.account_id)
        if owned_ids & peer_ids:
            raise HTTPException(409, "该账号已被其他 API Key 独占绑定，请先解除原绑定")
    return aid


def validate_bindings(db, account_ids, key_id=None) -> list[int]:
    """校验多选账号（每个都要合法且未被别的 Key 独占）。

    与 `validate_binding` 同口径，只是批量。**任一失败就整体失败** ——
    部分成功会让用户以为全绑上了。
    """
    if not account_ids:
        return []
    out: list[int] = []
    for raw in account_ids:
        aid = validate_binding(db, raw, key_id)
        if aid and aid not in out:
            out.append(aid)
    return out


def binding_owners(db):
    """Map single/multi reservations and same-platform duplicates for display."""
    # 只用 id/uid 两个列，auth_json（.info 原文，每行几 KB）defer 掉 ——
    # /api/accounts 每次列表都会走到这里，账号池大时白读几十 MB。
    rows = db.query(Account.id, Account.platform, Account.uid).all()
    keys = {}
    for key in (db.query(ApiKey)
                .filter(or_(ApiKey.account_id.is_not(None), ApiKey.account_ids != ""))
                .order_by(ApiKey.id).all()):
        owned = set(_multi_ids(key))
        if key.account_id:
            owned.add(key.account_id)
        for account_id in owned:
            keys.setdefault(account_id, key)
    by_uid = {(a.platform or "workbuddy", a.uid): keys[a.id]
              for a in rows if a.uid and a.id in keys}
    return {a.id: keys.get(a.id) or by_uid.get((a.platform or "workbuddy", a.uid))
            for a in rows}
