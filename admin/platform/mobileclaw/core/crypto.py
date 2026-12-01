"""本机登录态加解密：`config.json` 里的 token 是 AES-256-GCM 密文。

## 算法（逐字对齐 `app.asar/electron/dist/main.cjs`）

```js
CRYPTO_SALT = "cmclaw-desktop-token-encryption-salt-v1"
deriveKey(fp)  = sha256(fp).update(CRYPTO_SALT).digest()      // 32 字节
encrypt(token) = base64( iv(12) || ciphertext || tag(16) )
decrypt(enc)   = AES-256-GCM(key, iv=前12字节, tag=末16字节)
isEncrypted(t) = !t.startsWith("eyJ")                          // JWT 明文不加密
phone          = "ENC1:" + 同一套密文
```

`systemFingerprint` 就在**同一个 `config.json`** 里（`sha256` 十六进制），
所以「拿到文件就能解开」是设计使然 —— 它不是防本机读取，只是避免
明文 token 落盘。客户端换过 Windows 账户 / 指纹重算后旧密文会解不开，
此时客户端自己也会把它当空值处理（`loadConfig` 里 `catch` → `undefined`）。

## 为什么必须能写回

`refreshToken` 在服务端是**长期有效但会随刷新轮转**（实测本节点不轮转，
别的节点会）。网关续期后如果只更新自己库里的那份，客户端那份就会在它
下次续期时失败 —— 于是「网关能用、客户端登出」这种最气人的状态。
所以 `write_back()` 把新凭证按**同样的密钥重新加密**写回原文件，
两边始终同步；写之前先备份（`config.json.bak-<时间戳>`）。

## macOS / Linux

客户端只在 Windows 上装了这套加密；其它平台 `%APPDATA%` 不存在，
`config_paths()` 返回空列表，`load()` 也自然返回空 —— 不要 fallback 到
猜测路径，宁可让用户手动粘贴凭证。
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import platform
import shutil
import socket
import time

from . import endpoints

logger = logging.getLogger("admin.platform.mobileclaw.crypto")

#: 与客户端一致的盐（见模块 docstring）。
CRYPTO_SALT = "cmclaw-desktop-token-encryption-salt-v1"
#: GCM 的 IV 长度
IV_LEN = 12
#: GCM 认证标签长度
TAG_LEN = 16

PHONE_ENC_PREFIX = "ENC1:"


class CredentialError(Exception):
    """登录态读取/解密失败（带 kind，供上层给可读原因）。"""

    def __init__(self, message: str, *, kind: str = "error", detail: str = ""):
        super().__init__(message)
        self.message = message
        self.kind = kind
        self.detail = detail


# ---------------------------------------------------------------------------
# 密钥与编解码
# ---------------------------------------------------------------------------
def derive_key(fingerprint: str) -> bytes:
    seed = (fingerprint or "").encode("utf-8")
    return hashlib.sha256(seed + CRYPTO_SALT.encode("utf-8")).digest()


def is_encrypted(value: str) -> bool:
    """与客户端同判据：JWT 以 `eyJ` 开头，其余都当密文。"""
    return not str(value or "").startswith("eyJ")


def decrypt(encrypted: str, fingerprint: str) -> str:
    """AES-256-GCM 解密。失败抛 `CredentialError(kind='decrypt')`。"""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    try:
        blob = base64.b64decode(str(encrypted or ""), validate=False)
    except Exception as exc:  # noqa: BLE001
        raise CredentialError("凭证不是合法 base64", kind="decrypt",
                              detail=str(exc)[:200]) from exc
    if len(blob) < IV_LEN + TAG_LEN:
        raise CredentialError("密文长度不足（不是本客户端的格式）",
                              kind="decrypt")
    iv, body = blob[:IV_LEN], blob[IV_LEN:]
    try:
        plain = AESGCM(derive_key(fingerprint)).decrypt(iv, body, None)
    except Exception as exc:  # noqa: BLE001 - InvalidTag 等都归到这里
        raise CredentialError(
            "凭证解密失败：systemFingerprint 与密文不匹配"
            "（换过 Windows 账户 / 拷贝了别的机器的 config.json）",
            kind="decrypt", detail=str(exc)[:200]) from exc
    return plain.decode("utf-8", "replace")


def encrypt(plain: str, fingerprint: str) -> str:
    """AES-256-GCM 加密（写回客户端时用）。"""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    iv = os.urandom(IV_LEN)
    body = AESGCM(derive_key(fingerprint)).encrypt(iv, str(plain).encode("utf-8"), None)
    return base64.b64encode(iv + body).decode("ascii")


def encrypt_if_needed(value: str, fingerprint: str) -> str:
    """明文 JWT -> 密文；已经是密文的原样返回（幂等）。"""
    text = str(value or "")
    if not text or not fingerprint or is_encrypted(text):
        return text
    return encrypt(text, fingerprint)


# ---------------------------------------------------------------------------
# 本机环境指纹要素（续期请求体必需）
# ---------------------------------------------------------------------------
def mac_address() -> str:
    """本机网卡 MAC（过滤虚拟网卡，与客户端 `getMacAddress()` 同序）。

    上游对空 MAC 直接拒：`C400999 MAC 不能为空`。
    """
    candidates: list[tuple[str, str]] = []
    try:
        import psutil  # 可选依赖：装了就能拿到名字，没装退回 uuid.getnode

        for name, addrs in (psutil.net_if_addrs() or {}).items():
            for addr in addrs:
                if getattr(addr, "family", None) == psutil.AF_LINK:
                    mac = str(getattr(addr, "address", "") or "").upper()
                    if mac:
                        candidates.append((name, mac.replace("-", ":")))
    except Exception:  # noqa: BLE001 - 没有 psutil 属正常
        candidates = []
    if not candidates:
        try:
            import uuid

            node = uuid.getnode()
            if node and not (node >> 40) & 1:      # 第 41 位=1 表示随机 MAC
                text = "%012x" % node
                candidates = [("", ":".join(text[i:i + 2] for i in range(0, 12, 2)))]
        except Exception:  # noqa: BLE001
            candidates = []
    banned = ("virtual", "vmware", "docker", "veth", "bridge", "loopback",
              "hyper-v", "vethernet", "tap", "tun", "wsl")
    usable = [(name, mac) for name, mac in candidates
              if mac and mac != "00:00:00:00:00:00"
              and not any(flag in name.lower() for flag in banned)]
    picked = usable[0] if usable else (candidates[0] if candidates else ("", ""))
    return picked[1].lower()


def os_version() -> str:
    """客户端上报的 `os` 字段：Windows 上是 `10 (<build>)`，其余给 release。

    注意 `platform.release()` 在 Windows 上只回 `10`（不是 `10.0.26200`），
    真正的 build 号在 `platform.version()` 的末段 —— 用错会报 `10 (10)`，
    虽然不为空、上游也接受，但和客户端上报的形状对不上，排障时误导人。
    """
    if os.name == "nt":
        try:
            build = (platform.version() or "").split(".")[-1]
        except Exception:  # noqa: BLE001
            build = ""
        return "10 (%s)" % build if build else "10"
    try:
        return platform.release() or ""
    except Exception:  # noqa: BLE001
        return ""


def hostname() -> str:
    try:
        return socket.gethostname()
    except Exception:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------------------
# config.json 定位与读写
# ---------------------------------------------------------------------------
def config_paths() -> list[str]:
    """本机 `config.json` 候选（存在的才返回，按可信度排序）。

    客户端把共享配置放在 `app.getPath("appData")/<APP_ID>/config.json`；
    Electron 的 `appData` 在 Windows 就是 `%APPDATA%`。

    另外两条**只是兼容**：便携版 / 换过 `appData` 的用户（`LOCALAPPDATA`、
    `~/.config`）。不用它们做主力路径 —— 文件名太通用，容易误读别人的文件。
    """
    from . import endpoints

    roots = []
    appdata = os.getenv("APPDATA") or ""
    localappdata = os.getenv("LOCALAPPDATA") or ""
    if appdata:
        roots.append(os.path.join(appdata, endpoints.APP_DIR_NAME, "config.json"))
    if localappdata:
        roots.append(os.path.join(localappdata, endpoints.APP_DIR_NAME, "config.json"))
    home = os.path.expanduser("~")
    if home and home != "~":
        roots.append(os.path.join(home, ".config", "MobileClaw", "config.json"))
    if appdata:
        roots.append(os.path.join(appdata, "MobileClaw", "config.json"))
    out: list[str] = []
    for path in roots:
        if path and os.path.isfile(path):
            out.append(path)
    return out


def read_raw(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError as exc:
        raise CredentialError("客户端配置文件不存在", kind="no_client",
                              detail=path) from exc
    except (OSError, ValueError) as exc:
        raise CredentialError("客户端配置文件读取失败", kind="parse",
                              detail=str(exc)[:200]) from exc
    return data if isinstance(data, dict) else {}


def load(path: str = "") -> dict:
    """读并解密一份登录态。

    返回**明文**字典（`token` / `refreshToken` / `phone` 已解密），
    另附 `_path` / `_fingerprint` 便于写回。缺字段时说清楚缺什么，
    不要返回半份凭证让上层猜。
    """
    target = path or ""
    if not target:
        paths = config_paths()
        if not paths:
            raise CredentialError(
                "没找到 MobileClaw 客户端配置（预期 %%APPDATA%%\\%s\\config.json），"
                "请先安装并登录客户端" % endpoints.APP_DIR_NAME,
                kind="no_client")
        target = paths[0]

    raw = read_raw(target)
    fingerprint = str(raw.get("systemFingerprint") or "")
    if not fingerprint:
        raise CredentialError(
            "config.json 缺少 systemFingerprint，无法解密凭证"
            "（客户端 1.9.x 才会写这个字段；更早的版本请手动粘贴凭证）",
            kind="no_fingerprint", detail=target)

    out = dict(raw)
    for key in ("token", "refreshToken"):
        value = str(raw.get(key) or "")
        if not value:
            out[key] = ""
            continue
        out[key] = decrypt(value, fingerprint) if is_encrypted(value) else value
    phone = str(raw.get("phone") or "")
    if phone.startswith(PHONE_ENC_PREFIX):
        try:
            out["phone"] = decrypt(phone[len(PHONE_ENC_PREFIX):], fingerprint)
        except CredentialError:
            out["phone"] = ""
    elif phone:
        out["phone"] = phone

    if not out.get("refreshToken") and not out.get("token"):
        raise CredentialError("客户端还没有登录态（token 与 refreshToken 都为空），"
                              "请在 MobileClaw 里登录一次后重试", kind="no_login",
                              detail=target)
    out["_path"] = target
    out["_fingerprint"] = fingerprint
    return out


#: 写回时保留几个历史备份（客户端 config.json 里有登录态，不能让 `.bak-*`
#: 无限堆积 —— 每小时续期一次，一天就是 24 个含密文的文件）。
BACKUP_KEEP = 3


def _prune_backups(path: str, *, keep: int = BACKUP_KEEP) -> None:
    """只留最近 `keep` 个 `.bak-*`，其余删掉。失败静默（不影响写回）。"""
    try:
        import glob

        backups = sorted(glob.glob(path + ".bak-*"))
        for stale in backups[:-keep] if keep > 0 else backups:
            try:
                os.remove(stale)
            except OSError:
                pass
    except Exception:  # noqa: BLE001
        pass


def write_back(path: str, updates: dict) -> dict:
    """把新凭证写回客户端配置（**先备份**，返回备份路径）。

    `updates` 里的 `token` / `refreshToken` 是**明文**，这里按原
    `systemFingerprint` 重新加密；其它字段原样覆盖。

    只做「改几个键 + 落盘」，不做结构重排 —— 客户端读的是同一个 JSON，
    键顺序变化不影响它，但重排会让用户 diff 备份时看不出改了什么。

    **值没变就不写盘**：续期每小时一次，无脑重写会让用户的文件时间戳
    一直跳、备份一直堆。这里先比对，没差异就直接返回 `changed: False`。
    """
    if not path or not os.path.isfile(path):
        raise CredentialError("客户端配置文件不存在，无法写回", kind="no_client",
                              detail=str(path))
    raw = read_raw(path)
    fingerprint = str(raw.get("systemFingerprint") or "")
    if not fingerprint:
        raise CredentialError("缺少 systemFingerprint，拒绝写回（会把客户端弄坏）",
                              kind="no_fingerprint", detail=path)

    merged = dict(raw)
    changed = False
    for key, value in (updates or {}).items():
        if value is None:
            continue
        if key in ("token", "refreshToken"):
            encrypted = encrypt_if_needed(str(value), fingerprint)
            if encrypted != merged.get(key):
                merged[key] = encrypted
                changed = True
        elif key == "phone":
            text = str(value or "")
            encrypted = (PHONE_ENC_PREFIX + encrypt(text, fingerprint)) if text else ""
            if text and encrypted != merged.get(key):
                # 只在**明文变化**时重写：GCM 每次加密 IV 都不同，
                # 值不变也写会让文件每小时抖一次（用户 diff 时看不出改了什么）
                current = str(merged.get(key) or "")
                try:
                    same = bool(current) and decrypt(
                        current[len(PHONE_ENC_PREFIX):]
                        if current.startswith(PHONE_ENC_PREFIX) else current,
                        fingerprint) == text
                except CredentialError:
                    same = False
                if not same:
                    merged[key] = encrypted
                    changed = True
        elif merged.get(key) != value:
            merged[key] = value
            changed = True

    if not changed:
        return {"ok": True, "path": path, "backup": "", "changed": False}

    backup = "%s.bak-%s" % (path, time.strftime("%Y%m%d-%H%M%S"))
    try:
        shutil.copy2(path, backup)
    except OSError as exc:
        raise CredentialError("备份客户端配置失败，已放弃写回", kind="backup",
                             detail=str(exc)[:200]) from exc
    merged["updatedAt"] = int(time.time() * 1000)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(merged, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError as exc:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise CredentialError("写入客户端配置失败（已保留备份 %s）" % backup,
                             kind="write", detail=str(exc)[:200]) from exc
    _prune_backups(path)
    return {"ok": True, "path": path, "backup": backup, "changed": True}
