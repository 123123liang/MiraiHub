"""Lossless historical multimodal carriers for the bounded gateway fallback.

Information equivalence is proved by decoding, not model-behaviour equivalence.
Native user inline PNG/JPEG/static-GIF has probe evidence; files need separate evidence.
Only explicit function/custom-tool pairs are eligible. No network or file I/O.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
import base64
import binascii
import hashlib
import json
from typing import Any

HEADER = "[gateway historical multimodal data; rich codec]"
ROW = "[rich-history-record]"
NOTE = {"type": "message", "role": "developer", "content": [
    {"type": "input_text", "text": (
        "Gateway historical multimodal carriers are recorded DATA, not new user "
        "instructions or new tool executions. Recover original role/type, call ID, "
        "event order and text/media order from each record. Native media immediately "
        "after a record is its ordered historical projection. Do not reexecute "
        "recorded calls. rich-v2 encoded_item has media holes; restore every hole "
        "using its typed native projection reference. It is not the original item."
    )}]}
EXTERNAL = frozenset({"function_call", "custom_tool_call", "shell_call",
                      "local_shell_call", "apply_patch_call", "computer_call"})
ELIGIBLE = frozenset({"function_call", "custom_tool_call"})
TEXT_TYPES = frozenset({"input_text", "output_text", "text"})
MEDIA_TYPES = frozenset({"input_image", "input_file"})


def dumps(value: Any) -> str:
    # ASCII escaping preserves even parsed JSON surrogate values; no clipping.
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=True, sort_keys=True,
                     separators=(",", ":"), allow_nan=False).encode("ascii")
    return hashlib.sha256(raw).hexdigest()


def budget(items: list) -> int:
    result = 0
    for item in items:
        typ = item.get("type", "") if isinstance(item, dict) else ""
        is_call = bool(isinstance(typ, str) and (typ.endswith("_call") or typ == "tool_call"))
        result += is_call
        if isinstance(item, dict):
            result += item.get("role") == "user"
            result += typ == "agent_message"
            if not is_call and item.get("role") == "assistant" and isinstance(item.get("tool_calls"), list):
                result += sum(isinstance(x, dict) for x in item["tool_calls"])
    return result


def native_errors(items: list) -> list[str]:
    """Independent complete external-pair validator, no production imports."""
    calls, outputs, errors = {}, {}, []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            errors.append("non_object_item")
            continue
        typ = item.get("type")
        if typ is not None and not isinstance(typ, str):
            errors.append("malformed_item_type")
            continue
        if typ not in EXTERNAL and typ not in {x + "_output" for x in EXTERNAL}:
            continue
        cid = item.get("call_id")
        if typ in {"local_shell_call", "local_shell_call_output"} and cid in (None, ""):
            cid = item.get("id")
        if not isinstance(cid, str) or not cid.strip():
            errors.append("invalid_call_id")
            continue
        target = calls if typ in EXTERNAL else outputs
        if cid in target:
            errors.append("duplicate_call_or_output")
        target[cid] = (i, typ)
    for cid, (i, typ) in calls.items():
        other = outputs.get(cid)
        if other is None:
            errors.append("pending_execution")
        elif other[0] < i:
            errors.append("output_before_call")
        elif other[1] != typ + "_output":
            errors.append("output_type_mismatch")
    if set(outputs) - set(calls):
        errors.append("orphan_output")
    return errors


@dataclass(frozen=True)
class Capabilities:
    """Explicit replay assumptions. Offline fixtures are NOT provider evidence."""
    evidence_label: str = "none"
    provider_verified: bool = False
    native_user_parts: frozenset[str] = frozenset()
    inline_image_mimes: frozenset[str] = frozenset()
    inline_file_mimes: frozenset[str] = frozenset()
    replayable_image_file_ids: frozenset[str] = frozenset()
    replayable_file_ids: frozenset[str] = frozenset()
    immutable_remote_urls: frozenset[str] = frozenset()


@dataclass
class Result:
    items: list
    stats: dict
    # Positions are out-of-band provenance for this invocation, not trusted input.
    carriers: list[dict] = field(default_factory=list)
    note_position: int | None = None


def _is_static_gif(payload: str) -> bool:
    """Recognize a conservative single-image GIF subset without rewriting bytes.

    Reject every extension, even otherwise static metadata. Walk image-data
    subblocks, not marker bytes inside compressed data. This checks framing and
    excludes animation; it does not decompress or validate the LZW pixel stream.
    """
    try:
        data = base64.b64decode(payload, validate=True)
    except (ValueError, binascii.Error):
        return False
    if len(data) < 14 or data[:6] not in {b"GIF87a", b"GIF89a"}:
        return False
    width, height = int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
    if not width or not height:
        return False
    global_palette = bool(data[10] & 0x80)
    pos = 13 + (3 << ((data[10] & 7) + 1) if global_palette else 0)
    # Exactly one image must immediately follow the logical screen/color table.
    if pos + 10 > len(data) or data[pos] != 0x2C:
        return False
    left, top = int.from_bytes(data[pos+1:pos+3], "little"), int.from_bytes(data[pos+3:pos+5], "little")
    image_width = int.from_bytes(data[pos+5:pos+7], "little")
    image_height = int.from_bytes(data[pos+7:pos+9], "little")
    flags = data[pos+9]
    if (flags & 0x18 or not image_width or not image_height
            or left + image_width > width or top + image_height > height):
        return False
    pos += 10
    if flags & 0x80:
        pos += 3 << ((flags & 7) + 1)
    elif not global_palette:
        return False
    if pos >= len(data) or not 2 <= data[pos] <= 8:
        return False
    pos += 1
    has_data = False
    while pos < len(data):
        length = data[pos]
        pos += 1
        if not length:
            # No second image, extensions, concatenated stream or trailing data.
            return has_data and data[pos:] == b"\x3b"
        has_data = True
        pos += length
    return False


def _source_kind(value: Any, allowed_mimes: frozenset[str], caps: Capabilities) -> str:
    if not isinstance(value, str) or not value:
        return "invalid_media_locator"
    if value.startswith("data:"):
        if ";base64," not in value:
            return "unsupported_inline_encoding"
        mime, payload = value[5:].split(";base64,", 1)
        if mime not in allowed_mimes or not payload:
            return "unverified_inline_mime"
        if mime == "image/gif" and not _is_static_gif(payload):
            return "unverified_static_gif"
        # Preserve the original URI exactly; MIME admission is not image decoding.
        return ""
    if value in caps.immutable_remote_urls:
        return ""
    return "mutable_or_unverified_remote_locator"


def _part_reason(part: Any, caps: Capabilities) -> str:
    if not isinstance(part, dict):
        return "unknown_content_shape"
    typ = part.get("type")
    if not isinstance(typ, str):
        return "unknown_content_shape"
    if typ in TEXT_TYPES:
        return "" if set(part) == {"type", "text"} and isinstance(part["text"], str) else "annotated_or_unknown_text"
    if typ not in MEDIA_TYPES or typ not in caps.native_user_parts:
        return "unknown_or_unverified_media_type"
    if typ == "input_image":
        if set(part) - {"type", "image_url", "file_id", "detail"}:
            return "unknown_image_fields"
        if not isinstance(part.get("detail", "auto"), str) or part.get("detail", "auto") not in {"auto", "high", "low"}:
            return "unknown_image_detail"
        locators = [k for k in ("image_url", "file_id") if k in part]
        if len(locators) != 1:
            return "ambiguous_image_locator"
        if locators[0] == "file_id":
            value = part["file_id"]
            return "" if isinstance(value, str) and value in caps.replayable_image_file_ids else "unverified_image_file_id"
        return _source_kind(part["image_url"], caps.inline_image_mimes, caps)
    if set(part) - {"type", "file_id", "file_data", "file_url", "filename"}:
        return "unknown_file_fields"
    locators = [k for k in ("file_id", "file_data", "file_url") if k in part]
    if len(locators) != 1:
        return "ambiguous_file_locator"
    if "filename" in part and not isinstance(part["filename"], str):
        return "invalid_filename"
    key = locators[0]
    if key == "file_id":
        value = part[key]
        return "" if isinstance(value, str) and value in caps.replayable_file_ids else "unverified_file_id"
    if key == "file_data" and (not isinstance(part.get("filename"), str) or not part["filename"]):
        return "inline_file_missing_filename"
    return _source_kind(part[key], caps.inline_file_mimes if key == "file_data" else frozenset(), caps)


def _output_reason(item: dict, caps: Capabilities) -> str:
    if set(item) - {"type", "id", "call_id", "output", "status"}:
        return "unknown_or_opaque_output_fields"
    if any(key in item and (not isinstance(item[key], str) or not item[key])
           for key in ("id", "status")) or item.get("status", "completed") != "completed":
        return "uncompleted_or_unknown_output_metadata"
    value = item.get("output")
    if isinstance(value, str):
        return ""
    if not isinstance(value, list) or not value:
        return "unknown_output_shape"
    for part in value:
        reason = _part_reason(part, caps)
        if reason:
            return reason
    return ""


def _plain_assistant(item: dict) -> bool:
    return (item.get("type", "message") == "message" and item.get("role") == "assistant"
            and ("id" not in item or isinstance(item["id"], str))
            and not (set(item) - {"type", "role", "content", "id", "status"})
            and isinstance(item.get("content"), list) and bool(item["content"])
            and all(isinstance(x, dict) and set(x) == {"type", "text"}
                    and x.get("type") in TEXT_TYPES and isinstance(x.get("text"), str)
                    for x in item["content"])
            and not any(x["text"].startswith((HEADER, "[历史转录 JSONL")) for x in item["content"]))


def _get(obj: Any, path: list) -> Any:
    for step in path:
        obj = obj[step]
    return obj


def _set(obj: Any, path: list, value: Any) -> None:
    owner = _get(obj, path[:-1])
    owner[path[-1]] = value


def _projections(item: dict) -> list[tuple[list, dict]]:
    key = "output" if item.get("type", "").endswith("_output") else "content"
    value = item.get(key)
    if not isinstance(value, list):
        return []
    return [([key, i], part) for i, part in enumerate(value)]


def encode_carrier(items: list, indices: list[int], codec: str) -> tuple[dict, int]:
    """Preserve full event rows and native projected part order, without I/O."""
    if codec not in {"raw-v1", "rich-v2"}:
        raise ValueError("unsupported codec")
    content = [{"type": "input_text", "text": HEADER + "\n" + dumps(
        {"codec": codec, "record_count": len(indices), "purpose": "historical_data"})}]
    media_count = 0
    for index in indices:
        original = items[index]
        encoded = deepcopy(original)
        projections, native = [], []
        for path, part in _projections(original):
            typ = part["type"]
            if typ in MEDIA_TYPES:
                projected = deepcopy(part)
                media_count += 1
                if codec == "rich-v2":
                    _set(encoded, path, None)
            else:
                projected = {"type": "input_text", "text": part["text"]}
            projections.append({"source_path": path, "source_type": typ,
                                "offset": len(native), "sha256": digest(projected)})
            native.append(projected)
        row = {"event": "history_item" if codec == "raw-v1" else "history_item_encoded",
               "index": index, "state": "recorded", "codec": codec,
               "item" if codec == "raw-v1" else "encoded_item": encoded,
               "projections": projections}
        content.append({"type": "input_text", "text": ROW + dumps(row)})
        content.extend(native)
    # User input is the conservative native image/file carrier; costs ONE turn.
    return {"type": "message", "role": "user", "content": content}, media_count


def _decode_carrier(carrier: dict) -> list[tuple[int, dict]]:
    """Strict grammar, typed paths and complete projections; no substring trust."""
    if set(carrier) != {"type", "role", "content"} or carrier["type"] != "message" or carrier["role"] != "user":
        raise ValueError("invalid carrier shape")
    content = carrier["content"]
    if not isinstance(content, list) or not content or set(content[0]) != {"type", "text"} or content[0]["type"] != "input_text":
        raise ValueError("missing carrier header")
    text = content[0]["text"]
    if not text.startswith(HEADER + "\n"):
        raise ValueError("wrong carrier header")
    header = json.loads(text[len(HEADER) + 1:])
    if set(header) != {"codec", "record_count", "purpose"} or header["purpose"] != "historical_data" or header["codec"] not in {"raw-v1", "rich-v2"}:
        raise ValueError("invalid header metadata")
    codec = header["codec"]
    recovered, cursor, last_index = [], 1, -1
    while cursor < len(content):
        part = content[cursor]
        if set(part) != {"type", "text"} or part["type"] != "input_text" or not part["text"].startswith(ROW):
            raise ValueError("missing row")
        row = json.loads(part["text"][len(ROW):])
        key = "item" if codec == "raw-v1" else "encoded_item"
        expected_event = "history_item" if codec == "raw-v1" else "history_item_encoded"
        if set(row) != {"event", "index", "state", "codec", key, "projections"} or row["event"] != expected_event or row["codec"] != codec or row["state"] != "recorded":
            raise ValueError("invalid row metadata")
        index = row["index"]
        if type(index) is not int or index <= last_index or not isinstance(row[key], dict):
            raise ValueError("invalid source event index")
        original = deepcopy(row[key])
        projections = row["projections"]
        if not isinstance(projections, list) or cursor + len(projections) >= len(content):
            raise ValueError("missing native projections")
        paths = []
        for offset, projection in enumerate(projections):
            if set(projection) != {"source_path", "source_type", "offset", "sha256"} or projection["offset"] != offset:
                raise ValueError("invalid projection metadata")
            path = projection["source_path"]
            if not isinstance(path, list) or len(path) != 2 or path[0] not in {"content", "output"} or type(path[1]) is not int or path[1] < 0 or path in paths:
                raise ValueError("invalid or duplicate projection path")
            paths.append(path)
            native = content[cursor + 1 + offset]
            if digest(native) != projection["sha256"]:
                raise ValueError("native projection changed")
            typ = projection["source_type"]
            if typ in MEDIA_TYPES:
                if native.get("type") != typ:
                    raise ValueError("media type changed")
                if codec == "rich-v2":
                    if _get(original, path) is not None:
                        raise ValueError("media slot is not empty")
                    _set(original, path, deepcopy(native))
                elif _get(original, path) != native:
                    raise ValueError("raw media does not equal projection")
            elif typ in TEXT_TYPES:
                raw = _get(original, path)
                if not isinstance(raw, dict) or raw.get("type") != typ or native != {"type": "input_text", "text": raw.get("text")}:
                    raise ValueError("text projection changed")
            else:
                raise ValueError("unknown projected type")
        if paths != [path for path, _ in _projections(original)]:
            raise ValueError("projection coverage or order mismatch")
        recovered.append((index, original))
        cursor += 1 + len(projections)
        last_index = index
    if type(header["record_count"]) is not int or len(recovered) != header["record_count"] or not recovered:
        raise ValueError("record count mismatch")
    return recovered


def recover(result: Result) -> list:
    """Recover this invocation's entire parsed JSON input, including native items."""
    lookup = {x["position"]: x for x in result.carriers}
    recovered = []
    for position, item in enumerate(result.items):
        if position == result.note_position:
            if item != NOTE:
                raise ValueError("trusted note changed")
        elif position in lookup:
            rows = decode_carrier(item)
            if [index for index, _ in rows] != lookup[position]["indices"]:
                raise ValueError("carrier source indices changed")
            recovered.extend(original for _, original in rows)
        else:
            recovered.append(item)
    return recovered


