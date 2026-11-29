"""Regression tests for the automated-review findings fixed in 2.0.0a11.

Each test names the PR and review comment it covers (see CHANGELOG.md, 2.0.0-alpha.11).
Every image is generated in-code; optional real-world ICC profiles are used only when the
system provides them.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import struct
import time
import tracemalloc
import zlib
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageCms, PngImagePlugin

from tests.test_animation import SCHEMA, _check, _cutout, main_args
from transparency_assurance import alpha_diff as ad
from transparency_assurance import edge_quality as eq
from transparency_assurance import metadata_policy as mp
from transparency_assurance.edge_quality import evaluate_edge_quality
from transparency_assurance.metadata_policy import describe_metadata, evaluate_metadata_policy
from transparency_assurance.png_source import describe_source_representation, scan_png_chunks
from transparency_assurance.repair import boundary_connected_flat_repair, icc_colour_space
from transparency_assurance.safe_image import (
    INPUT_TOO_LARGE,
    ImageLoadError,
    load_image_guarded,
    read_input_bounded,
)
from transparency_assurance.validator import inspect_asset, report_without_asset_bytes

ROOT = Path(__file__).resolve().parents[1]
GS_ICC = Path("/usr/share/color/icc/ghostscript")


# ---------------------------------------------------------------- helpers

def _png_chunk(ctype: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", zlib.crc32(ctype + payload) & 0xFFFFFFFF)


def _png(im: Image.Image | None = None, *, texts=(), icc: bytes | None = None) -> bytes:
    info = PngImagePlugin.PngInfo()
    for key, value in texts:
        info.add_text(key, value)
    kw: dict = {"pnginfo": info}
    if icc is not None:
        kw["icc_profile"] = icc
    buf = io.BytesIO()
    (im or _cutout()).save(buf, "PNG", **kw)
    return buf.getvalue()


def _with_xmp(xmp: bytes) -> bytes:
    data = _png()
    payload = b"XML:com.adobe.xmp\x00\x00\x00\x00\x00" + xmp
    return data[:33] + _png_chunk(b"iTXt", payload) + data[33:]


def _write(tmp_path: Path, data: bytes, name: str = "out.png") -> Path:
    p = tmp_path / name
    p.write_bytes(data)
    return p


def _check_full(instance: dict, schema: dict = SCHEMA) -> None:
    """Subset checker plus the top-level if/then/else used by the attestation schema."""
    _check(instance, schema)
    cond = schema.get("if")
    if cond is None:
        return
    matches = True
    try:
        _check(instance, cond)
    except AssertionError:
        matches = False
    branch = schema.get("then" if matches else "else")
    if branch:
        _check(instance, branch)


def _ring(subject, ring, alpha, width, size=96, lo=24, hi=72) -> Image.Image:
    arr = np.zeros((size, size, 4), np.uint8)
    arr[lo - width:hi + width, lo - width:hi + width] = (*ring, alpha)
    arr[lo:hi, lo:hi] = (*subject, 255)
    return Image.fromarray(arr, "RGBA")


# ======================================================== PR #9 metadata policy

@pytest.mark.parametrize("keyword,code", [
    ("GPSLatitude", "GPS_PRESENT"), ("Location", "LOCATION_PRESENT"), ("SerialNumber", "DEVICE_SERIAL_PRESENT"),
])
def test_pr9_sensitive_text_keyword_past_report_cap_still_fails(keyword, code):
    # PR #9 r4732046510: keywords past MAX_TEXT_KEYWORDS were not classified.
    texts = [(f"note{i:03d}", "x") for i in range(mp.MAX_TEXT_KEYWORDS)] + [(keyword, "secret")]
    inv = describe_metadata(_png(texts=texts))
    assert len(inv["text"]["keywords"]) == mp.MAX_TEXT_KEYWORDS  # report stays bounded
    assert keyword not in inv["text"]["keywords"]
    assert inv["text"]["count"] == mp.MAX_TEXT_KEYWORDS + 1
    assert mp.TEXT_KEYWORD_LIMIT in inv["parse_issues"]
    result = evaluate_metadata_policy(_png(texts=texts), "report")
    assert result.status == "FAIL" and code in result.failure_codes
    assert result.code == mp.SENSITIVE_METADATA_PRESENT


@pytest.mark.parametrize("xmp", [
    # attribute form, non-"exif" prefix bound to the EXIF namespace
    b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
    b'<rdf:Description xmlns:e="http://ns.adobe.com/exif/1.0/" e:GPSLatitude="31,57.0S"/></rdf:RDF></x:xmpmeta>',
    # element form with single-quoted declaration
    b"<x:xmpmeta xmlns:x='adobe:ns:meta/'><rdf:RDF xmlns:rdf='http://www.w3.org/1999/02/22-rdf-syntax-ns#'>"
    b"<rdf:Description xmlns:geo='http://ns.adobe.com/exif/1.0/'><geo:GPSLongitude>115,51.0E</geo:GPSLongitude>"
    b"</rdf:Description></rdf:RDF></x:xmpmeta>",
    # default namespace
    b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
    b'<rdf:Description><GPSLatitude xmlns="http://ns.adobe.com/exif/1.0/">31,57.0S</GPSLatitude>'
    b'</rdf:Description></rdf:RDF></x:xmpmeta>',
    # CIPA exifEX namespace under another prefix
    b'<rdf:Description xmlns:c="http://cipa.jp/exif/1.0/" c:GPSAltitude="12"/>',
])
def test_pr9_xmp_gps_detected_by_namespace_not_prefix(xmp):
    # PR #9 r4732046522: GPS under a non-"exif" prefix was not detected.
    data = _with_xmp(xmp)
    inv = describe_metadata(data)
    assert "gps" in inv["sensitive_categories"] and inv["xmp"]["gps_present"] is True
    result = evaluate_metadata_policy(data, "report")
    assert result.status == "FAIL" and "GPS_PRESENT" in result.failure_codes


def test_pr9_xmp_other_namespaces_resolved_by_uri():
    xmp = (b'<rdf:Description xmlns:p="http://ns.adobe.com/photoshop/1.0/" xmlns:a="http://ns.adobe.com/exif/1.0/aux/" '
           b'p:City="Perth" a:SerialNumber="123"/>')
    cats = describe_metadata(_with_xmp(xmp))["sensitive_categories"]
    assert "location" in cats and "device_serial" in cats


def test_pr9_xmp_same_local_name_in_unrelated_namespace_is_not_sensitive():
    xmp = (b'<rdf:Description xmlns:exif="urn:example:not-exif" xmlns:my="urn:example:mine" '
           b'exif:GPSLatitude="0" my:City="none"/>')
    inv = describe_metadata(_with_xmp(xmp))
    assert inv["xmp"]["present"] and inv["sensitive_categories"] == []
    assert evaluate_metadata_policy(_with_xmp(xmp), "report").status == "PASS"


def test_pr9_xmp_conventional_prefix_without_declaration_still_fails_closed():
    xmp = b'<rdf:Description exif:GPSLatitude="31,57.0S"/>'  # namespace declaration missing/truncated
    assert "gps" in describe_metadata(_with_xmp(xmp))["sensitive_categories"]


def test_pr9_preserve_with_non_image_source_is_unverified(tmp_path):
    # PR #9 r4732046518: arbitrary bytes as --metadata-source passed preserve.
    src = _write(tmp_path, b"this is not an image at all" * 10, "src.bin")
    result = evaluate_metadata_policy(_png(), "preserve", source=src)
    assert result.status == "UNVERIFIED" and result.code == mp.METADATA_SOURCE_UNUSABLE
    report = inspect_asset(_write(tmp_path, _png()), metadata_policy="preserve", metadata_source=src)
    assert report["gates"]["METADATA_POLICY"]["status"] == "UNVERIFIED"
    assert report["capability_state"] == "METADATA_POLICY_UNVERIFIED" and report["target_compliant"] is False
    _check_full(report)


def test_pr9_preserve_with_truncated_source_is_unverified(tmp_path):
    src_bytes = _png(texts=[("parameters", "x")])
    src = _write(tmp_path, src_bytes[: len(src_bytes) - 20], "src.png")  # IEND and more cut off
    result = evaluate_metadata_policy(_png(), "preserve", source=src)
    assert result.status != "PASS"
    assert result.code in (mp.METADATA_SOURCE_UNUSABLE, mp.METADATA_LOST)


def test_pr9_preserve_with_complete_source_still_passes(tmp_path):
    data = _png(texts=[("note", "x")])
    assert evaluate_metadata_policy(data, "preserve", source=_write(tmp_path, data, "src.png")).status == "PASS"


def test_pr9_unreadable_metadata_source_is_not_accessible(tmp_path, monkeypatch):
    src = _write(tmp_path, _png(), "src.png")

    def deny(*_a, **_k):
        raise PermissionError("denied")

    monkeypatch.setattr(mp, "read_input_bounded", deny)
    result = evaluate_metadata_policy(_png(), "preserve", source=src)
    assert result.status == "UNVERIFIED" and result.code == mp.METADATA_SOURCE_NOT_ACCESSIBLE


def _cmyk_icc_header_only() -> bytes:
    raw = bytearray(ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes())
    raw[16:20] = b"CMYK"
    return bytes(raw)


def _repair_src(im: Image.Image, icc: bytes, fmt: str = "PNG") -> bytes:
    buf = io.BytesIO()
    im.save(buf, fmt, icc_profile=icc)
    return buf.getvalue()


def test_pr9_repair_never_copies_non_rgb_icc_into_rgb_output(tmp_path):
    # PR #9 r4732046527: a CMYK profile was copied into the RGBA PNG.
    im = Image.new("CMYK", (32, 32), (0, 0, 0, 0))
    im.paste((0, 200, 200, 0), (8, 8, 24, 24))
    src = _write(tmp_path, _repair_src(im, _cmyk_icc_header_only(), "JPEG"), "src.jpg")
    out = tmp_path / "fixed.png"
    result = boundary_connected_flat_repair(src, out)
    assert result["icc_profile_preserved"] is False
    assert result["icc_action"] in ("converted_to_srgb", "dropped_incompatible")
    icc = Image.open(out).info.get("icc_profile")
    assert icc is None or icc_colour_space(icc) == b"RGB "


def test_pr9_repair_rgb_profile_on_grey_image_is_not_kept(tmp_path):
    im = Image.new("L", (32, 32), 255)
    im.paste(40, (8, 8, 24, 24))
    srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    src = _write(tmp_path, _repair_src(im, srgb), "src.png")
    result = boundary_connected_flat_repair(src, tmp_path / "fixed.png")
    assert result["icc_action"] == "dropped_incompatible" and result["icc_profile_preserved"] is False


def test_pr9_repair_rgb_profile_still_preserved(tmp_path):
    im = Image.new("RGBA", (32, 32), (255, 255, 255, 255))
    im.paste((200, 30, 30, 255), (8, 8, 24, 24))
    srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    out = tmp_path / "fixed.png"
    result = boundary_connected_flat_repair(_write(tmp_path, _repair_src(im, srgb), "src.png"), out)
    assert result["icc_action"] == "preserved" and Image.open(out).info["icc_profile"] == srgb


@pytest.mark.skipif(not (GS_ICC / "default_cmyk.icc").exists(), reason="no system CMYK ICC profile")
def test_pr9_repair_converts_real_cmyk_profile_to_srgb_deterministically(tmp_path):
    cmyk = (GS_ICC / "default_cmyk.icc").read_bytes()
    im = Image.new("CMYK", (32, 32), (0, 0, 0, 0))
    im.paste((0, 200, 200, 0), (8, 8, 24, 24))
    src = _write(tmp_path, _repair_src(im, cmyk, "JPEG"), "src.jpg")
    a, b = tmp_path / "a.png", tmp_path / "b.png"
    result = boundary_connected_flat_repair(src, a)
    boundary_connected_flat_repair(src, b)
    assert result["icc_action"] == "converted_to_srgb"
    assert icc_colour_space(Image.open(a).info["icc_profile"]) == b"RGB "
    assert a.read_bytes() == b.read_bytes()  # embedded sRGB profile has a fixed header date


@pytest.mark.skipif(not (GS_ICC / "sgray.icc").exists(), reason="no system grey ICC profile")
def test_pr9_repair_converts_grey_profile(tmp_path):
    im = Image.new("L", (32, 32), 255)
    im.paste(40, (8, 8, 24, 24))
    src = _write(tmp_path, _repair_src(im, (GS_ICC / "sgray.icc").read_bytes()), "src.png")
    out = tmp_path / "fixed.png"
    assert boundary_connected_flat_repair(src, out)["icc_action"] == "converted_to_srgb"
    assert icc_colour_space(Image.open(out).info["icc_profile"]) == b"RGB "


# ======================================================== PR #6 source read errors

def test_pr6_unreadable_edit_source_is_unverified_not_a_crash(tmp_path, monkeypatch):
    # PR #6 r4731427437: PermissionError/FileNotFoundError escaped inspect_asset.
    out = _write(tmp_path, _png())
    src = _write(tmp_path, _png(), "src.png")
    for exc in (PermissionError("denied"), FileNotFoundError("gone")):
        def boom(*_a, _exc=exc, **_k):
            raise _exc

        monkeypatch.setattr(ad, "read_input_bounded", boom)
        result = ad.compare_alpha_files(src, Image.open(out))
        assert result.status == "UNVERIFIED" and result.code == ad.SOURCE_NOT_ACCESSIBLE
        report = inspect_asset(out, edit_source=src)
        assert report["gates"]["EDIT_PRESERVE_ALPHA"]["status"] == "UNVERIFIED"
        assert report["target_compliant"] is False


# ======================================================== PR #5 bounded input

def test_pr5_trailing_data_beyond_input_budget_fails_closed_without_buffering(tmp_path):
    # PR #5 r4731218706: whole file was read before any limit applied.
    data = _png() + b"\x00" * 200_000
    path = _write(tmp_path, data)
    report = inspect_asset(path, max_input_bytes=100_000)
    assert report["gates"]["FILE_IDENTITY"]["status"] == "FAIL"
    assert report["load_failure_code"] == INPUT_TOO_LARGE
    assert report["capability_state"] == "FAILED_QA_REGENERATE" and report["target_compliant"] is False
    assert report["sha256"] == hashlib.sha256(data).hexdigest() and report["file_size_bytes"] == len(data)
    _check_full(report)


def test_pr5_read_input_bounded_rejects_before_reading(tmp_path, monkeypatch):
    path = _write(tmp_path, b"\x89PNG" + b"\x00" * 5000)
    with pytest.raises(ImageLoadError) as err:
        read_input_bounded(path, 1000)
    assert err.value.code == INPUT_TOO_LARGE
    assert read_input_bounded(path, 10_000) == path.read_bytes()
    with pytest.raises(ImageLoadError):
        load_image_guarded(path, max_input_bytes=1000)
    with pytest.raises(ImageLoadError):
        load_image_guarded(path.read_bytes(), max_input_bytes=1000)
    with pytest.raises(ValueError):
        read_input_bounded(path, 0)


def test_pr5_oversized_sources_are_refused(tmp_path):
    out = _write(tmp_path, _png())
    src = _write(tmp_path, _png() + b"\x00" * 50_000, "src.png")
    limit = len(_png()) + 10
    r = ad.compare_alpha_files(src, Image.open(out), max_input_bytes=limit)
    assert r.status == "UNVERIFIED" and r.metrics["source_load_failure_code"] == INPUT_TOO_LARGE
    m = evaluate_metadata_policy(out.read_bytes(), "preserve", source=src, max_input_bytes=limit)
    assert m.status == "UNVERIFIED" and m.code == mp.METADATA_SOURCE_NOT_ACCESSIBLE


def test_pr5_cli_max_input_bytes(tmp_path, capsys):
    path = _write(tmp_path, _png() + b"\x00" * 10_000)
    with pytest.raises(SystemExit) as exit_info:
        main_args(["attest", str(path), "--json", str(tmp_path / "a.json"), "--max-input-bytes", "5000"])
    assert exit_info.value.code == 2
    assert '"capability_state": "FAILED_QA_REGENERATE"' in capsys.readouterr().out


# ======================================================== PR #7 PNG source representation

def _apng_separate_default(frames: int = 1) -> bytes:
    default = Image.new("RGBA", (16, 16), (255, 0, 0, 255))
    anim = [Image.new("RGBA", (16, 16), (0, 0, 255, 0)) for _ in range(frames)]
    buf = io.BytesIO()
    default.save(buf, "PNG", save_all=True, append_images=anim, default_image=True)
    return buf.getvalue()


def test_pr7_apng_single_frame_with_separate_default_is_animated(tmp_path):
    # PR #7 r4731636120: acTL.num_frames == 1 + separate default image reported is_animated false.
    data = _apng_separate_default(1)
    anim = describe_source_representation(data)["animation"]
    assert anim["frame_count"] == 1 and anim["default_image_is_first_frame"] is False
    assert anim["is_animated"] is True and "separate default image" in anim["note"]
    report = inspect_asset(_write(tmp_path, data))
    assert report["gates"]["ANIMATION_ALPHA"]["metrics"]["frames_validated"] == 2
    assert report["source_representation"]["animation"]["validated_frames"] == 2


def test_pr7_single_image_png_with_one_frame_default_is_not_animated():
    im = _cutout()
    buf = io.BytesIO()
    im.save(buf, "PNG", save_all=True, append_images=[])
    anim = describe_source_representation(buf.getvalue())["animation"]
    assert anim["is_animated"] is False


def _with_color_type(data: bytes, color_type: int) -> bytes:
    ihdr = bytearray(data[16:29])
    ihdr[9] = color_type
    return data[:8] + _png_chunk(b"IHDR", bytes(ihdr)) + data[33:]


def test_pr7_unsupported_colour_type_normalised_for_schema(tmp_path):
    # PR #7 r4731636124: colour type 5 was echoed and broke the schema enum.
    data = _with_color_type(_png(), 5)
    rep = describe_source_representation(data)
    assert rep["color_type"] is None and "IHDR_INVALID" in rep["parse_issues"]
    report = inspect_asset(_write(tmp_path, data))
    assert report["capability_state"] == "FAILED_QA_REGENERATE"
    assert report["source_representation"]["color_type"] is None
    _check_full(report)


def test_pr7_many_distinct_chunk_types_summarised_in_linear_time():
    # PR #7 r4731636129: quadratic list-membership de-duplication.
    letters = "abcdefghijklmnopqrstuvwxyz"
    names = [f"{a}{b}X{c}".encode() for a in letters for b in letters for c in letters][:15000]
    data = _png()
    body = b"".join(_png_chunk(n, b"") for n in names)
    png = data[:33] + body + data[33:]
    start = time.perf_counter()
    rep = describe_source_representation(png)
    elapsed = time.perf_counter() - start
    types = rep["chunks"]["types"]
    assert len(types) == len(set(types)) == 15000 + len(set(c.type for c in scan_png_chunks(data).chunks))
    assert types[:2] == ["IHDR", names[0].decode()]
    assert elapsed < 5.0


def test_pr7_crc_check_does_not_copy_large_payloads():
    # PR #7 r4731636132: CRC input was built by slicing and concatenating the payload.
    data = _png()
    big = 16 * 1024 * 1024
    png = data[:33] + _png_chunk(b"zzZz", b"\x00" * big) + data[33:]
    tracemalloc.start()
    try:
        scan = scan_png_chunks(png)
        inv = describe_metadata(png)
        _cur, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert scan.complete and all(c.crc_ok for c in scan.chunks)
    assert inv["complete"] is True
    assert peak < big // 4, f"peak {peak} bytes for a {big}-byte chunk"


def test_pr7_crc_mismatch_still_detected():
    data = bytearray(_png())
    data[29] ^= 0xFF  # IHDR CRC byte
    scan = scan_png_chunks(bytes(data))
    assert "CRC_MISMATCH" in scan.issues


# ======================================================== PR #3 edge quality

@pytest.mark.parametrize("colour", [(255, 255, 255), (200, 200, 200), (235, 240, 245)])
def test_pr3_same_colour_antialiased_ring_is_not_a_halo(colour):
    # PR #3 r4686113300: absolute brightness on black forced halo_score to 0.55.
    result = evaluate_edge_quality(_ring(colour, colour, 128, 1))
    assert result.status == "PASS", result.metrics
    assert result.metrics["halo_score"] < 0.22


def test_pr3_white_matte_ring_on_coloured_subject_still_fails():
    result = evaluate_edge_quality(_ring((200, 30, 30), (255, 255, 255), 128, 1))
    assert result.status == "FAIL" and result.mode == "halo"


def test_pr3_multi_pixel_equal_alpha_spill_ring_fails():
    # PR #3 r4686113325: equal-alpha fringe neighbours were used as the inward reference.
    result = evaluate_edge_quality(_ring((0, 0, 255), (0, 255, 0), 180, 6, size=128, lo=14, hi=114))
    assert result.status == "FAIL" and result.mode == "chroma_spill", result.metrics
    assert result.metrics["spill_score"] >= 0.5


def test_pr3_subject_tinted_glow_still_passes():
    size, lo, hi = 128, 40, 88
    arr = np.zeros((size, size, 4), np.uint8)
    for d in range(12, 0, -1):
        arr[lo - d:hi + d, lo - d:hi + d] = (60, 120, 255, max(8, 250 - d * 20))
    arr[lo:hi, lo:hi] = (60, 120, 255, 255)
    result = evaluate_edge_quality(Image.fromarray(arr, "RGBA"))
    assert result.status == "PASS" and result.mode in ("glow", "clean"), result.metrics


def _brute_dilate(mask: np.ndarray, radius: int) -> np.ndarray:
    h, w = mask.shape
    out = mask.copy()
    ys, xs = np.where(mask)
    for dy in range(-radius, radius + 1):
        for dx in range(-radius, radius + 1):
            if dy * dy + dx * dx <= radius * radius:
                yy, xx = ys + dy, xs + dx
                keep = (yy >= 0) & (yy < h) & (xx >= 0) & (xx < w)
                out[yy[keep], xx[keep]] = True
    return out


@pytest.mark.parametrize("seed", range(6))
def test_pr3_boundary_dilation_is_exact(seed):
    # PR #3 r4686113336: dilation now expands only boundary pixels; must equal brute force.
    rng = np.random.default_rng(seed)
    mask = rng.random((40, 50)) < (0.05 + 0.15 * seed)
    if seed % 2:
        mask[5:30, 8:40] = True
    for radius in (0, 1, 2, 3, 5, 8):
        assert np.array_equal(eq._dilate(mask, radius), _brute_dilate(mask, radius)), radius
        assert np.array_equal(eq._erode(mask, radius), ~_brute_dilate(~mask, radius)), radius


def test_pr3_large_soft_edge_is_bounded_cost():
    size, lo, hi = 1536, 24, 1512
    arr = np.zeros((size, size, 4), np.uint8)
    for d in range(20, 0, -1):
        arr[lo - d:hi + d, lo - d:hi + d] = (30, 60, 200, max(1, 255 - 12 * d))
    arr[lo:hi, lo:hi] = (30, 60, 200, 255)
    start = time.perf_counter()
    result = evaluate_edge_quality(Image.fromarray(arr, "RGBA"))
    assert time.perf_counter() - start < 60.0  # previously minutes at this size
    assert result.metrics["falloff_px"] == 16


# ======================================================== PR #3 schema

def test_pr3_unavailable_report_satisfies_schema():
    # PR #3 r4686113314: unavailable reports omit sha256/file_size_bytes and may have null source_path.
    for visual in (False, True):
        report = report_without_asset_bytes(visual_only=visual, edit_preserve_alpha=True)
        assert "sha256" not in report and report["source_path"] is None
        _check_full(report)


def test_pr3_inspected_reports_still_require_byte_fields(tmp_path):
    report = inspect_asset(_write(tmp_path, _png()))
    _check_full(report)
    stripped = {k: v for k, v in report.items() if k not in ("sha256", "file_size_bytes")}
    with pytest.raises(AssertionError):
        _check_full(stripped)
    with pytest.raises(AssertionError):
        _check_full({**report, "source_path": None})
    missing = inspect_asset(tmp_path / "nope.png")
    _check_full(missing)
    with pytest.raises(AssertionError):
        _check_full({**report_without_asset_bytes(), "target_compliant": True})


# ======================================================== PR #10 reproducible build

def _load_build_script():
    spec = importlib.util.spec_from_file_location("reproducible_build", ROOT / "scripts" / "reproducible_build.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_pr10_stale_artefacts_removed_from_outdir(tmp_path, monkeypatch, capsys):
    # PR #10 r4732259374: old wheels/sdists stayed beside the new verified set.
    rb = _load_build_script()
    out = tmp_path / "dist"
    out.mkdir()
    for name in ("old-1.0-py3-none-any.whl", "old-1.0.tar.gz", "SHA256SUMS"):
        (out / name).write_text("stale")
    (out / "notes.txt").write_text("keep me")

    def fake_build(out_dir: Path, epoch: int):
        out_dir.mkdir(parents=True)
        files = [out_dir / "new-2.0-py3-none-any.whl", out_dir / "new-2.0.tar.gz"]
        for f in files:
            f.write_bytes(b"artefact " + f.name.encode())
        return sorted(files)

    monkeypatch.setattr(rb, "build_once", fake_build)
    assert rb.main(["--outdir", str(out), "--source-date-epoch", "1700000000"]) == 0
    names = sorted(p.name for p in out.iterdir())
    assert names == ["SHA256SUMS", "new-2.0-py3-none-any.whl", "new-2.0.tar.gz", "notes.txt"]
    sums = (out / "SHA256SUMS").read_text()
    assert "old-1.0" not in sums and sums.count("\n") == 2
    assert "removed stale artefact: old-1.0.tar.gz" in capsys.readouterr().err
