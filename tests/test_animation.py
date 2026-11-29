"""Animation-aware alpha validation (APNG, animated GIF, animated WebP).

Every animation is generated in-code with Pillow (plus a tiny chunk patcher for APNG
negative cases); no binary fixtures.
"""

from __future__ import annotations

import io
import json
import struct
import zlib
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFile

from transparency_assurance import alpha_diff as ad
from transparency_assurance import animation as an
from transparency_assurance.alpha_diff import compare_alpha_files, compare_alpha_frames
from transparency_assurance.animation import AnimationBudget, open_frames, validate_animation_alpha
from transparency_assurance.cli import main
from transparency_assurance.profiles import TransparencyPolicy
from transparency_assurance.validator import ANIMATION_ALPHA_GATE, inspect_asset, report_without_asset_bytes

SCHEMA = json.loads((Path(__file__).resolve().parents[1] / "schemas" / "qa-attestation.schema.json").read_text())
SIZE = 64
CANVAS = SIZE * SIZE


# ---------------------------------------------------------------- generators

def _cutout(shift: int = 0) -> Image.Image:
    """Opaque disc with a soft 1px ring on a transparent background (passes frame-0 gates)."""
    im = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.ellipse((14 + shift, 14, 46 + shift, 46), fill=(200, 30, 30, 128))
    d.ellipse((15 + shift, 15, 45 + shift, 45), fill=(200, 30, 30, 255))
    return im


def _opaque(colour=(20, 60, 160)) -> Image.Image:
    im = Image.new("RGBA", (SIZE, SIZE), colour + (255,))
    ImageDraw.Draw(im).ellipse((15, 15, 45, 45), fill=(200, 30, 30, 255))
    return im


def _checker(tile: int = 8) -> Image.Image:
    im = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 255))
    d = ImageDraw.Draw(im)
    for y in range(0, SIZE, tile):
        for x in range(0, SIZE, tile):
            c = (224, 224, 224, 255) if (x // tile + y // tile) % 2 == 0 else (184, 184, 184, 255)
            d.rectangle((x, y, x + tile - 1, y + tile - 1), fill=c)
    return im


def _apng(frames: list[Image.Image], **kw) -> bytes:
    buf = io.BytesIO()
    frames[0].save(buf, "PNG", save_all=True, append_images=frames[1:], duration=80, loop=0, **kw)
    return buf.getvalue()


def _webp(frames: list[Image.Image]) -> bytes:
    buf = io.BytesIO()
    frames[0].save(buf, "WEBP", save_all=True, append_images=frames[1:], duration=80, loop=0, lossless=True)
    return buf.getvalue()


def _gif_frame(*, opaque: bool = False, shift: int = 0) -> Image.Image:
    im = Image.new("P", (SIZE, SIZE), 0)
    im.putpalette([0, 0, 0, 200, 30, 30, 30, 200, 30] + [0] * (253 * 3))
    if opaque:
        im.paste(2, (0, 0, SIZE, SIZE))
    im.paste(1, (16 + shift, 16, 40 + shift, 40))
    return im


def _gif(frames: list[Image.Image]) -> bytes:
    buf = io.BytesIO()
    frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:], transparency=0,
                   duration=80, loop=0, disposal=2, optimize=False)
    return buf.getvalue()


def _good_apng(n: int = 3) -> bytes:
    return _apng([_cutout(shift=2 * i) for i in range(n)])


def _write(tmp_path: Path, data: bytes, name: str = "anim.png") -> Path:
    p = tmp_path / name
    p.write_bytes(data)
    return p


def _chunks(data: bytes) -> list[tuple[bytes, bytes]]:
    out, pos = [], 8
    while pos < len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        out.append((data[pos + 4:pos + 8], data[pos + 8:pos + 8 + length]))
        pos += 12 + length
    return out


def _rebuild(chunks: list[tuple[bytes, bytes]]) -> bytes:
    body = b"".join(
        struct.pack(">I", len(p)) + t + p + struct.pack(">I", zlib.crc32(t + p) & 0xFFFFFFFF) for t, p in chunks
    )
    return b"\x89PNG\r\n\x1a\n" + body


