"""移动云 MobileClaw 的本机路径表（平台知识，不放共享模块）。

## 目录名（固定）

    安装目录    MobileClaw                      ← 主程序 MobileClaw.exe + resources/app.asar
    共享配置    %APPDATA%/com.cmss.mobileclaw-desktop/config.json   ← ★ 登录态在这
    Electron    %APPDATA%/MobileClaw            ← Chromium 用户数据（Cache 等）
    工作区      ~/.config/MobileClaw/workspaces/<id>/                ← 技能 / 头像 / 会话

**位置动态**：由 `admin.platform.install_paths` 在「所有实际存在的盘符」+
「盘下 1~3 层用户自建父文件夹」里按名字定位，命中即停。本文件不写盘符 ——
用户可能把客户端装在 `D:\\MobileClaw`，也可能装在 `E:\\我的软件\\AI\\MobileClaw`。

覆盖方式（三者等价，优先级从高到低）：
`MOBILECLAW_INSTALL_DIR` / `MOBILECLAW_USER_DATA_DIR` / `MOBILECLAW_APP_EXE`
环境变量，或后台「客户端路径」设置（`/api/client-paths`）。

## 为什么登录态不在 `%APPDATA%/MobileClaw`

Electron 默认把用户数据放 `app.getPath("userData")`（= 产品名目录），
但这个客户端**显式**用了 `appData/<APP_ID>`（`main.cjs: mobileclawSharedConfigDir`）：

    app.getPath("appData") + "com.cmss.mobileclaw-desktop" + "/config.json"

所以找 `%APPDATA%/MobileClaw/config.json` 会永远找不到 —— 这不是"没登录"，
而是路径猜错了。`core/crypto.config_paths()` 已按真实位置实现。
"""
from __future__ import annotations

import glob
import os

from admin.platform import install_paths as ip

PLATFORM = "mobileclaw"

#: 安装目录名（按 recon 结论：`D:\\MobileClaw`）
INSTALL_NAMES = ("MobileClaw", "移动云 MobileClaw", "mobileclaw")
#: 主程序名
EXE_NAMES = ("MobileClaw.exe",)
#: 数据目录名（Electron userData + 共享配置目录）
DATA_NAMES = ("com.cmss.mobileclaw-desktop", "MobileClaw", "mobileclaw")
#: 确认「同名目录确实是本平台」的特征：Electron 应用的 `resources/app.asar`
INSTALL_REQUIRE = ("resources/app.asar",)
DATA_REQUIRE = ()

UA_PRODUCT = "MobileClaw/1.9.9"

#: 兜底模板只能含 %VAR% / ~，**不含盘符**
APP_EXE_CANDIDATES = (
    r"%LOCALAPPDATA%\Programs\MobileClaw\MobileClaw.exe",
    r"%PROGRAMFILES%\MobileClaw\MobileClaw.exe",
)
DATA_DIR_CANDIDATES = (r"%APPDATA%\com.cmss.mobileclaw-desktop",)


def install_dirs() -> list[str]:
    return ip.resolve(PLATFORM, kind="install_dir", names=INSTALL_NAMES,
                      require=INSTALL_REQUIRE)


def app_exe_candidates() -> list[str]:
    return ip.resolve(PLATFORM, kind="app_exe", names=INSTALL_NAMES,
                      exe_names=EXE_NAMES, require=INSTALL_REQUIRE,
                      fallback=APP_EXE_CANDIDATES)


def data_dir_candidates(*, all_matches: bool = False) -> list[str]:
    return ip.resolve(PLATFORM, kind="user_data_dir", names=DATA_NAMES,
                      require=DATA_REQUIRE, roots=(r"%APPDATA%",),
                      fallback=DATA_DIR_CANDIDATES, max_depth=0,
                      stop_after_first=not all_matches)


def config_files() -> list[str]:
    """本机所有 `config.json`（登录态所在，按可信度排序）。

    直接从 `core/crypto` 取，保证「扫描 / 导入 / 写回」三处看到的是同一份。
    """
    from . import crypto

    return crypto.config_paths()


def workspace_dirs() -> list[str]:
    """工作区根目录（`<home>/.config/MobileClaw/workspaces/<id>`）。

    只用来看「客户端有没有真正跑起来过」（有工作区说明登录并初始化过），
    不参与凭证读取 —— 凭证在 `config_files()` 那边。
    """
    home = os.path.expanduser("~")
    if not home or home == "~":
        return []
    root = os.path.join(home, ".config", "MobileClaw", "workspaces")
    if not os.path.isdir(root):
        return []
    return sorted(path for path in glob.glob(os.path.join(root, "*"))
                  if os.path.isdir(path))


def asar_paths() -> list[str]:
    """`resources/app.asar`（拆包 / 版本号核对用）。"""
    out: list[str] = []
    for directory in install_dirs():
        candidate = os.path.join(directory, "resources", "app.asar")
        if os.path.isfile(candidate):
            out.append(candidate)
    return out
