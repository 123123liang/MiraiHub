"""Offline MIME admission/byte-preservation checks, not provider semantics."""
import base64
from copy import deepcopy
from dataclasses import replace

import pytest

from admin.platform.xingchi import compaction as c
from admin.platform.xingchi import rich_transcript as rich
from tests.test_xingchi_rich_codec import CAPS, FILE, history, independent_recover


def image(mime, data):
    return {"type": "input_image", "detail": "low",
            "image_url": "data:" + mime + ";base64," + base64.b64encode(data).decode("ascii")}


# Fixed 48x48 synthetic red samples, same encoding shape as the successful
# controlled probes. Tests need no image library or network access.
JPEG_BYTES = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAIBAQEBAQIBAQECAgICAgQDAgICAgUEBAMEBgUGBgYFBgYGBwkIBgcJBwYGCAsICQoKCgoKBggLDAsKDAkKCgr/2wBDAQICAgICAgUDAwUKBwYHCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgr/wAARCAAwADADAREAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwD4vr+Uz/fwKACgAoAKACgAoAKACgAoAKACgAoAKACgAoAKACgAoAKACgAoAKACgAoAKACgAoAKACgAoAKACgAoAKACgD//2Q==")
GIF_BYTES = base64.b64decode(
    "R0lGODdhMAAwAIEAAP8AAAAAAAAAAAAAACwAAAAAMAAwAEAITwABCBxIsKDBgwgTKlzIsKHDhxAjSpxIsaLFixgzatzIsaPHjyBDihxJsqTJkyhTqlzJsqXLlzBjypxJs6bNmzhz6tzJs6fPn0CDCh2qMSAAOw==")
JPEG, STATIC_GIF = image("image/jpeg", JPEG_BYTES), image("image/gif", GIF_BYTES)
FRAME_START = 25  # 13-byte header/screen + four RGB palette entries.
ANIMATED_GIF = image("image/gif", GIF_BYTES[:-1] + GIF_BYTES[FRAME_START:])
WEBP = image("image/webp", base64.b64decode("UklGRiIAAABXRUJQVlA4TBUAAAAvL8ALAAcQ/Y/+B4CE8H+9GNH/1AMA"))
MIME_CAPS = replace(CAPS, inline_image_mimes=frozenset({"image/jpeg", "image/gif"}))


def local_palette_gif():
    frame = GIF_BYTES[FRAME_START:]
    return (GIF_BYTES[:10] + bytes([GIF_BYTES[10] & 0x7f]) + GIF_BYTES[11:13]
            + frame[:9] + bytes([frame[9] | 0x81]) + GIF_BYTES[13:FRAME_START] + frame[10:])


@pytest.mark.parametrize("data", [GIF_BYTES, b"GIF89a" + GIF_BYTES[6:], local_palette_gif()])
def test_conservative_static_gif_global_and_local_palettes(data):
    assert rich._is_static_gif(base64.b64encode(data).decode("ascii"))


def test_gif_structure_walks_subblock_lengths_not_compressed_marker_bytes():
    # Framing-only fixture: no pixel-decoding assertion is made by this gate.
    data = GIF_BYTES[:FRAME_START+11] + b"\x03\x2c\x21\x3b\x01\x2c\x00\x3b"
    assert rich._is_static_gif(base64.b64encode(data).decode("ascii"))


@pytest.mark.parametrize("length", range(len(GIF_BYTES)))
def test_every_truncated_static_gif_is_pinned(length):
    assert not rich._is_static_gif(base64.b64encode(GIF_BYTES[:length]).decode("ascii"))


@pytest.mark.parametrize("payload", ["!", "中文", "R0lGODdh\n", "R0lGODdh=", "", "YQ=="])
def test_bad_base64_or_non_gif_is_pinned(payload):
    assert not rich._is_static_gif(payload)


@pytest.mark.parametrize("extension", [
    b"\x21\xf9\x04\x00\x00\x00\x00\x00",  # graphic control
    b"\x21\xfe\x01x\x00",  # otherwise static comments remain conservative
    b"\x21\xff\x0bNETSCAPE2.0\x03\x01\x00\x00\x00",
    b"\x21\xff\x0bANIMEXTS1.0\x03\x01\x00\x00\x00",
    b"\x21\x01\x0c" + b"\x00" * 12 + b"\x00",  # plain-text rendering
    b"\x21\x7f\x01x\x00",  # unknown extension
])
@pytest.mark.parametrize("before", [True, False])
def test_all_gif_extensions_are_pinned_even_if_one_image(extension, before):
    pos = FRAME_START if before else len(GIF_BYTES)-1
    data = GIF_BYTES[:pos] + extension + GIF_BYTES[pos:]
    assert rich._part_reason(image("image/gif", data), MIME_CAPS) == "unverified_static_gif"