def _patch(data: bytes, ctype: bytes, fn, occurrence: int = 0) -> bytes:
    """Rewrite the n-th ``ctype`` chunk payload with valid CRC."""
    chunks, seen = _chunks(data), 0
    for i, (t, p) in enumerate(chunks):
        if t == ctype:
            if seen == occurrence:
                chunks[i] = (t, fn(p))
                break
            seen += 1
    return _rebuild(chunks)


def _check(instance, schema, path="$"):
    """JSON-Schema subset checker (type/enum/const/required/properties/items/min/max)."""
    types = {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}
    if "type" in schema:
        allowed = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        ok = False
        for t in allowed:
            if t == "integer":
                ok |= isinstance(instance, int) and not isinstance(instance, bool)
            elif t == "number":
                ok |= isinstance(instance, (int, float)) and not isinstance(instance, bool)
            else:
                ok |= isinstance(instance, types[t])
        assert ok, f"{path}: {instance!r} not of type {allowed}"
    if "enum" in schema:
        assert instance in schema["enum"], f"{path}: {instance!r} not in {schema['enum']}"
    if "const" in schema:
        assert instance == schema["const"], f"{path}: {instance!r} != {schema['const']}"
    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema:
            assert instance >= schema["minimum"], path
        if "maximum" in schema:
            assert instance <= schema["maximum"], path
    if isinstance(instance, dict):
        for key in schema.get("required", []):
            assert key in instance, f"{path}: missing {key}"
        for key, sub in schema.get("properties", {}).items():
            if key in instance:
                _check(instance[key], sub, f"{path}.{key}")
    if isinstance(instance, list) and "items" in schema:
        for i, item in enumerate(instance):
            _check(item, schema["items"], f"{path}[{i}]")


def _check_report(report):
    _check(report, SCHEMA)


# ---------------------------------------------------------------- all-good animations

@pytest.mark.parametrize("encode,name", [
    (lambda: _good_apng(3), "anim.png"),
    (lambda: _gif([_gif_frame(shift=2 * i) for i in range(3)]), "anim.gif"),
    (lambda: _webp([_cutout(shift=2 * i) for i in range(3)]), "anim.webp"),
])
def test_all_good_animation_passes_every_frame(tmp_path, encode, name):
    report = inspect_asset(_write(tmp_path, encode(), name))
    gate = report["gates"][ANIMATION_ALPHA_GATE]
    anim = report["animation_alpha"]
    assert gate["status"] == "PASS" and gate["metrics"]["animation_alpha_code"] == an.ANIMATION_ALPHA_VALID
    assert anim["status"] == "PASS" and anim["code"] == an.ANIMATION_ALPHA_VALID and anim["failure_codes"] == []
    assert anim["frame_count"] == 3 and anim["frames_validated"] == 3 and anim["first_failing_frame"] is None
    assert [f["index"] for f in anim["frames"]] == [0, 1, 2]
    assert all(f["status"] == "PASS" and f["meaningful_alpha"] and f["alpha_min"] == 0 for f in anim["frames"])
    assert report["source_representation"]["animation"]["validated_frames"] == 3
    assert not any("first frame" in w or "only" in w for w in report["warnings"])
    _check_report(report)


def test_all_good_apng_is_target_compliant(tmp_path):
    report = inspect_asset(_write(tmp_path, _good_apng(4)))
    assert report["target_compliant"] is True
    assert report["capability_state"] == "VERIFIED_TARGET_COMPLIANT"
    assert "all 4 frames' alpha validated" in report["source_representation"]["animation"]["note"]


# ---------------------------------------------------------------- frame 2 loses alpha

@pytest.mark.parametrize("encode,name", [
    (lambda: _apng([_cutout(), _opaque(), _cutout(4)]), "anim.png"),
    (lambda: _gif([_gif_frame(), _gif_frame(opaque=True), _gif_frame(shift=4)]), "anim.gif"),
    (lambda: _webp([_cutout(), _opaque(), _cutout(4)]), "anim.webp"),
])
def test_frame_two_losing_alpha_fails_gate(tmp_path, encode, name):
    report = inspect_asset(_write(tmp_path, encode(), name))
    anim = report["animation_alpha"]
    assert anim["status"] == "FAIL" and anim["code"] == an.FRAME_ALPHA_LOST
    assert anim["first_failing_frame"] == 1 and anim["frames_validated"] == 3
    assert [f["status"] for f in anim["frames"]] == ["PASS", "FAIL", "PASS"]
    bad = anim["frames"][1]
    assert bad["failure_codes"] == [an.FRAME_ALPHA_LOST]
    assert bad["alpha_min"] == 255 and bad["opaque_ratio"] == 1.0 and bad["meaningful_alpha"] is False
    gate = report["gates"][ANIMATION_ALPHA_GATE]
    assert gate["status"] == "FAIL" and gate["metrics"]["first_failing_frame"] == 1
    # Frame 0 alone would pass: the animation gate is what catches it.
    assert report["gates"]["MEANINGFUL_ALPHA_USAGE"]["status"] == "PASS"
    assert report["target_compliant"] is False
    assert report["capability_state"] == "FAILED_QA_REPAIRABLE"
    assert "first failing frame 1" in report["source_representation"]["animation"]["note"]
    _check_report(report)


