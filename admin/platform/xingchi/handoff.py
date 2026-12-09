"""Optional fixed handoff note with an append-stable, request-local anchor."""
from __future__ import annotations

from admin.platform.xingchi import compaction


def note() -> dict:
    return {"type": "message", "role": "developer",
            "content": [{"type": "input_text", "text": (
                "[网关分段提示] 本会话的工具调用已接近上游单会话上限。请在本轮内完成："
                "1) 当前可恢复的一步；2) 保存检查点；3) 输出最终报告并结束本段。"
                "不要在本段开启新的大范围工作。")}]}


def contains_note(body: dict) -> bool:
    items = body.get("input")
    return isinstance(items, list) and any(item == note() for item in items)


def _message_role(item) -> str:
    if not isinstance(item, dict):
        return ""
    typ, role = item.get("type"), item.get("role")
    if typ is not None and (not isinstance(typ, str) or typ.strip().lower() not in {"", "message"}):
        return ""
    return role.strip().lower() if isinstance(role, str) else ""


def prepare(body: dict, threshold: int) -> tuple[dict, dict]:
    """Insert once before folding; retries reuse this copy without re-anchoring.

    Pure appends preserve the first threshold event and its preceding user.
    Rewritten/truncated histories or changed thresholds have no once-per-session
    guarantee. The note neither saves a checkpoint nor starts a continuation.
    """
    metadata = {"handoff_status": "disabled", "handoff_threshold": threshold,
                "handoff_anchor": "none", "handoff_injected": False}
    items = body.get("input")
    if threshold <= 0:
        return body, metadata
    if not isinstance(items, list) or not items:
        return body, {**metadata, "handoff_status": "skip"}
    if contains_note(body):
        return body, {**metadata, "handoff_status": "existing_note"}
    budget, crossing, anchor = 0, None, None
    for index, item in enumerate(items):
        if _message_role(item) == "user":
            anchor = index
        budget += compaction.count_model_turns([item])
        if budget >= threshold:
            crossing = index
            break
    if crossing is None:
        return body, {**metadata, "handoff_status": "below_threshold"}
    kind = "user"
    if anchor is None:
        anchor, kind = 0, "initial_controls"
        while anchor < len(items) and _message_role(items[anchor]) in {"system", "developer"}:
            anchor += 1
    copied = list(items)
    copied.insert(anchor, note())
    return {**body, "input": copied}, {**metadata, "handoff_status": "injected",
        "handoff_anchor": kind, "handoff_anchor_index": anchor,
        "handoff_crossing_index": crossing, "handoff_injected": True}