@pytest.mark.parametrize("data", [
    GIF_BYTES[:-1] + GIF_BYTES[FRAME_START:],  # second image without looping metadata
    GIF_BYTES + GIF_BYTES, GIF_BYTES + b"\x00",  # concatenated/trailing streams
    b"GIF90a" + GIF_BYTES[6:],
    GIF_BYTES[:6] + b"\x00\x00" + GIF_BYTES[8:],  # zero screen width
    GIF_BYTES[:FRAME_START+5] + b"\x00\x00" + GIF_BYTES[FRAME_START+7:],
    GIF_BYTES[:FRAME_START+1] + b"\x30\x00" + GIF_BYTES[FRAME_START+3:],  # off-screen
    GIF_BYTES[:FRAME_START+9] + b"\x18" + GIF_BYTES[FRAME_START+10:],
    GIF_BYTES[:FRAME_START+10] + b"\x01" + GIF_BYTES[FRAME_START+11:],  # LZW size
    GIF_BYTES[:FRAME_START+11] + b"\x00\x3b",  # no image data
    GIF_BYTES[:10] + b"\x00" + GIF_BYTES[11:13] + GIF_BYTES[FRAME_START:],  # no palette
])
def test_animated_malformed_or_ambiguous_gif_is_pinned(data):
    assert rich._part_reason(image("image/gif", data), MIME_CAPS) == "unverified_static_gif"


@pytest.mark.parametrize("media", [JPEG, STATIC_GIF])
def test_new_mime_lossless_roundtrip_and_product_budget(media):
    source = history(media=media)
    before = deepcopy(source)
    result = rich.transform(source, target=100, capabilities=MIME_CAPS, codec="rich-v2")
    assert result.stats["status"] == "candidate" and not result.stats["sendable"]
    assert independent_recover(result) == source == rich.recover(result)
    out, stats = c.fold_rich_items(source)
    assert stats["rich_fallback"] and c.count_model_turns(out) == 100 and c.validate(out) == []
    assert out[-130:] == source[-130:]
    assert all(a is b for a, b in zip(out[-130:], source[-130:]))
    assert source == before
    native = [part for item in out for part in item.get("content", []) if part.get("type") == "input_image"]
    assert native == [media] * 3  # no byte rewrite, duplication or textual media substitution


@pytest.mark.parametrize("media", [JPEG, STATIC_GIF])
def test_new_mime_digest_and_line_caps_are_inclusive(media):
    source = history(media=media)
    expected, stats = c.fold_rich_items(source)
    cap = stats["digest_chars"]
    out, at = c.fold_rich_items(source, digest_chars=cap)
    blocked, below = c.fold_rich_items(source, digest_chars=cap-1)
    assert out == expected and not at.get("blocked_reason")
    assert blocked is source and below["blocked_reason"] == "digest_budget_exceeded"
    # The line cap covers complete original rows as well as the hole encoding.
    originals = [c._j({"event": "history_item", "index": i, "state": "recorded", "item": source[i]})
                 for i in range(1, 7)]
    encoded = [part["text"][len(rich.ROW):] for item in expected for part in item.get("content", [])
               if part.get("text", "").startswith(rich.ROW)]
    line_cap = max(map(len, originals + encoded))
    out, at = c.fold_rich_items(source, line_chars=line_cap)
    blocked, below = c.fold_rich_items(source, line_chars=line_cap-1)
    assert out == expected and not at.get("blocked_reason")
    assert blocked is source and below["blocked_reason"] == "line_budget_exceeded"


@pytest.mark.parametrize("media", [ANIMATED_GIF, WEBP, FILE])
def test_product_still_pins_animation_and_unverified_webp_or_pdf_archive(media):
    source = history(media=media)
    out, stats = c.fold_rich_items(source)
    assert out is source and stats.get("blocked_reason") and not stats.get("rich_fallback")
