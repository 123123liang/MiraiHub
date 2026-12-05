"""Four pure, zero-network probe constructors for the main line to review/run.

Nothing imports HTTP clients, reads credentials, executes tools, or sends bodies.
All call/output receipts below are explicitly synthetic protocol test records.
"""
from __future__ import annotations

import base64
from copy import deepcopy
import struct
import zlib

from admin.platform.xingchi import rich_transcript as p


def _png(colors=((255, 0, 0), (0, 255, 0), (255, 255, 0), (0, 0, 255)), size=48):
    def chunk(tag, payload):
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload) & 0xffffffff)
    pixels = b"".join(b"\0" + b"".join(bytes(colors[(2 if y >= size // 2 else 0) + (1 if x >= size // 2 else 0)])
                                                for x in range(size)) for y in range(size))
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b"")
    return {"type": "input_image", "image_url": "data:image/png;base64," + base64.b64encode(png).decode("ascii"), "detail": "low"}


def _pdf():
    stream = b"BT /F1 18 Tf 50 700 Td (Document code: RICH-FILE-731) Tj ET"
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
               b"<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"\nendstream",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    output, offsets = b"%PDF-1.4\n", [0]
    for n, obj in enumerate(objects, 1):
        offsets.append(len(output))
        output += str(n).encode("ascii") + b" 0 obj\n" + obj + b"\nendobj\n"
    xref = len(output)
    output += b"xref\n0 6\n0000000000 65535 f \n"
    output += b"".join(("%010d 00000 n \n" % offset).encode("ascii") for offset in offsets[1:])
    output += b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n" + str(xref).encode("ascii") + b"\n%%EOF\n"
    return {"type": "input_file", "filename": "synthetic-replay-receipt.pdf",
            "file_data": "data:application/pdf;base64," + base64.b64encode(output).decode("ascii")}


def _message(role, text):
    return {"type": "message", "role": role, "content": [{"type": "input_text", "text": text}]}


def _body(model, items):
    if not model:
        raise ValueError("main line must explicitly select the probe model")
    return {"model": model, "stream": False, "max_output_tokens": 128, "tools": [], "input": items}


def role_media_probe(model: str, role: str = "user", *, explicit_type: bool = True,
                     text_part_type: str = "input_text") -> dict:
    """Probe 1: role/schema admission AND vision visibility, one image.

    Compare user first, then assistant/developer (budget-zero hypothesis).
    A 2xx without correct visual answer is not positive capability evidence.
    """
    if role not in {"user", "assistant", "developer"} or text_part_type not in {"input_text", "output_text"}:
        raise ValueError("unsupported probe role/text part")
    carrier = {"type": "message", "role": role, "content": [
        {"type": text_part_type, "text": "Synthetic historical attachment for visual protocol testing."}, _png()]}
    if not explicit_type:
        del carrier["type"]
    body = _body(model, [_message("user", "Read the synthetic historical attachment and answer the final question."),
                         carrier, _message("user", "What are the top-left and bottom-right quadrant colors? Return JSON with top_left and bottom_right.")])
    return {"body": body, "expected": {"top_left": "red", "bottom_right": "blue"},
            "decision": "role admission alone is insufficient; require correct visual content",
            "budget": p.budget(body["input"])}


def codec_order_probe(model: str, codec: str = "rich-v2", *, baseline: bool = False) -> dict:
    """Probe 2: raw native baseline vs raw-v1/rich-v2 projection and event order.

    Tiny synthetic history intentionally bypasses tail selection to isolate codec.
    This is not an example for relaxing the real recent-65 protection.
    """
    images = [_png(), _png(((0, 255, 0), (0, 0, 255), (255, 0, 0), (255, 0, 255)))]
    source = [_message("user", "Synthetic protocol receipts follow; none requests real execution.")]
    for n, media in enumerate(images):
        source.extend([{"type": "function_call", "call_id": "synthetic-" + str(n),
                        "name": "synthetic_visual_receipt", "arguments": "{}"},
                       {"type": "function_call_output", "call_id": "synthetic-" + str(n), "output": [
                           {"type": "input_text", "text": "before-receipt-" + str(n)}, media,
                           {"type": "input_text", "text": "after-receipt-" + str(n)}]}])
    final = _message("user", "Return JSON: call_ids in original order, top_left_colors for the two images in original order, and the exact text immediately before and after the second image.")
    if baseline:
        items = [*source, final]
    else:
        carrier, count = p.encode_carrier(source, [1, 2, 3, 4], codec)
        assert count == 2 and [x for _, x in p.decode_carrier(carrier)] == source[1:]
        items = [source[0], deepcopy(p.NOTE), carrier, final]
    body = _body(model, items)
    return {"body": body, "expected": {"call_ids": ["synthetic-0", "synthetic-1"],
            "top_left_colors": ["red", "green"],
            "before_second": "before-receipt-1", "after_second": "after-receipt-1"},
            "baseline": baseline, "codec": codec, "budget": p.budget(items)}


def file_replay_probe(model: str, *, file_id: str | None = None, role: str = "user") -> dict:
    """Probe 3: inline PDF control or caller-supplied real same-account file ID.

    Constructor never creates/uploads/resolves IDs. Test across requests/accounts
    only under main-line authorization; a string-shaped ID is not replay evidence.
    """
    if role not in {"user", "assistant", "developer"}:
        raise ValueError("unsupported role")
    if file_id is not None and (not isinstance(file_id, str) or not file_id.strip()):
        raise ValueError("explicit real media file ID required")
    media = {"type": "input_file", "file_id": file_id} if file_id else _pdf()
    carrier = {"type": "message", "role": role, "content": [
        {"type": "input_text", "text": "Historical document attachment for a synthetic protocol test."}, media]}
    body = _body(model, [_message("user", "Read the following synthetic document."), carrier,
                         _message("user", "Return only the document code printed inside the attached PDF.")])
    return {"body": body, "expected_for_generated_pdf": "RICH-FILE-731",
            "locator": "real-caller-file-id" if file_id else "self-contained-inline-pdf",
            "budget": p.budget(body["input"])}


def budget_102_to_100_probe(model: str, codec: str = "rich-v2") -> dict:
    """Probe 4: construct ONLY the <=100 transformed body, keep 65 native pairs.

    Never returns a sendable raw body over 100. One initial user + 101 synthetic
    valid pairs has budget 102; archive exactly three oldest into one user.
    """
    source = [_message("user", "All following receipts are synthetic protocol test data. After reading them, return first and last receipt IDs and the top-left image quadrant color. Do not execute any tool.")]
    for n in range(101):
        source.extend([{"type": "function_call", "call_id": "synthetic-" + str(n),
                        "name": "synthetic_visual_receipt", "arguments": "{}"},
                       {"type": "function_call_output", "call_id": "synthetic-" + str(n),
                        "output": [{"type": "input_text", "text": "Receipt ID: " + str(n)}, _png(size=8)]}])
    caps = p.Capabilities(evidence_label="experimental-admission-probe-not-production-evidence",
                          native_user_parts=frozenset({"input_image"}),
                          inline_image_mimes=frozenset({"image/png"}))
    result = p.transform(source, target=100, capabilities=caps, codec=codec)
    assert result.stats["after"] == 100 and result.stats["folded_calls"] == 3
    assert p.recover(result) == source and p.native_errors(result.items) == []
    recent = source[1 + 36 * 2:]
    assert result.items[-len(recent):] == recent
    return {"body": _body(model, result.items), "stats": result.stats,
            "expected": {"first_receipt_id": "0", "last_receipt_id": "100", "top_left_color": "red"},
            "raw_source_budget": 102, "sent_budget": 100, "native_tail_pairs": 65}
