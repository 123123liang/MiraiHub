"""按账号绑定的设备身份台账（`x-kso-device-id` + `wpsua` 的 machineId）。

## 为什么要台账，而不是按 uid 现推

原来 `x-kso-device-id` 是 `sha256("magpie-lingxi-device")` —— 全站一个常量，
上游按设备聚合一次就把几十个号并成一簇，封一个带一串。
后来改成「按 uid 派生」：值确实一人一个了，但**仍然是算出来的**，两个问题：

1. **可推导 = 可归因**。算法在源码里，只要知道 uid 就能算出同一个设备号。
   一个部署的号被算出来，等于把「这批号是同一个操作者」这件事直接交出去。
2. **没有绑定这件事**。派生是每次现算的纯函数，没有名单、没有容量、
   没有「这个设备上挂了几个号」的观察面 —— 出问题时无法回答
   「这台设备到底被谁用过」。

所以改成和 marvis 的 qimei 台账同一套思路：**一次分配、落盘、按账号绑定**。

## 形态

客户端取的是物理网卡 MAC（`os.networkInterfaces()`，Windows 上是
`aa-bb-cc-dd-ee-ff` 这种**短横线**小写），所以生成值也必须是这个形态：

    device_id  = "aa-bb-cc-dd-ee-ff"     6 字节，单播位清零、本地管理位清零
    machine_id = 32 位 hex               对应客户端的 node-machine-id

⚠ 原来派生的值里有 `4f:6a:…` 这种**首字节是奇数**的，那是组播地址，
真正的网卡不会是它 —— 生成器在这一层就挡掉了。

## 容量：一台设备挂一个号

`MAX_OWNERS_PER_DEVICE` 默认 **1**。理由：客户端的 MAC 是**每台机器一个**，
一台真机上不可能同时是两台设备。挂 2 个号在形态上就自相矛盾。
（marvis 的 qimei 是 2，那是因为那边一台真机能登多个号，别照抄。）

## 状态文件

`device_pool.json`（可用 `ADMIN_WPS_LINGXI_DEVICE_POOL` 覆盖路径）。
仓库只提交 `device_pool.example.json`；文件不存在 = 空台账，首次分配时创建。

**只在台账变化时写盘**（分配 / 轮换 / 手工 pin），请求热路径只读内存，
不会因为每个请求写文件。

## CLI

    python -m admin.platform.wps_lingxi.core.device_pool --status
    python -m admin.platform.wps_lingxi.core.device_pool --assign 1545614496
    python -m admin.platform.wps_lingxi.core.device_pool --rotate 756429240
    python -m admin.platform.wps_lingxi.core.device_pool --pin 1545614496 4f-6a-19-40-75-62
    python -m admin.platform.wps_lingxi.core.device_pool --release 756429240
    python -m admin.platform.wps_lingxi.core.device_pool --prune
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import pathlib
import re
import secrets
import threading
from datetime import datetime, timezone

logger = logging.getLogger("admin.platform.wps_lingxi.device_pool")

_HERE = pathlib.Path(__file__).resolve().parent
DEFAULT_PATH = _HERE / "device_pool.json"

VERSION = 1
MAC_RE = re.compile(r"^[0-9a-f]{2}(-[0-9a-f]{2}){5}$")
MACHINE_RE = re.compile(r"^[0-9a-f]{32}$")

_lock = threading.RLock()
_state: dict | None = None          # {"version": int, "devices": {...}}
_index: dict[str, str] | None = None  # account_key -> mac
_loaded_from = ""


# ---------------------------------------------------------------------------
# 环境
# ---------------------------------------------------------------------------
def _path() -> pathlib.Path:
    value = (os.getenv("ADMIN_WPS_LINGXI_DEVICE_POOL") or "").strip()
    return pathlib.Path(value).expanduser() if value else DEFAULT_PATH


def max_owners() -> int:
    raw = (os.getenv("ADMIN_WPS_LINGXI_MAX_OWNERS") or "1").strip()
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return 1


def forced_device_id() -> str:
    """全局强制值（排障/复现用）。设了就完全绕过台账。"""
    value = (os.getenv("ADMIN_WPS_LINGXI_DEVICE_ID") or "").strip()
    return normalize_mac(value) if value else ""


def auto_assign() -> bool:
    return (os.getenv("ADMIN_WPS_LINGXI_DEVICE_AUTOASSIGN") or "1").strip() != "0"


def adopt_legacy() -> bool:
    """首次分配时是否沿用旧的「按 uid 派生」值。

    默认 **否** —— 派生值可被任何人算出来，沿用等于把可归因性留着。
    只有在「这个号动了设备就会掉」的场景才开：
    `ADMIN_WPS_LINGXI_DEVICE_ADOPT_DERIVED=1`，或者用 `--pin` 精确指定。
    """
    return (os.getenv("ADMIN_WPS_LINGXI_DEVICE_ADOPT_DERIVED") or "").strip() == "1"


# ---------------------------------------------------------------------------
# 形态
# ---------------------------------------------------------------------------
def normalize_mac(value: str) -> str:
    """任意分隔符 → `aa-bb-cc-dd-ee-ff`（小写短横线）。

    形态不合法直接抛错 —— 发一个结构异常的设备号出去，比不发更糟：
    上游会把它记成「这个号的设备指纹坏了」。
    """
    text = (value or "").strip().lower()
    digits = re.sub(r"[^0-9a-f]", "", text)
    if len(digits) != 12:
        raise ValueError("设备号须为 12 位十六进制（MAC 形态）")
    first = int(digits[:2], 16)
    if first & 0x01:
        raise ValueError("设备号首字节是组播位，真网卡不会是它")
    return "-".join(digits[i:i + 2] for i in range(0, 12, 2))


def generate_mac() -> str:
    """生成一个形态上像真网卡的 MAC：单播、全局管理（有 OUI 语义）。"""
    raw = bytearray(secrets.token_bytes(6))
    raw[0] &= 0xFC          # 清组播位 + 清「本地管理」位
    if raw[0] == 0:
        raw[0] = 0x04       # 避开 00:00:00:00:00:00 这种明显假货
    return "-".join("%02x" % b for b in raw)


def generate_machine_id() -> str:
    return secrets.token_hex(16)


def legacy_derived_mac(account_key: str) -> str:
    """旧口径（2026-12-01 之前）：`sha256("wps-lingxi-device:" + key)` 前 12 位。

    仅用于迁移（`--pin` / `ADOPT_DERIVED`）。**新分配一律不用它**，
    也不保证形态合法（旧值首字节可能是奇数组播位）。
    """
    digest = hashlib.sha256(("wps-lingxi-device:%s" % account_key).encode()).hexdigest()[:12]
    return "-".join(digest[i:i + 2] for i in range(0, 12, 2))


# ---------------------------------------------------------------------------
# 台账读写
# ---------------------------------------------------------------------------
def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _empty() -> dict:
    return {"version": VERSION, "devices": {}}


def _reindex(state: dict) -> dict:
    index = {}
    for mac, entry in state.get("devices", {}).items():
        for owner in entry.get("owners", []):
            index[str(owner)] = mac
    return index


def _read_file(path: pathlib.Path) -> dict:
    global _loaded_from
    if not path.is_file():
        _loaded_from = "%s (缺失=空台账)" % path
        return _empty()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        # 台账坏了宁可起不来逻辑走空表 + 大声报错，也不要静默覆盖用户数据
        logger.error("设备台账解析失败 %s: %s", path, exc)
        _loaded_from = "%s (解析失败)" % path
        return _empty()
    if not isinstance(raw, dict) or not isinstance(raw.get("devices"), dict):
        logger.error("设备台账结构非法 %s", path)
        _loaded_from = "%s (结构非法)" % path
        return _empty()
    raw.setdefault("version", VERSION)
    _loaded_from = str(path)
    return raw


def _write_file(path: pathlib.Path, state: dict) -> bool:
    """原子写：临时文件 + `os.replace`，写失败只告警不阻断请求。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True),
                       encoding="utf-8")
        os.replace(tmp, path)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("设备台账写盘失败 %s: %s（本次改动只在内存里生效）", path, exc)
        return False


