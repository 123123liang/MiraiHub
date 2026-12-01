"""QuWork 的本机路径表（平台知识，不放共享模块）。

## 实测位置（2026-11-30，`D:\\QuWork` 安装）

    安装目录   <任意盘>\\QuWork\\                 QuWork.exe + resources/app.asar
    运行数据   %USERPROFILE%\\.qurwork-desktop-dsh\\
                 .dsh\\.credentials.yaml         sk-… 明文（refs 段）
                 .dsh\\settings.yaml(.imported)   provider 配置 + 模型能力表
                 .user-device\\device-identity.json

⚠️ 三个容易踩的坑：

1. **产品名 ≠ 数据目录名**：`QuWork` 的数据目录叫 `.qurwork-desktop-dsh`
   （中间是 `qur` 不是 `qu`，客户端自己就这么拼的）。按产品名去找永远找不到。
2. **不是 `%APPDATA%\\QuWork`**：Electron 的 userData 被重定向到了用户主目录下的
   点目录，`%APPDATA%` 里只有 `@deepseek-ai\\dsh-desktop`（DSH 的壳）。
3. 目录名固定、**盘符与父文件夹动态** → 一律走 `install_paths`，
   本文件禁止出现「盘符开头的绝对路径」。
"""
from __future__ import annotations

import os

from admin.platform import install_paths as ip

PLATFORM = "quwork"

#: 安装目录名（大小写不敏感，命中即停）
INSTALL_NAMES = ("QuWork", "quwork")
EXE_NAMES = ("QuWork.exe",)
#: 运行数据目录名 —— 注意是 `qurwork` 不是 `quwork`
DATA_NAMES = (".qurwork-desktop-dsh",)
#: 用「里面必须有什么」排除同名目录
INSTALL_REQUIRE = ("resources/app.asar",)
DATA_REQUIRE = (".dsh",)

UA_PRODUCT = "QuWork"

#: 兜底模板（只含环境变量，不含盘符）
APP_EXE_CANDIDATES = (r"%LOCALAPPDATA%\Programs\QuWork\QuWork.exe",)
DATA_DIR_CANDIDATES = (r"%USERPROFILE%\.qurwork-desktop-dsh",)


def install_dirs() -> list[str]:
    return ip.resolve(PLATFORM, kind="install_dir", names=INSTALL_NAMES,
                      require=INSTALL_REQUIRE)


def app_exe_candidates() -> list[str]:
    return ip.resolve(PLATFORM, kind="app_exe", names=INSTALL_NAMES,
                      exe_names=EXE_NAMES, require=INSTALL_REQUIRE,
                      fallback=APP_EXE_CANDIDATES)


def data_dir_candidates(*, all_matches: bool = False) -> list[str]:
    """运行数据目录。只扫用户主目录（点目录就在这一层，不用翻全盘）。"""
    return ip.resolve(PLATFORM, kind="user_data_dir", names=DATA_NAMES,
                      require=DATA_REQUIRE, roots=("~",),
                      fallback=DATA_DIR_CANDIDATES, max_depth=0,
                      stop_after_first=not all_matches)


# ---------------------------------------------------------------------------
# 目录内的关键文件
# ---------------------------------------------------------------------------
def credentials_file(data_dir: str) -> str:
    """`<data>/.dsh/.credentials.yaml` —— API Key 的明文来源。"""
    return os.path.join(str(data_dir), ".dsh", ".credentials.yaml")


def settings_files(data_dir: str) -> list[str]:
    """provider 配置文件。

    `.imported` 是「导入自旧版本」的快照，正常情况下与原文件同内容；
    客户端升级后原文件可能不存在，所以两个都算候选。
    """
    base = os.path.join(str(data_dir), ".dsh")
    return [path for path in (os.path.join(base, "settings.yaml"),
                              os.path.join(base, "settings.yaml.imported"))
            if os.path.isfile(path)]


def device_identity_file(data_dir: str) -> str:
    return os.path.join(str(data_dir), ".user-device", "device-identity.json")


def client_version() -> str:
    """客户端版本（安装目录里的 `version` 文件，实测内容是 `44.7.0`）。"""
    for install in install_dirs():
        marker = os.path.join(install, "version")
        try:
            if os.path.isfile(marker):
                with open(marker, "r", encoding="utf-8", errors="replace") as fh:
                    value = fh.read().strip()
                if value:
                    return value
        except OSError:
            continue
    return ""