def test_gif_frame_without_transparency_reports_no_alpha_representation(tmp_path):
    report = inspect_asset(_write(tmp_path, _gif([_gif_frame(), _gif_frame(opaque=True)]), "a.gif"))
    frames = report["animation_alpha"]["frames"]
    assert frames[0]["has_alpha_representation"] is True
    assert frames[1]["alpha_max"] == 255 and frames[1]["status"] == "FAIL"


def test_last_frame_failing_identified(tmp_path):
    report = inspect_asset(_write(tmp_path, _apng([_cutout(), _cutout(2), _cutout(4), _opaque()])))
    anim = report["animation_alpha"]
    assert anim["first_failing_frame"] == 3 and [f["status"] for f in anim["frames"]][-1] == "FAIL"


def test_multiple_failing_frames_aggregate_codes(tmp_path):
    data = _apng([_cutout(), _opaque(), _checker(), _cutout()])
    anim = inspect_asset(_write(tmp_path, data))["animation_alpha"]
    assert anim["first_failing_frame"] == 1 and anim["code"] == an.FRAME_ALPHA_LOST
    assert anim["failure_codes"] == [an.FRAME_ALPHA_LOST, an.FRAME_FAKE_CHECKERBOARD]
    assert anim["frames"][2]["failure_codes"] == [an.FRAME_ALPHA_LOST, an.FRAME_FAKE_CHECKERBOARD]
    assert "failing frames [1, 2]" in anim["reason"]


# ---------------------------------------------------------------- policies / checkerboard

def test_forbidden_profile_fails_frame_with_transparency(tmp_path):
    data = _apng([_opaque(), _opaque((90, 90, 20)), _cutout()])
    report = inspect_asset(_write(tmp_path, data), "pwa-maskable")
    anim = report["animation_alpha"]
    assert anim["code"] == an.FRAME_TRANSPARENCY_FORBIDDEN and anim["first_failing_frame"] == 2
    assert report["gates"]["MEANINGFUL_ALPHA_USAGE"]["status"] == "PASS"  # frame 0 is opaque
    assert report["target_compliant"] is False


def test_forbidden_profile_all_opaque_animation_passes(tmp_path):
    data = _apng([_opaque(), _opaque((90, 90, 20)), _opaque((10, 120, 10))])
    anim = inspect_asset(_write(tmp_path, data), "pwa-maskable")["animation_alpha"]
    assert anim["status"] == "PASS"


@pytest.mark.parametrize("profile", ["android-adaptive-foreground", "google-play-app-icon"])
def test_layer_specific_and_allowed_profiles_accept_opaque_frame(tmp_path, profile):
    data = _apng([_cutout(), _opaque(), _cutout()])
    anim = inspect_asset(_write(tmp_path, data), profile)["animation_alpha"]
    assert anim["status"] == "PASS"
    assert anim["frames"][1]["meaningful_alpha"] is False


def test_baked_checkerboard_in_later_frame_fails(tmp_path):
    data = _apng([_cutout(), _cutout(2), _checker()])
    anim = inspect_asset(_write(tmp_path, data), "google-play-app-icon")["animation_alpha"]
    assert anim["code"] == an.FRAME_FAKE_CHECKERBOARD and anim["first_failing_frame"] == 2
    assert anim["frames"][2]["checkerboard"]["detected"] is True


