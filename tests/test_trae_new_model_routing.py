"""Trae 新模型同步与通道判定回归。

锁的是一个真实故障：上游新上模型（实测 `Kuka-T`）只在客户端目录的
`solo_agent` 分组里，网关侧靠一张手写名单（`solo.SOLO_ONLY`）判断通道，
新模型不在名单里 -> 请求被打去 `llm_raw_chat` -> 上游回 4023「模型不存在」
-> 还被记成 model_block 负缓存 -> 控制台表现就是「同步不到 / 同步了也调不通」。

两条不变量：
  1. 目录分组能把**新**模型判成 SOLO（不需要改代码）；
  2. 目录分组**不能**把已实测在名单里的模型移出 SOLO（`kimi-k3` 目录里有
     `chat_v3`，但老端点实测对它是 4023）。

运行：`python tests/test_trae_new_model_routing.py`
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from admin.platform.trae.core import catalog, solo  # noqa: E402

_passed = 0
_failed: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    global _passed
    if ok:
        _passed += 1
        print("  [ok] %s" % label)
    else:
        _failed.append("%s%s" % (label, (" — " + detail) if detail else ""))
        print("  [FAIL] %s %s" % (label, detail))


def main() -> int:
    print("=> is_solo_groups：分组判据")
    check("chat_v3 + solo_agent 不算 solo-only",
          catalog.is_solo_groups(["chat_v3", "solo_agent"]) is False)
    check("只有 solo_agent 判成 solo-only",
          catalog.is_solo_groups(["solo_agent"]) is True)
    check("只有 solo_coder 判成 solo-only",
          catalog.is_solo_groups(["solo_coder"]) is True)
    check("只有 chat_v3 不是 solo-only",
          catalog.is_solo_groups(["chat_v3"]) is False)
    check("空分组不是 solo-only（交兜底名单）",
          catalog.is_solo_groups([]) is False)
    check("None 不是 solo-only",
          catalog.is_solo_groups(None) is False)
    check("无关分组（builder）不是 solo-only",
          catalog.is_solo_groups(["builder"]) is False)

    print("=> 新模型只靠目录就能判对通道（本次修复的核心）")
    catalog.reload()
    catalog.note_live_rows("cn", [{
        "name": "Kuka-T", "display_name": "Kuka-T",
        "model_type": "chat_model", "context_window": 200000,
        "max_tokens": 32000, "groups": ["solo_agent"], "source": "desktop"}])
    hit = catalog.entry("Kuka-T", "cn") or {}
    check("目录里能查到 Kuka-T", hit.get("upstream") == "Kuka-T", str(hit.get("upstream")))
    check("Kuka-T 的 groups 被保留", hit.get("groups") == ["solo_agent"], str(hit.get("groups")))
    check("Kuka-T 判定走 SOLO", solo.is_solo_model("Kuka-T", "cn") is True)

    print("=> 老模型不回归：名单仍然优先")
    catalog.note_live_rows("cn", [{
        "name": "gpt-6-astra", "display_name": "GPT-6 Astra",
        "groups": ["chat_v3", "builder_v3"], "source": "desktop"}])
    check("gpt-6-astra 走老端点", solo.is_solo_model("gpt-6-astra", "cn") is False)
    check("kimi-k3 仍走 SOLO（目录里有 chat_v3 也不能移出名单）",
          solo.is_solo_model("kimi-k3", "cn") is True)
    check("deepseek-v4.1-flash 仍走 SOLO",
          solo.is_solo_model("deepseek-v4.1-flash", "cn") is True)

    print("=> 目录缺失时按名单兜底")
    check("目录里没有的未知模型走老端点（不瞎猜）",
          solo.is_solo_model("totally-new-model", "cn") is False)
    check("空模型名返回 False", solo.is_solo_model("", "cn") is False)

    catalog.reload()
    print("\nPASS=%d FAIL=%d" % (_passed, len(_failed)))
    for item in _failed:
        print("  - %s" % item)
    return 0 if not _failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
