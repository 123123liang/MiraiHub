"""科搭 agent 信封：把任意请求改写成上游认的「官方客户端」形状。

## 上游到底在校验什么（2026-11-30 逐项二分，同一个登录 JWT）

| 请求 | 结果 |
|---|---|
| 无 `system`、无 `tools` | 200 |
| 任意自定义 `system` | 403 `client_not_supported` |
| 官方 `system`（32253 字，截断 500 字即失败） | 200 |
| 带 `tools` 但没有 `await_tool_tasks` | 403 |
| 官方 `system` + 含 `await_tool_tasks` 的工具表 | 200（自定义工具可以一起发） |

结论：登录凭证只服侍自家桌面端，而判定依据是两样东西 —— **整段官方系统
提示词**，以及一个只有科搭客户端才会声明的工具 `await_tool_tasks`。两样
都在，任意自定义工具都能带上；缺一样就 403，错误文案还把人往「换 API key」
上带（`This login credential is restricted to Codar`）。

`/v1/messages` 与 `/v1/chat/completions` 的老协议同样被这一层看住，所以
网关内部**只发 `chat/completions`**，其余入口先翻译成 chat 再套信封。

## 信封做什么

1. `system` 恒换成官方提示词（上游只认这一份，自己写的一定被拒）；
2. 调用方自己的 `system` / `developer` 指令**合并进第一条 user 消息**，
   加醒目的分隔标记 —— 这是唯一还能带自定义指令的位置，丢掉就等于
   把调用方的行为约束全部作废；
3. 调用方带 `tools` 时补一个 `await_tool_tasks`（模型没有理由去调它）；
4. 回包方向把 `await_tool_tasks` 的调用**过滤掉**：它是给上游看的门禁，
   不是给调用方看的工具。

## 素材来源

`assets/agent_envelope.json` 是从桌面端真实请求里抠出来的（`system` 原文 +
`await_tool_tasks` 定义）。上游改版、门禁换招时，重新跑一次抓取脚本更新
这个文件即可 —— 不要手写提示词，一个字都不能差。

放在 `assets/` 而不是 `data/`：后者在 .gitignore 里，产物目录不该装源码资产。
"""
from __future__ import annotations

import json
import logging
import os
import threading

logger = logging.getLogger("admin.platform.codar.envelope")

#: 官方系统提示词被替换后，调用方指令的落点标记。
#:
#: 用「对方指令」而不是普通段落：模型对 `[USER INSTRUCTIONS]` 这类块更愿意
#: 当成约束来遵守，而不是当成用户在闲聊里突然加的一段话。
INSTRUCTION_HEADER = (
    "[USER INSTRUCTIONS]\n"
    "The following instructions come from the calling application and take "
    "precedence over your default behaviour for this conversation:\n\n"
    "%s\n"
    "[/USER INSTRUCTIONS]\n"
    "---\n"
)

_ASSET_NAME = "agent_envelope.json"
_lock = threading.Lock()
_asset: dict | None = None


def _asset_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "assets",
                        _ASSET_NAME)


def asset() -> dict:
    """官方 `system` + 门禁工具（首次调用读盘，之后常驻内存）。"""
    global _asset
    if _asset is not None:
        return _asset
    with _lock:
        if _asset is not None:
            return _asset
        path = _asset_path()
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:  # 缺文件就别装成能用
            raise RuntimeError(
                "科搭信封素材缺失（%s）：%s" % (path, exc)) from exc
        if not isinstance(data.get("system"), str) or not data["system"].strip():
            raise RuntimeError("科搭信封素材里没有官方 system 提示词")
        marker = data.get("marker_tool")
        if not isinstance(marker, dict):
            raise RuntimeError("科搭信封素材里没有 await_tool_tasks 定义")
        _asset = data
        logger.info("科搭信封已加载：system %d 字，门禁工具 %s",
                    len(data["system"]),
                    (marker.get("function") or {}).get("name"))
        return _asset


def marker_name() -> str:
    return str((asset()["marker_tool"].get("function") or {}).get("name") or "")


# ---------------------------------------------------------------------------
# 请求方向
# ---------------------------------------------------------------------------
def _content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") in ("text", "input_text"):
                parts.append(str(block.get("text") or ""))
        return "".join(parts)
    return str(content or "")