def _load() -> dict:
    global _state, _index
    with _lock:
        if _state is None:
            _state = _read_file(_path())
            _index = _reindex(_state)
        return _state


def reload() -> None:
    """丢掉内存副本，下次调用重新读盘（改完台账文件/Cli 操作后用）。"""
    global _state, _index
    with _lock:
        _state = None
        _index = None
        _load()


def _flush() -> None:
    global _state, _index
    with _lock:
        if _state is None:
            return
        _index = _reindex(_state)
        _write_file(_path(), _state)


def validate() -> list[str]:
    """检查台账是否合法，返回问题列表（空 = 干净）。

    不抛错，交给调用方决定：CLI 打印，服务启动时只记日志 ——
    设备台账不该成为「进程起不来」的理由，但也不许带病静默跑。
    """
    state = _load()
    problems = []
    owners_seen: dict[str, list[str]] = {}
    limit = max_owners()
    for mac, entry in state.get("devices", {}).items():
        if not MAC_RE.match(mac):
            problems.append("设备号形态非法: %s" % mac)
            continue
        owners = [str(o) for o in (entry.get("owners") or [])]
        if len(set(owners)) != len(owners):
            problems.append("%s 的 owners 有重复项" % mac)
        if len(set(owners)) > limit:
            problems.append("%s 挂了 %d 个号，超过上限 %d"
                            % (mac, len(set(owners)), limit))
        for owner in set(owners):
            owners_seen.setdefault(owner, []).append(mac)
    for owner, macs in owners_seen.items():
        if len(macs) > 1:
            problems.append("账号 %s 同时挂在 %s 上" % (owner, ", ".join(macs)))
    machine_ids = {}

    def _check_mid(entry, mac):
        mid = entry.get("machine_id")
        if mid is None:
            return
        if not MACHINE_RE.match(str(mid)):
            problems.append("%s 的 machine_id 形态非法" % mac)
        elif mid in machine_ids:
            problems.append("%s 与 %s 共用 machine_id" % (mac, machine_ids[mid]))
        else:
            machine_ids[mid] = mac

    for mac, entry in state.get("devices", {}).items():
        _check_mid(entry, mac)
    # 台账写不进去 = 每次重启都重新分配设备 = 设备号在下游一直跳，本身就是风控信号。
    target = _path()
    if not target.parent.exists():
        problems.append("台账目录不存在：%s" % target.parent)
    elif not os.access(str(target.parent), os.W_OK):
        problems.append("台账目录不可写：%s（重启会重新分配设备）" % target.parent)
    return problems