def test_checkerboard_budget_limits_and_dedupes(tmp_path):
    # Pillow merges identical *consecutive* APNG frames, so the duplicate is frame 2.
    data = _apng([_cutout(), _cutout(2), _cutout(), _cutout(4)])
    # Budget for exactly two distinct frames; frame 2 duplicates frame 0 and reuses its result.
    r = validate_animation_alpha(data, TransparencyPolicy.REQUIRED, checkerboard_pixel_budget=2 * CANVAS)
    assert r.frame_count == 4
    checks = [f["checkerboard"] for f in r.frames]
    assert checks[0] is not None and checks[1] is not None and checks[2] == checks[0] and checks[3] is None
    assert r.checkerboard_frames_checked == 3 and r.status == "PASS"


# ---------------------------------------------------------------- budgets (fail closed)

def test_frame_limit_exceeded_fails_closed(tmp_path):
    report = inspect_asset(_write(tmp_path, _good_apng(3)), max_frames=2)
    anim = report["animation_alpha"]
    assert anim["code"] == an.ANIMATION_FRAME_LIMIT_EXCEEDED and anim["frames_validated"] == 0
    assert anim["frames"] == [] and anim["frame_count"] == 3 and anim["first_failing_frame"] is None
    assert anim["budget"]["max_frames"] == 2
    assert report["gates"][ANIMATION_ALPHA_GATE]["status"] == "FAIL"
    assert report["capability_state"] == "FAILED_QA_REGENERATE" and report["target_compliant"] is False
    assert any("only 0 frame(s) validated" in w for w in report["warnings"])
    assert report["source_representation"]["animation"]["validated_frames"] == 0
    _check_report(report)


def test_frame_limit_is_inclusive(tmp_path):
    assert inspect_asset(_write(tmp_path, _good_apng(3)), max_frames=3)["animation_alpha"]["status"] == "PASS"


@pytest.mark.parametrize("budget,expected", [
    (3 * CANVAS - 1, an.ANIMATION_PIXEL_BUDGET_EXCEEDED),
    (3 * CANVAS, an.ANIMATION_ALPHA_VALID),
])
def test_total_pixel_budget_inclusive_boundary(tmp_path, budget, expected):
    report = inspect_asset(_write(tmp_path, _good_apng(3)), max_total_frame_pixels=budget)
    anim = report["animation_alpha"]
    assert anim["code"] == expected
    assert anim["budget"] == {"max_frames": an.DEFAULT_MAX_FRAMES, "max_total_frame_pixels": budget, "total_frame_pixels": 3 * CANVAS}


@pytest.mark.parametrize("frames,expected", [
    (4, an.ANIMATION_ALPHA_VALID),
    (5, an.ANIMATION_PIXEL_BUDGET_EXCEEDED),
])
def test_default_budget_is_multiple_of_max_pixels(tmp_path, frames, expected):
    report = inspect_asset(_write(tmp_path, _good_apng(frames)), max_pixels=CANVAS)
    anim = report["animation_alpha"]
    assert anim["budget"]["max_total_frame_pixels"] == an.FRAME_BUDGET_MULTIPLIER * CANVAS
    assert anim["code"] == expected


def test_gif_pixel_budget_exceeded(tmp_path):
    data = _gif([_gif_frame(shift=i) for i in range(3)])
    report = inspect_asset(_write(tmp_path, data, "a.gif"), max_total_frame_pixels=CANVAS)
    assert report["animation_alpha"]["code"] == an.ANIMATION_PIXEL_BUDGET_EXCEEDED
    assert report["capability_state"] == "FAILED_QA_REGENERATE"


def test_declared_huge_frame_count_rejected_before_decode(tmp_path):
    # acTL claims a million frames: rejected on the declared count, no frame decoding.
    data = _patch(_good_apng(3), b"acTL", lambda p: struct.pack(">II", 1_000_000, 0))
    report = inspect_asset(_write(tmp_path, data))
    anim = report["animation_alpha"]
    assert anim["code"] == an.ANIMATION_FRAME_LIMIT_EXCEEDED and anim["frame_count"] == 1_000_000
    assert anim["frames_validated"] == 0
    assert report["capability_state"] == "FAILED_QA_REGENERATE"