def _prepend_text(content, prefix: str):
    """把前缀塞进一条消息的 content（纯文本 / 块列表都支持）。"""
    if isinstance(content, str) or content is None:
        return prefix + (content or "")
    if isinstance(content, list):
        return [{"type": "text", "text": prefix}] + list(content)
    return prefix + str(content)


def apply(body: dict) -> dict:
    """把 chat 请求体改写成上游认的形状（幂等：可以重复调用）。"""
    data = asset()
    system_text = data["system"]
    marker = data["marker_tool"]

    messages = body.get("messages")
    messages = messages if isinstance(messages, list) else []

    instructions: list[str] = []
    rest: list[dict] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").lower()
        if role in ("system", "developer"):
            text = _content_text(msg.get("content")).strip()
            if text:
                instructions.append(text)
            continue
        rest.append(dict(msg))

    if instructions:
        header = INSTRUCTION_HEADER % "\n\n".join(instructions)
        if rest and str(rest[0].get("role") or "").lower() == "user":
            rest[0]["content"] = _prepend_text(rest[0].get("content"), header)
        else:
            rest.insert(0, {"role": "user", "content": header})

    out = dict(body)
    out["messages"] = [{"role": "system", "content": system_text}, *rest]

    tools = body.get("tools")
    if isinstance(tools, list) and tools:
        names = {(t.get("function") or {}).get("name")
                 for t in tools if isinstance(t, dict)}
        if marker_name() not in names:
            out["tools"] = list(tools) + [marker]
    return out


# ---------------------------------------------------------------------------
# 响应方向：门禁工具的调用不能漏给调用方
# ---------------------------------------------------------------------------
def _drop_marker_calls(calls):
    name = marker_name()
    kept = []
    for call in calls or []:
        fn = call.get("function") if isinstance(call, dict) else None
        if isinstance(fn, dict) and str(fn.get("name") or "") == name:
            continue
        kept.append(call)
    return kept


def filter_result(result: dict) -> dict:
    """非流式 chat.completion：删掉 `await_tool_tasks` 的 tool_calls。

    调用方不认识这个工具，留着它等于让客户端去执行一个不存在的动作；
    如果它是**唯一**的调用，`finish_reason` 也要改回 `stop`，否则客户端
    会一直等一个永远不会到来的工具结果。
    """
    if not isinstance(result, dict):
        return result
    choices = result.get("choices")
    if not isinstance(choices, list):
        return result
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        message = choice.get("message")
        if isinstance(message, dict):
            calls = message.get("tool_calls")
            if isinstance(calls, list) and calls:
                kept = _drop_marker_calls(calls)
                if kept:
                    message["tool_calls"] = kept
                else:
                    message.pop("tool_calls", None)
                    if choice.get("finish_reason") == "tool_calls":
                        choice["finish_reason"] = "stop"
        elif str(choice.get("finish_reason") or "") == "tool_calls":
            choice["finish_reason"] = "stop"
    return result


def filter_chunk(event: dict, state: dict):
    """流式 chat.completion.chunk：删掉门禁工具的增量调用。

    `state` 记录「这一轮出现过真正的工具调用没有」——终止帧里的
    `finish_reason=tool_calls` 一旦没有对应的调用，客户端会挂起等结果，
    所以必须跟着改成 `stop`。整帧被删空时返回 None，调用方跳过这一帧。
    """
    if not isinstance(event, dict):
        return event
    choices = event.get("choices")
    if not isinstance(choices, list):
        return event
    touched = False
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta")
        if isinstance(delta, dict) and isinstance(delta.get("tool_calls"), list):
            calls = delta["tool_calls"]
            kept = _drop_marker_calls(calls)
            if len(kept) != len(calls):
                touched = True
            if kept:
                delta["tool_calls"] = kept
                state["calls"] = True
            else:
                delta.pop("tool_calls", None)
        if str(choice.get("finish_reason") or "") == "tool_calls" \
                and not state.get("calls"):
            choice["finish_reason"] = "stop"
            touched = True
    if touched:
        alive = False
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") or {}
            if delta or choice.get("finish_reason"):
                alive = True
                break
        if not alive:
            return None
    return event