# ---------------------------------------------------------------------------
# 对外接口
# ---------------------------------------------------------------------------
def _identity(mac: str, entry: dict) -> dict:
    return {"device_id": mac, "machine_id": str(entry.get("machine_id") or ""),
            "source": str(entry.get("source") or ""),
            "created_at": entry.get("created_at"),
            "rotated_at": entry.get("rotated_at"),
            "last_ok_at": entry.get("last_ok_at")}


def lookup(account_key: str) -> dict | None:
    """只查不建。"""
    if not account_key:
        return None
    state = _load()
    with _lock:
        mac = (_index or {}).get(str(account_key))
    if not mac:
        return None
    return _identity(mac, state["devices"][mac])


def assign(account_key: str, *, mac: str = "", source: str = "generated",
           fresh: bool = False) -> dict:
    """给账号分配一台设备。

    * 已绑定且没指定 `mac`、也没要 `fresh` → 原样返回（**不换设备**）
    * 指定 `mac` → pin 到那台（会从旧设备上摘掉，算一次轮换）
    * `fresh=True` 或都没有 → 生成一台新设备
    """
    key = (account_key or "").strip()
    if not key:
        raise ValueError("缺少账号键")
    state = _load()
    with _lock:
        existing = (_index or {}).get(key)
        if existing and not mac and not fresh:
            return _identity(existing, state["devices"][existing])
        want = normalize_mac(mac) if mac else generate_mac()
        if existing and want == existing:
            return _identity(existing, state["devices"][existing])
        entry = state["devices"].get(want)
        if entry is None:
            entry = {"owners": [], "machine_id": generate_machine_id(),
                     "source": source, "created_at": _now(), "rotated_at": None}
            state["devices"][want] = entry
        owners = [str(o) for o in (entry.get("owners") or []) if str(o) != key]
        if len(owners) >= max_owners():
            raise ValueError("设备 %s 名额已满（上限 %d），换一台再分配"
                             % (want, max_owners()))
        entry["owners"] = owners + [key]
        if existing:
            old = state["devices"].get(existing)
            if old is not None:
                old["owners"] = [o for o in (old.get("owners") or []) if str(o) != key]
                if not old["owners"]:
                    old["released_at"] = _now()
            entry["rotated_at"] = _now()
        _flush()
    logger.warning("设备台账变更：账号 %s → %s（source=%s）", key, want, source)
    return _identity(want, entry)


