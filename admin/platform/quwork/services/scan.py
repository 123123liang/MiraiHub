"""QuWork 本机扫描：从客户端目录里读出 API Key（明文，不需要解密）。

## 为什么这次是「直接读得到」

QuWork 是 DSH 的二开：它把 provider 的密钥放在 `refs` 里（明文 YAML，
`QURIVS_LLM_API_KEY` / `DEEPSEEK_API_KEY`），模型目录与自定义头放在
`settings.yaml`。所以**不需要** DPAPI / v10 解密，也不需要走设备流授权 ——
这是本项目里少有的「扫一下就能导入」的平台。

## 实测文件形态

`<data>/.dsh/.credentials.yaml`

    version: 1
    refs:
      { QURIVS_LLM_API_KEY: sk-xxxx, DEEPSEEK_API_KEY: sk-xxxx }
    records:
      client-connection/browser-session: {kind: grant, payload: {...}}

`<data>/.dsh/settings.yaml(.imported)`

    llm-pi-ai:
      providers:
        qurwork:
          baseURL: https://llm.quwork.cn/v1
          headers: {X-QurWork-Env: prod, X-QurWork-Version: 1.7.5}
          models: [{id: deepseek-flash, contextWindow: 1000000, …}, …]
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path

logger = logging.getLogger("admin.platform.quwork.scan")

PLATFORM = "quwork"

#: provider 里认哪些 ref 名（顺序即优先级：客户端自己用的那个在前）
API_KEY_REFS = ("QURIVS_LLM_API_KEY", "DEEPSEEK_API_KEY", "QUWORK_API_KEY")


def mask(value: str, keep: int = 6) -> str:
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= keep * 2:
        return text[:keep] + "***"
    return text[:keep] + "*" * 8 + text[-4:]


def _load_yaml(path: str) -> dict:
    try:
        import yaml

        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            data = yaml.safe_load(fh.read())
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - 半截文件 / 无 pyyaml 都走这里
        logger.info("QuWork 配置解析失败 %s", path, exc_info=True)
        return {}


def data_dirs() -> list[Path]:
    """本机数据目录（不动盘符，交给 `core/paths.py`）。"""
    from admin.platform.quwork.core import paths

    out: list[Path] = []
    for raw in paths.data_dir_candidates(all_matches=True):
        path = Path(raw)
        if path.is_dir() and path not in out:
            out.append(path)
    return out


def read_credentials(data_dir: Path) -> dict:
    """读 `refs` 段，返回 `{ref_name: key}`（**含明文**，只在导入路径里用）。"""
    from admin.platform.quwork.core import paths

    path = paths.credentials_file(str(data_dir))
    if not os.path.isfile(path):
        return {}
    data = _load_yaml(path)
    refs = data.get("refs")
    if not isinstance(refs, dict):
        return {}
    out = {}
    for name, value in refs.items():
        text = str(value or "").strip()
        if text:
            out[str(name)] = text
    return out


def read_provider(data_dir: Path) -> dict:
    """从 settings 里取 provider 配置：baseURL / headers / 模型能力表。"""
    from admin.platform.quwork.core import paths

    for path in paths.settings_files(str(data_dir)):
        data = _load_yaml(path)
        provider = _provider_of(data)
        if provider:
            return provider
    return {}


def _provider_of(settings: dict) -> dict:
    """`llm-pi-ai.providers.qurwork`（键名可能是 qurwork / quwork）。"""
    section = settings.get("llm-pi-ai") or settings.get("llm-pi") or {}
    providers = (section or {}).get("providers") or {}
    if not isinstance(providers, dict):
        return {}
    for name in ("qurwork", "quwork", "qurvis"):
        value = providers.get(name)
        if isinstance(value, dict):
            return value
    # 只有一个 provider 时就用它（用户改过名字也能读）
    if len(providers) == 1:
        only = next(iter(providers.values()))
        return only if isinstance(only, dict) else {}
    return {}


def model_capabilities(data_dir: Path) -> dict:
    """`{model_id: {contextWindow, maxTokens, input, …}}` —— 给 `/v1/models` 补能力字段。"""
    provider = read_provider(data_dir)
    models = provider.get("models") or []
    out: dict = {}
    if not isinstance(models, list):
        return out
    for item in models:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or "").strip()
        if not model_id:
            continue
        out[model_id] = {
            "id": model_id,
            "name": str(item.get("name") or model_id),
            "contextWindow": item.get("contextWindow") or 0,
            "maxTokens": item.get("maxTokens") or 0,
            "input": item.get("input") or [],
            "reasoningEfforts": item.get("reasoningEfforts") or {},
        }
    return out


def capability_for_any() -> dict:
    """取「任意一个」客户端目录的模型能力表（列表接口补字段用）。"""
    for path in data_dirs():
        caps = model_capabilities(path)
        if caps:
            return caps
    return {}


def provider_env(data_dir: Path) -> tuple[str, str]:
    """客户端声明的 `(env, version)` 头值（缺省空串）。"""
    headers = read_provider(data_dir).get("headers") or {}
    if not isinstance(headers, dict):
        return "", ""
    env = ""
    version = ""
    for name, value in headers.items():
        key = str(name).lower()
        if key == "x-qurwork-env":
            env = str(value or "")
        elif key == "x-qurwork-version":
            version = str(value or "")
    return env, version


def key_identity(key: str) -> str:
    """用 key 的哈希做稳定 uid（同一个 key 反复导入要落到同一行账号）。"""
    digest = hashlib.sha256(str(key or "").encode("utf-8")).hexdigest()
    return "qw-" + digest[:12]


def discover() -> dict:
    """扫描本机（**结果不含完整密钥**，可以直接回给前端）。"""
    from admin.platform.quwork.core import paths

    dirs = data_dirs()
    installs = paths.install_dirs()
    items: list[dict] = []
    errors: list[str] = []

    for data_dir in dirs:
        try:
            keys = read_credentials(data_dir)
            provider = read_provider(data_dir)
            caps = model_capabilities(data_dir)
            env, version = provider_env(data_dir)
        except Exception as exc:  # noqa: BLE001 - 单个目录读失败不影响别的
            errors.append("%s: %s" % (data_dir, str(exc)[:120]))
            continue
        key = next((keys[name] for name in API_KEY_REFS if keys.get(name)), "")
        if not key and keys:
            key = next(iter(keys.values()))
        items.append({
            "source": str(data_dir),
            "data_dir": str(data_dir),
            "install_dir": installs[0] if installs else "",
            "client_version": paths.client_version(),
            "env": env,
            "version": version,
            "base_url": str(provider.get("baseURL") or ""),
            "model_count": len(caps),
            "api_key": mask(key),
            "api_key_ref": next((name for name in API_KEY_REFS
                                 if keys.get(name)), ""),
            "has_plain_credential": bool(key),
            "has_access_token": False,   # 账号令牌不在本地落盘（实测）
        })

    can_import = any(item["has_plain_credential"] for item in items)
    hint = ""
    if not items:
        hint = ("没找到 QuWork 的运行数据目录（应为用户主目录下的 "
                ".qurwork-desktop-dsh）。先在客户端登录一次，"
                "或在「客户端路径」里手动指定目录。")
    elif not can_import:
        hint = ("找到数据目录但 .dsh/.credentials.yaml 里没有 API Key。"
                "在客户端「设置 → 模型」里填一次 Key 后重试。")

    return {
        "platform": PLATFORM,
        "data_dirs": [str(d) for d in dirs],
        "install_dirs": installs,
        "items": items,
        "can_import": can_import,
        "hint": hint,
        "errors": errors,
    }


def import_candidates() -> list[dict]:
    """给 `import_local` 用：完整密钥 + 身份 + 客户端声明的能力表。"""
    from admin.platform.quwork.core import paths

    out: list[dict] = []
    seen: set[str] = set()
    for data_dir in data_dirs():
        keys = read_credentials(data_dir)
        provider = read_provider(data_dir)
        env, version = provider_env(data_dir)
        for ref in API_KEY_REFS:
            key = keys.get(ref)
            if not key or key in seen:
                continue
            seen.add(key)
            out.append({
                "token": key,
                "api_key": key,
                "uid": key_identity(key),
                "name": "QuWork %s" % key[-4:],
                "base_url": str(provider.get("baseURL") or ""),
                "env": env,
                "version": version,
                "source": str(data_dir),
                "install_dir": paths.install_dirs()[0] if paths.install_dirs() else "",
            })
        # 兜底：refs 里写了非标准名字
        for ref, key in keys.items():
            if ref in API_KEY_REFS or not key or key in seen:
                continue
            seen.add(key)
            out.append({
                "token": key, "api_key": key, "uid": key_identity(key),
                "name": "QuWork %s" % key[-4:], "source": str(data_dir),
                "base_url": str(provider.get("baseURL") or ""),
                "env": env, "version": version,
            })
    return out


def write_api_key(key: str, *, data_dir: str = "") -> dict:
    """把密钥写回客户端 `.credentials.yaml`（注入用，**先备份**）。

    客户端启动时读 `refs`，所以改这里 = 让客户端以这个号的身份跑。
    只改 refs 里已有的两个键，不动 `records`（那是本机会话授权）。
    """
    from admin.platform.quwork.core import paths

    target = data_dir or (str(data_dirs()[0]) if data_dirs() else "")
    if not target:
        return {"ok": False, "reason": "找不到 QuWork 数据目录"}
    path = paths.credentials_file(target)
    if not os.path.isfile(path):
        return {"ok": False, "reason": "凭证文件不存在：%s" % path}
    try:
        backup = path + ".wb2api.bak"
        if not os.path.isfile(backup):
            with open(path, "rb") as src, open(backup, "wb") as dst:
                dst.write(src.read())
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        import re

        replaced = 0
        for ref in API_KEY_REFS:
            pattern = re.compile(r"(\b%s\s*:\s*)(\S+)" % ref)
            text, count = pattern.subn(lambda m: m.group(1) + key, text)
            replaced += count
        if not replaced:
            return {"ok": False, "reason": "凭证文件里没有可替换的 API Key 键"}
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return {"ok": True, "path": path, "backup": backup,
                "replaced": replaced}
    except OSError as exc:
        return {"ok": False, "reason": str(exc)[:160]}


def device_identity(data_dir: Path) -> dict:
    from admin.platform.quwork.core import paths

    path = paths.device_identity_file(str(data_dir))
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def device_identity_digest() -> str:
    """登录请求要的 `device_identifier`：本机稳定指纹（不是随机值）。

    为什么必须稳定：上游拿它做「一机一名额」的邀新防刷，每次换一个等于
    每登录一次就换一台机器，反而更像脚本。这里用「主机名 + 用户名 +
    客户端 device-identity」派生，重启与重装（不换机）都保持一致。
    """
    parts = [os.environ.get("COMPUTERNAME", ""), os.environ.get("USERNAME", "")]
    for path in data_dirs():
        ident = device_identity(path)
        for key in ("id", "device_id", "uuid"):
            value = ident.get(key)
            if value:
                parts.append(str(value))
                break
    raw = "|".join(part for part in parts if part)
    if not raw:
        raw = "quwork-gateway"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]