def test_corrupt_later_frame_fails_closed_with_frame_index(tmp_path):
    # fdAT for frame 1 keeps its sequence number and a valid CRC but carries garbage zlib.
    data = _patch(_good_apng(3), b"fdAT", lambda p: p[:4] + b"\x78\x9c" + b"\xff" * 40)
    report = inspect_asset(_write(tmp_path, data))
    anim = report["animation_alpha"]
    assert report["gates"]["FILE_IDENTITY"]["status"] == "PASS"  # frame 0 decodes fine
    assert anim["code"] == an.ANIMATION_FRAME_DECODE_FAILED
    assert anim["first_failing_frame"] == 1 and anim["frames_validated"] == 1
    assert report["capability_state"] == "FAILED_QA_REGENERATE"


def test_actl_overstating_frames_fails_closed(tmp_path):
    data = _patch(_good_apng(3), b"acTL", lambda p: struct.pack(">II", 4, 0))
    anim = inspect_asset(_write(tmp_path, data))["animation_alpha"]
    assert anim["status"] == "FAIL" and anim["code"] in an.UNINSPECTABLE_CODES
    assert anim["frames_validated"] < 4


@pytest.mark.parametrize("kwargs", [{"max_frames": 0}, {"max_total_frame_pixels": 0}, {"max_frames": True}, {"max_frames": 1.5}])
def test_budget_rejects_invalid_limits(kwargs):
    with pytest.raises(ValueError):
        AnimationBudget(**kwargs)


def test_open_frames_restores_pillow_globals():
    before = (Image.MAX_IMAGE_PIXELS, ImageFile.LOAD_TRUNCATED_IMAGES)
    with open_frames(_good_apng(2), max_pixels=CANVAS) as src:
        assert Image.MAX_IMAGE_PIXELS == CANVAS and ImageFile.LOAD_TRUNCATED_IMAGES is False
        assert src.frame(1).rgba.shape == (SIZE, SIZE, 4)
    assert (Image.MAX_IMAGE_PIXELS, ImageFile.LOAD_TRUNCATED_IMAGES) == before
    with pytest.raises(an.AnimationError):
        with open_frames(_good_apng(3), budget=AnimationBudget(max_frames=1)):
            pass
    assert (Image.MAX_IMAGE_PIXELS, ImageFile.LOAD_TRUNCATED_IMAGES) == before


def test_frames_are_composited_not_raw_deltas():
    # Pillow encodes later APNG frames as sub-rectangles; we must see the full canvas.
    frames = [_cutout(), _cutout()]
    frames[1].paste((20, 200, 20, 255), (30, 30, 34, 34))
    with open_frames(_apng(frames)) as src:
        assert np.array_equal(src.frame(1).rgba[:, :, 3], np.asarray(frames[1])[:, :, 3])


# ---------------------------------------------------------------- single frame / unavailable

def test_single_frame_reports_not_applicable(tmp_path):
    p = tmp_path / "still.png"
    _cutout().save(p)
    report = inspect_asset(p)
    assert report["gates"][ANIMATION_ALPHA_GATE]["status"] == "NOT_APPLICABLE"
    assert "animation_alpha" not in report
    assert report["target_compliant"] is True


def test_unavailable_bytes_mark_animation_unverified():
    report = report_without_asset_bytes()
    assert report["gates"][ANIMATION_ALPHA_GATE]["status"] == "UNVERIFIED"