def for_account(account_key: str) -> dict:
    """请求热路径入口：有就返回，没有就分配（`AUTOASSIGN=0` 时退回临时值）。

    只在**首次**分配时写盘；已绑定的号这条路径是纯内存读。
    """
    force = forced_device_id()
    if force:
        return {"device_id": force, "machine_id": _fallback_machine_id(), "source": "forced"}
    if not account_key:
        # 没有账号键（Cookie 里既无 uid 也无 sid）—— 不能凭空造一台设备，
        # 那样同一个进程里所有「无键」请求会共用一个临时值，反而是新坑。
        return {"device_id": _fallback_device_id(), "machine_id": _fallback_machine_id(),
                "source": "fallback"}
    found = lookup(account_key)
    if found is not None:
        return found
    if not auto_assign():
        return {"device_id": _fallback_device_id(), "machine_id": _fallback_machine_id(),
                "source": "disabled"}
    source = "generated"
    seed = ""
    if adopt_legacy():
        try:
            seed = normalize_mac(legacy_derived_mac(account_key))
            source = "legacy-adopted"
        except ValueError:
            seed = ""
    return assign(account_key, mac=seed, source=source)


def rotate(account_key: str, *, source: str = "rotated") -> dict:
    """给账号换一台全新设备（旧设备保留在台账里，owner 清空，可被下次分配复用）。

    什么时候该用：设备已经被上游盯上（该号封了 / 一直被风控），
    换设备是唯一能脱离旧设备记录的动作。**换号但复用旧设备等于自投**。
    """
    return assign(account_key, source=source, fresh=True)


def _parse_time(stamp) -> datetime | None:
    if not stamp:
        return None
    try:
        moment = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _is_after(left, right) -> bool:
    """`left` 是否晚于 `right`（任一方解析失败都返回 False）。

    用解析后比，不用字符串比 —— 时间戳含微秒和不含微秒时，
    字典序会给出反直觉的结果。
    """
    a, b = _parse_time(left), _parse_time(right)
    if a is None or b is None:
        return False
    return a > b


def rotate_cooldown_hours() -> float:
    raw = (os.getenv("ADMIN_WPS_LINGXI_ROTATE_COOLDOWN_H") or "6").strip()
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 6.0


def _age_hours(stamp) -> float | None:
    """ISO 时间戳距今多少小时；解析不了返回 None（当作「很久以前」）。"""
    if not stamp:
        return None
    try:
        text = str(stamp).replace("Z", "+00:00")
        moment = datetime.fromisoformat(text)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - moment).total_seconds() / 3600.0)
    except (TypeError, ValueError):
        return None