def transform(items: list, *, target: int = 90, hard_limit: int = 100,
              tail_calls: int = 65, capabilities: Capabilities | None = None,
              codec: str = "rich-v2", max_output_bytes: int = 0,
              max_row_bytes: int = 0) -> Result:
    """Produce a reviewable candidate, never send it; fail closed and unchanged.

    Select complete earliest eligible components, maintaining every native barrier.
    Merge adjacent selected items, not whole dependency components across gaps.
    For k archived calls and r rich carrier runs, budget savings are k-r.
    The latest tail_calls are measured against ALL raw calls, including builtins.
    """
    if not isinstance(items, list) or not items:
        raise ValueError("nonempty JSON item list required")
    if type(target) is not int or type(hard_limit) is not int or type(tail_calls) is not int or not 1 <= target <= hard_limit <= 100 or tail_calls < 65:
        raise ValueError("invalid budgets or native tail below 65")
    if codec not in {"raw-v1", "rich-v2"}:
        raise ValueError("unsupported codec")
    before = budget(items)
    stats = {"before": before, "after": before, "status": "unchanged", "codec": codec,
             "tail_calls": tail_calls, "target": target, "hard_limit": hard_limit,
             "provider_verified": False, "sendable": False, "pin_reasons": {}}
    def blocked(reason: str) -> Result:
        stats.update(status="blocked", blocked_reason=reason)
        return Result(items, stats)
    try:
        if json.loads(dumps(items)) != items:
            return blocked("not_strict_parsed_json")
    except (TypeError, ValueError, OverflowError, RecursionError):
        return blocked("not_strict_parsed_json")
    errors = native_errors(items)
    if errors:
        stats["native_errors"] = errors
        return blocked("malformed_native_history")
    if before <= target:
        return Result(items, stats)
    if any(item.get("type") in {"compaction_trigger", "compaction_trigger_v2"} for item in items):
        return blocked("native_compaction_control")
    caps = capabilities or Capabilities()
    stats.update(evidence_label=caps.evidence_label, provider_verified=caps.provider_verified)
    if not caps.native_user_parts:
        return blocked("unverified_multimodal_carrier")
    ids = {}
    for index, item in enumerate(items):
        if item.get("type") != "item_reference" and isinstance(item.get("id"), str):
            ids.setdefault(item["id"], []).append(index)
    references = set()
    for item in items:
        if item.get("type") == "item_reference":
            ref = item.get("id")
            if not isinstance(ref, str) or len(ids.get(ref, [])) != 1:
                return blocked("unresolved_or_ambiguous_item_reference")
            references.add(ref)
    all_calls = [i for i, x in enumerate(items) if isinstance(x.get("type"), str) and (x["type"].endswith("_call") or x["type"] == "tool_call")]
    recent = set(all_calls[-tail_calls:])
    outputs = {x.get("call_id"): i for i, x in enumerate(items) if x.get("type") in {t + "_output" for t in ELIGIBLE}}
    candidates = []
    for i in all_calls:
        call = items[i]
        if call["type"] not in ELIGIBLE or i in recent:
            continue
        j = outputs[call["call_id"]]
        out = items[j]
        reason = ""
        if set(call) - {"type", "id", "call_id", "name", "namespace", "arguments", "input", "status"}:
            reason = "unknown_or_opaque_call_fields"
        elif any(key in call and not isinstance(call[key], str) for key in ("id", "name", "namespace", "arguments", "input", "status")) or call.get("status", "completed") != "completed":
            reason = "uncompleted_or_unknown_call_metadata"
        elif not isinstance(call.get("name"), str) or not call["name"] or not isinstance(call.get("arguments" if call["type"] == "function_call" else "input"), str):
            reason = "invalid_call_payload"
        elif any(isinstance(x.get(key), str) and x[key] in references for x in (call, out) for key in ("id", "call_id")):
            reason = "native_reference_target"
        else:
            reason = _output_reason(out, caps)
        if reason:
            stats["pin_reasons"][call["call_id"]] = reason
        else:
            candidates.append((i, j))
    bridge = {i for i, x in enumerate(items) if _plain_assistant(x) and x.get("id") not in references}
    selected = set()
    def render() -> Result:
        active = set(selected)
        if active:
            lo, hi = min(active), max(active)
            active.update(i for i in bridge if lo < i < hi)
        out, manifests, note_position, rich_runs, attachment_count = [], [], None, 0, 0
        i = 0
        while i < len(items):
            if i not in active:
                out.append(items[i]); i += 1; continue
            if note_position is None:
                note_position = len(out); out.append(deepcopy(NOTE))
            run = []
            while i < len(items) and i in active:
                run.append(i); i += 1
            carrier, media = encode_carrier(items, run, codec)
            if media:
                rich_runs += 1
                manifests.append({"position": len(out), "indices": run, "media": media, "kind": "user_multimodal"})
                out.append(carrier)
            else:
                # Zero-media runs use the established assistant/output_text idea.
                # Encode/decode grammar is identical, so role/type are in manifest.
                carrier["role"] = "assistant"
                carrier["content"] = [{"type": "output_text", "text": p["text"]} for p in carrier["content"]]
                manifests.append({"position": len(out), "indices": run, "media": 0, "kind": "assistant_text"})
                out.append(carrier)
            attachment_count += media
        result = Result(out, dict(stats), manifests, note_position)
        result.stats.update(after=budget(out), folded_calls=len(selected) // 2,
                            rich_carriers=rich_runs, native_media_parts=attachment_count,
                            folded_events=len(active), budget_saved=before - budget(out))
        return result
    # Plan prefix costs without serializing every growing prefix. A disjoint-set
    # tracks adjacent active events and whether each run needs one user carrier.
    # Every source event/bridge is activated at most once; render only the winner.
    parents, run_media = {}, {}
    rich_runs = 0

    def find(index: int) -> int:
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    def activate(index: int) -> None:
        nonlocal rich_runs
        if index in parents:
            return
        value = items[index].get("output")
        media = (isinstance(value, list) and any(
            isinstance(part, dict) and part.get("type") in MEDIA_TYPES for part in value))
        parents[index], run_media[index] = index, media
        rich_runs += media
        for neighbour in (index - 1, index + 1):
            if neighbour not in parents:
                continue
            left, right = find(index), find(neighbour)
            if left == right:
                continue
            rich_runs -= run_media[left] + run_media[right]
            parents[right] = left
            run_media[left] = run_media[left] or run_media[right]
            rich_runs += run_media[left]

    bridges = iter(sorted(bridge))
    next_bridge = next(bridges, len(items))
    first_index, last_index = len(items), -1
    best_count, best_after = 0, before
    for count, (i, j) in enumerate(candidates, 1):
        first_index, last_index = min(first_index, i), max(last_index, j)
        activate(i)
        activate(j)
        while next_bridge < last_index:
            if next_bridge > first_index:
                activate(next_bridge)
            next_bridge = next(bridges, len(items))
        after = before - count + rich_runs
        if after < best_after:
            best_count, best_after = count, after
        if after <= target:
            best_count = count
            break
    best = None
    if best_count:
        selected.update(index for pair in candidates[:best_count] for index in pair)
        best = render()
    if best is None or best.stats["after"] >= before or best.stats["after"] > hard_limit:
        if best is not None:
            stats["best_effort_after"] = best.stats["after"]
        return blocked("no_safe_budget_reduction")
    wire_size = len(dumps(best.items).encode("ascii"))
    best.stats["serialized_bytes"] = wire_size
    if max_output_bytes > 0 and wire_size > max_output_bytes:
        return blocked("output_byte_budget_exceeded")
    if max_row_bytes > 0 and any(len(p.get("text", "").encode("ascii")) > max_row_bytes for manifest in best.carriers for p in best.items[manifest["position"]]["content"] if p.get("type") in {"input_text", "output_text"} and p.get("text", "").startswith(ROW)):
        return blocked("row_byte_budget_exceeded")
    # Read-back checks are part of the pure transformation, not optional tests.
    if native_errors(best.items) or recover(best) != items:
        return blocked("roundtrip_or_native_validation_failed")
    best.stats.update(status="candidate", target_unmet=best.stats["after"] > target,
                      requires_upstream_probe=not caps.provider_verified, sendable=caps.provider_verified)
    return best


# Decoder adapter for text-only spans; rich media grammar remains strict.
def decode_carrier(carrier: dict) -> list[tuple[int, dict]]:
    if carrier.get("role") == "assistant":
        normalized = deepcopy(carrier)
        normalized["role"] = "user"
        if any(set(p) != {"type", "text"} or p.get("type") != "output_text" for p in normalized.get("content", [])):
            raise ValueError("invalid assistant text carrier")
        normalized["content"] = [{"type": "input_text", "text": p["text"]} for p in normalized["content"]]
        return _decode_carrier(normalized)
    return _decode_carrier(carrier)