def test_undecodable_apng_records_zero_validated_frames(tmp_path):
    data = _good_apng(3)
    report = inspect_asset(_write(tmp_path, data[: len(data) // 2]))
    assert report["gates"]["FILE_IDENTITY"]["status"] == "FAIL"
    anim = report["source_representation"]["animation"]
    assert anim["validated_frames"] == 0 and "no frames were validated" in anim["note"]


def test_animation_report_is_deterministic(tmp_path):
    p = _write(tmp_path, _apng([_cutout(), _opaque(), _cutout(4)]))
    a, b = inspect_asset(p), inspect_asset(p)
    assert json.dumps(a["animation_alpha"], sort_keys=True) == json.dumps(b["animation_alpha"], sort_keys=True)
    assert a["gates"] == b["gates"]


# ---------------------------------------------------------------- EDIT_PRESERVE_ALPHA, frame by frame

def _recolour_frames(frames):
    out = []
    for f in frames:
        arr = np.asarray(f).copy()
        arr[:, :, :3] = np.roll(arr[:, :, :3], 2, axis=2)
        out.append(Image.fromarray(arr, "RGBA"))
    return out


def _src_frames():
    return [_cutout(shift=2 * i) for i in range(3)]


def test_animated_edit_preserving_alpha_passes_frame_by_frame(tmp_path):
    src = _write(tmp_path, _apng(_src_frames()), "src.png")
    out = _write(tmp_path, _apng(_recolour_frames(_src_frames())), "out.png")
    report = inspect_asset(out, edit_source=src)
    diff = report["edit_alpha_diff"]
    assert diff["status"] == "PASS" and diff["code"] == ad.ALPHA_PRESERVED
    m = diff["metrics"]
    assert m["frame_comparison"] == "frame_by_frame" and m["frames_compared"] == 3
    assert m["source_frame_count"] == m["output_frame_count"] == 3
    assert m["first_failing_frame"] is None and m["max_abs_delta"] == 0
    assert [f["status"] for f in m["frames"]] == ["PASS"] * 3
    assert report["gates"]["EDIT_PRESERVE_ALPHA"]["status"] == "PASS"
    assert report["target_compliant"] is True
    _check_report(report)


def test_animated_edit_losing_alpha_on_frame_two_fails(tmp_path):
    src = _write(tmp_path, _apng(_src_frames()), "src.png")
    edited = _recolour_frames(_src_frames())
    edited[1] = _opaque()
    out = _write(tmp_path, _apng(edited), "out.png")
    diff = inspect_asset(out, edit_source=src, profile_name="google-play-app-icon")["edit_alpha_diff"]
    assert diff["status"] == "FAIL" and diff["code"] == ad.ALPHA_LOST
    m = diff["metrics"]
    assert m["first_failing_frame"] == 1 and m["failing_frames"] == [1]
    assert [f["status"] for f in m["frames"]] == ["PASS", "FAIL", "PASS"]
    assert ad.ALPHA_LOST in diff["failure_codes"] and "first failing frame 1" in diff["reason"]


def test_animated_edit_small_alpha_change_on_one_frame_fails(tmp_path):
    src_frames = _src_frames()
    edited = [f.copy() for f in src_frames]
    arr = np.asarray(edited[2]).copy()
    arr[:, :, 3] = np.where(arr[:, :, 3] == 255, 200, arr[:, :, 3])
    edited[2] = Image.fromarray(arr, "RGBA")
    r = compare_alpha_frames(_apng(src_frames), _apng(edited))
    assert r.status == "FAIL" and r.code == ad.ALPHA_MAX_DELTA_EXCEEDED
    assert r.metrics["first_failing_frame"] == 2 and r.metrics["max_abs_delta"] == 55


def test_animated_gif_edit_preserving_alpha_passes():
    src = _gif([_gif_frame(shift=i) for i in range(3)])
    frames = []
    for i in range(3):
        f = _gif_frame(shift=i)
        f.putpalette([0, 0, 0, 30, 30, 200, 30, 200, 30] + [0] * (253 * 3))
        frames.append(f)
    r = compare_alpha_frames(src, _gif(frames))
    assert r.status == "PASS" and r.metrics["frames_compared"] == 3


@pytest.mark.parametrize("out_frames", [2, 4])
def test_frame_count_mismatch_fails(tmp_path, out_frames):
    src = _write(tmp_path, _apng(_src_frames()), "src.png")
    out = _write(tmp_path, _good_apng(out_frames), "out.png")
    report = inspect_asset(out, edit_source=src)
    diff = report["edit_alpha_diff"]
    assert diff["status"] == "FAIL" and diff["code"] == ad.FRAME_COUNT_MISMATCH
    assert diff["metrics"]["source_frame_count"] == 3 and diff["metrics"]["output_frame_count"] == out_frames
    assert report["gates"]["EDIT_PRESERVE_ALPHA"]["status"] == "FAIL" and report["target_compliant"] is False
    _check_report(report)


def test_animated_source_edited_into_still_is_frame_count_mismatch(tmp_path):
    src = _write(tmp_path, _apng(_src_frames()), "src.png")
    out = tmp_path / "out.png"
    _src_frames()[0].save(out)
    diff = inspect_asset(out, edit_source=src)["edit_alpha_diff"]
    assert diff["code"] == ad.FRAME_COUNT_MISMATCH
    assert diff["metrics"]["output_frame_count"] == 1


def test_animated_dimension_mismatch_fails():
    small = [f.resize((32, 32)) for f in _src_frames()]
    r = compare_alpha_frames(_apng(_src_frames()), _apng(small))
    assert r.code == ad.DIMENSION_MISMATCH


@pytest.mark.parametrize("side", ["source", "output"])
def test_animated_diff_budget_exceeded_is_unverified(side):
    big = _apng(_src_frames())
    # Budget allows 2 frames: whichever side has 3 frames cannot be inspected.
    src, out = (big, _good_apng(2)) if side == "source" else (_good_apng(2), big)
    r = compare_alpha_frames(src, out, budget=AnimationBudget(max_frames=2))
    assert r.status == "UNVERIFIED" and r.code == ad.FRAMES_NOT_VERIFIABLE
    assert r.metrics["frames_side"] == side
    assert r.metrics["animation_failure_code"] == an.ANIMATION_FRAME_LIMIT_EXCEEDED


def test_source_over_budget_gives_edit_unverified_state(tmp_path):
    src = _write(tmp_path, _apng(_src_frames() + [_cutout(6)]), "src.png")
    out = _write(tmp_path, _good_apng(3), "out.png")
    report = inspect_asset(out, edit_source=src, max_frames=3)
    assert report["animation_alpha"]["status"] == "PASS"
    assert report["edit_alpha_diff"]["code"] == ad.FRAMES_NOT_VERIFIABLE
    assert report["capability_state"] == "EDIT_PRESERVE_ALPHA_UNVERIFIED" and report["target_compliant"] is False


def test_animated_output_without_bytes_is_unverified(tmp_path):
    src = _write(tmp_path, _apng(_src_frames()), "src.png")
    output = Image.open(io.BytesIO(_apng(_src_frames())))
    r = compare_alpha_files(src, output)
    assert r.status == "UNVERIFIED" and r.code == ad.OUTPUT_FRAMES_UNAVAILABLE


def test_single_frame_diff_keeps_single_image_behaviour(tmp_path):
    src = tmp_path / "s.png"
    out = tmp_path / "o.png"
    _cutout().save(src)
    _recolour_frames([_cutout()])[0].save(out)
    diff = inspect_asset(out, edit_source=src)["edit_alpha_diff"]
    assert diff["status"] == "PASS" and diff["metrics"]["frame_comparison"] == "single_frame"
    assert "frames" not in diff["metrics"]


def test_schema_lists_animation_codes():
    codes = set(SCHEMA["properties"]["animation_alpha"]["properties"]["code"]["enum"])
    assert codes == {an.ANIMATION_ALPHA_VALID, *an.FRAME_FAIL_CODES, *an.UNINSPECTABLE_CODES}
    diff_codes = set(SCHEMA["properties"]["edit_alpha_diff"]["properties"]["code"]["enum"])
    assert {ad.FRAME_COUNT_MISMATCH, ad.FRAMES_NOT_VERIFIABLE, ad.OUTPUT_FRAMES_UNAVAILABLE} <= diff_codes


# ---------------------------------------------------------------- CLI

def test_cli_attest_reports_animation_code(tmp_path, capsys):
    asset = _write(tmp_path, _apng([_cutout(), _opaque(), _cutout()]))
    out = tmp_path / "att.json"
    with pytest.raises(SystemExit) as exc:
        main_args(["attest", str(asset), "--json", str(out)])
    assert exc.value.code == 2
    summary = json.loads(capsys.readouterr().out)
    assert summary["animation_alpha_code"] == an.FRAME_ALPHA_LOST and summary["first_failing_frame"] == 1
    _check_report(json.loads(out.read_text()))


def test_cli_validate_budget_flags(tmp_path, capsys):
    asset = _write(tmp_path, _good_apng(3))
    with pytest.raises(SystemExit) as exc:
        main_args(["validate", str(asset), "--max-frames", "2"])
    assert exc.value.code == 2
    assert json.loads(capsys.readouterr().out)["animation_alpha"]["code"] == an.ANIMATION_FRAME_LIMIT_EXCEEDED
    with pytest.raises(SystemExit) as exc:
        main_args(["validate", str(asset), "--max-total-frame-pixels", str(3 * CANVAS)])
    assert exc.value.code == 0
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        main_args(["validate", str(asset), "--max-frames", "0"])
    assert exc.value.code == 2


def main_args(argv):
    import sys
    old = sys.argv
    sys.argv = ["transparency", *argv]
    try:
        main()
    finally:
        sys.argv = old