def maybe_rotate(account_key: str, *, reason: str = "",
                 cooldown_hours: float | None = None) -> dict:
    """**出问题才换**：一号一台设备、绑死；只有这个号真被上游打了才换。

    这就是对接上游风控的正确姿势。三道闸，缺一不可：

    1. **冷却窗口**（默认 6 小时）—— 禁言期重试会反复触发，每次都换
       等于把干净设备一台台烧掉，而且设备号高频变动本身是异常信号。
    2. **一次禁言只换一次** —— 比 `last_ok_at`（这个号最后一次成功出内容
       的时间）：如果 `rotated_at` 已经晚于它，说明这一轮禁言我们已经换过了，
       再换没有意义。等它成功跑通一次，`last_ok_at` 推上去，下次再禁言才会再换。
    3. 冷却 + 禁言周期都不满足时，**原样返回**，不动设备。
    """
    key = (account_key or "").strip()
    if not key:
        raise ValueError("缺少账号键")
    cooldown = rotate_cooldown_hours() if cooldown_hours is None else cooldown_hours
    current = lookup(key)
    if current is None:
        return assign(key, source="generated")
    rotated = current.get("rotated_at")
    last_ok = current.get("last_ok_at")
    # 同一个时间点（同一秒内换过又成功）按「已换过」处理，保守不换。
    if rotated and not _is_after(last_ok, rotated):
        logger.info("账号 %s 本轮禁言已换过设备（rotated=%s，last_ok=%s），沿用 %s",
                    key, rotated, last_ok, current["device_id"])
        return current
    age = _age_hours(rotated) if rotated else None
    if age is not None and cooldown > 0 and age < cooldown:
        logger.info("设备轮换冷却中：账号 %s 上次轮换 %.1fh 前（冷却 %.1fh），沿用 %s",
                    key, age, cooldown, current["device_id"])
        return current
    return rotate(key, source="auto:%s" % (reason or "problem"))


#: `touch_success` 的写盘节流：同一个号 10 分钟内只更新一次 `last_ok_at`。
#: 成功是热路径，不能每个请求都写文件。
_OK_FLUSH_SECONDS = 600.0
_last_ok_flush: dict[str, float] = {}


def touch_success(account_key: str) -> None:
    """记一笔「这个号用这台设备成功出过内容」。

    只用来判定「这一轮禁言有没有换过设备」，所以允许节流、允许重启丢失
    ——退化的后果只是重启后再多换一次，不会误换。
    """
    key = (account_key or "").strip()
    if not key:
        return
    import time as _time
    now = _time.monotonic()
    if now - _last_ok_flush.get(key, 0) < _OK_FLUSH_SECONDS:
        return
    _last_ok_flush[key] = now
    state = _load()
    with _lock:
        mac = (_index or {}).get(key)
        entry = state["devices"].get(mac) if mac else None
        if entry is None:
            return
        entry["last_ok_at"] = _now()
        _flush()


def release(account_key: str) -> bool:
    """把账号从设备上摘掉（删号时用）。设备本身保留，可能被下次分配复用。"""
    key = (account_key or "").strip()
    state = _load()
    with _lock:
        mac = (_index or {}).get(key)
        if not mac:
            return False
        entry = state["devices"].get(mac)
        if entry is None:
            return False
        entry["owners"] = [o for o in (entry.get("owners") or []) if str(o) != key]
        if not entry["owners"]:
            entry["pruned_at"] = _now()
        _flush()
    return True


def prune() -> list[str]:
    """摘掉台账里已经删掉的号（调用方给活跃 uid 集合）。

    这里只做「本地自洽」的部分：把空设备标记为可复用，不动非空设备。
    跨库对账（哪个 uid 还在）由 CLI 的 `--prune` 配合 `--reconcile` 做。
    """
    state = _load()
    freed = []
    with _lock:
        for mac, entry in state.get("devices", {}).items():
            if not entry.get("owners"):
                freed.append(mac)
        if freed:
            _flush()
    return freed


def snapshot() -> dict:
    """只读快照：`{device_id: entry}`。给管理端列表用，不改台账。"""
    state = _load()
    with _lock:
        return {mac: dict(entry) for mac, entry in state.get("devices", {}).items()}


def stats() -> dict:
    state = _load()
    devices = state.get("devices", {})
    free = sum(1 for entry in devices.values() if not entry.get("owners"))
    return {"path": str(_path()), "loaded_from": _loaded_from,
            "devices": len(devices), "free_devices": free,
            "bound_accounts": sum(len(e.get("owners") or []) for e in devices.values()),
            "max_owners": max_owners(), "auto_assign": auto_assign(),
            "adopt_legacy": adopt_legacy(), "problems": validate()}


# ---------------------------------------------------------------------------
# 无账号键时的兜底（不是正常路径）
# ---------------------------------------------------------------------------
_fallback_device = ""
_fallback_machine = ""


def _fallback_device_id() -> str:
    """Cookie 里挖不出账号键时的兜底：进程内固定，形如真网卡。

    比回落旧的 `sha256("magpie-lingxi-device")` 好 —— 至少和别人的部署撞不上。
    """
    global _fallback_device
    if _fallback_device:
        return _fallback_device
    raw = hashlib.sha256(("wps-lingxi-fallback:%s" % _host_seed()).encode()).hexdigest()[:12]
    try:
        _fallback_device = normalize_mac(raw)
    except ValueError:
        _fallback_device = generate_mac()
    return _fallback_device


def _fallback_machine_id() -> str:
    global _fallback_machine
    if not _fallback_machine:
        _fallback_machine = hashlib.sha256(
            ("wps-lingxi-machine:%s" % _host_seed()).encode()).hexdigest()[:32]
    return _fallback_machine


def _host_seed() -> str:
    try:
        import socket
        return socket.gethostname() or "lingxi"
    except Exception:  # noqa: BLE001
        return "lingxi"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _main(argv: list[str]) -> int:
    import sys

    def out(line=""):
        sys.stdout.write(str(line) + "\n")

    if "--status" in argv or not [a for a in argv if a.startswith("--")]:
        info = stats()
        out("台账      : %s" % info["path"])
        out("来源      : %s" % info["loaded_from"])
        out("设备数    : %d（空闲 %d）" % (info["devices"], info["free_devices"]))
        out("已绑定号  : %d" % info["bound_accounts"])
        out("每台上限  : %d" % info["max_owners"])
        out("自动分配  : %s   沿用派生值: %s"
            % (info["auto_assign"], info["adopt_legacy"]))
        if info["problems"]:
            out("问题      :")
            for item in info["problems"]:
                out("  - %s" % item)
        else:
            out("问题      : 无")
        state = _load()
        for mac, entry in sorted(state.get("devices", {}).items()):
            owners = ",".join(entry.get("owners") or []) or "(空)"
            out("  %s  %s  owners=%s" % (mac, entry.get("source") or "-", owners))
        return 0

    if "--assign" in argv:
        keys = [a for a in argv[argv.index("--assign") + 1:] if not a.startswith("--")]
        for key in keys:
            ident = for_account(key)
            out("%s -> %s (%s)" % (key, ident["device_id"], ident["source"]))
        return 0

    if "--rotate" in argv:
        keys = [a for a in argv[argv.index("--rotate") + 1:] if not a.startswith("--")]
        for key in keys:
            ident = rotate(key)
            out("%s -> 新设备 %s" % (key, ident["device_id"]))
        return 0

    if "--pin" in argv:
        idx = argv.index("--pin")
        rest = [a for a in argv[idx + 1:] if not a.startswith("--")]
        if len(rest) < 2:
            out("用法: --pin <账号键> <mac>")
            return 2
        ident = assign(rest[0], mac=rest[1], source="pinned")
        out("%s -> %s (pinned)" % (rest[0], ident["device_id"]))
        return 0

    if "--release" in argv:
        keys = [a for a in argv[argv.index("--release") + 1:] if not a.startswith("--")]
        for key in keys:
            out("%s %s" % (key, "已摘除" if release(key) else "本来就没绑定"))
        return 0

    if "--prune" in argv:
        freed = prune()
        out("空闲设备 %d 台：%s" % (len(freed), ", ".join(freed) or "-"))
        return 0

    out(__doc__)
    return 1


if __name__ == "__main__":
    raise SystemExit(_main([str(a) for a in __import__("sys").argv[1:]]))
