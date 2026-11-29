"""Corrupt/truncated input and decompression-bomb guard tests.

All inputs are generated in-code; no binary fixtures are committed. "Bomb" inputs are tiny
files whose headers *declare* huge dimensions, so the guard must reject them before any
pixel buffer is allocated.
"""

from __future__ import annotations

import io
import json
import struct
import zlib
from pathlib import Path

import pytest
from PIL import Image, ImageFile

from transparency_assurance.cli import main
from transparency_assurance.repair import boundary_connected_flat_repair
from transparency_assurance.safe_image import (
    CORRUPT_IMAGE,
    DECOMPRESSION_BOMB,
    DEFAULT_MAX_PIXELS,
    EMPTY_FILE,
    FAILURE_CODES,
    TRUNCATED_IMAGE,
    UNIDENTIFIED_IMAGE,
    ImageLoadError,
    load_image_guarded,
)
from transparency_assurance.validator import inspect_asset

PNG_SIG = b"\x89PNG\r\n\x1a\n"


def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)


def _ihdr(width: int, height: int, color_type: int = 6) -> bytes:
    return _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0))


def _png_declaring(width: int, height: int) -> bytes:
    """Structurally valid PNG header claiming width x height, with almost no pixel data."""
    return PNG_SIG + _ihdr(width, height) + _chunk(b"IDAT", zlib.compress(b"")) + _chunk(b"IEND", b"")


def _encode(im: Image.Image, fmt: str, **kwargs) -> bytes:
    buf = io.BytesIO()
    im.save(buf, fmt, **kwargs)
    return buf.getvalue()


def _cutout_png(size: int = 48) -> bytes:
    im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    for y in range(size // 4, 3 * size // 4):
        for x in range(size // 4, 3 * size // 4):
            im.putpixel((x, y), (30, 120, 220, 255))
    return _encode(im, "PNG")


def _jpeg() -> bytes:
    return _encode(Image.new("RGB", (64, 64), (200, 40, 40)), "JPEG", quality=90)


def _assert_fail_closed(report: dict, code: str | None = None) -> None:
    gate = report["gates"]["FILE_IDENTITY"]
    assert gate["status"] == "FAIL"
    assert report["capability_state"] == "FAILED_QA_REGENERATE"
    assert report["target_compliant"] is False
    assert report["load_failure_code"] in FAILURE_CODES
    assert gate["metrics"]["failure_code"] == report["load_failure_code"]
    # A failed decode must not produce downstream gates that could read as a pass.
    assert set(report["gates"]) == {"FILE_IDENTITY"}
    assert "alpha" not in report
    if code is not None:
        assert report["load_failure_code"] == code


# --------------------------------------------------------------------------- negatives


NON_IMAGE_INPUTS = {
    "plain_text": (b"hello, this is not an image", UNIDENTIFIED_IMAGE),
    "html_error_page": (b"<!doctype html><html><body>403 Forbidden</body></html>", UNIDENTIFIED_IMAGE),
    "json_payload": (json.dumps({"error": "rate limited"}).encode(), UNIDENTIFIED_IMAGE),
    "signature_then_garbage": (PNG_SIG + b"not-a-real-image", None),
    "signature_only": (PNG_SIG, None),
    "pseudo_random_bytes": (bytes((i * 131 + 7) % 256 for i in range(4096)), UNIDENTIFIED_IMAGE),
}


@pytest.mark.parametrize("name", sorted(NON_IMAGE_INPUTS))
def test_non_image_bytes_fail_closed(tmp_path: Path, name: str):
    data, code = NON_IMAGE_INPUTS[name]
    p = tmp_path / f"{name}.png"
    p.write_bytes(data)
    report = inspect_asset(p, "repo-generic")
    _assert_fail_closed(report, code)
    assert report["sha256"] and report["file_size_bytes"] == len(data)


def test_zero_byte_file_is_empty_file(tmp_path: Path):
    p = tmp_path / "empty.png"
    p.write_bytes(b"")
    report = inspect_asset(p, "repo-generic")
    _assert_fail_closed(report, EMPTY_FILE)


@pytest.mark.parametrize("fraction", [0.1, 0.25, 0.5, 0.75, 0.9])
def test_png_truncated_at_any_point_fails_closed(tmp_path: Path, fraction: float):
    data = _cutout_png()
    p = tmp_path / "cut.png"
    p.write_bytes(data[: int(len(data) * fraction)])
    _assert_fail_closed(inspect_asset(p, "repo-generic"))


def test_png_missing_iend_fails_closed(tmp_path: Path):
    p = tmp_path / "no-iend.png"
    p.write_bytes(_cutout_png()[:-12])
    _assert_fail_closed(inspect_asset(p, "repo-generic"))


def test_png_with_flipped_byte_fails_crc(tmp_path: Path):
    data = bytearray(_cutout_png())
    data[len(data) // 2] ^= 0xFF
    p = tmp_path / "bitflip.png"
    p.write_bytes(bytes(data))
    _assert_fail_closed(inspect_asset(p, "repo-generic"))


def test_valid_crc_but_corrupt_pixel_stream_is_corrupt_not_crash(tmp_path: Path):
    # Chunk CRCs are correct, so Image.verify() passes; only a full decode notices.
    data = PNG_SIG + _ihdr(32, 32) + _chunk(b"IDAT", b"definitely-not-zlib") + _chunk(b"IEND", b"")
    p = tmp_path / "bad-idat.png"
    p.write_bytes(data)
    _assert_fail_closed(inspect_asset(p, "repo-generic"), CORRUPT_IMAGE)


def test_valid_crc_but_short_pixel_stream_is_truncated_not_partial_pass(tmp_path: Path):
    data = PNG_SIG + _ihdr(32, 32) + _chunk(b"IDAT", zlib.compress(b"\x00" * 50)) + _chunk(b"IEND", b"")
    p = tmp_path / "short-idat.png"
    p.write_bytes(data)
    _assert_fail_closed(inspect_asset(p, "repo-generic"), TRUNCATED_IMAGE)


def test_truncated_jpeg_fails_closed_instead_of_crashing(tmp_path: Path):
    p = tmp_path / "cut.jpg"
    p.write_bytes(_jpeg()[:-50])
    _assert_fail_closed(inspect_asset(p, "repo-generic"), TRUNCATED_IMAGE)


def test_load_truncated_images_global_cannot_force_a_false_pass(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(ImageFile, "LOAD_TRUNCATED_IMAGES", True)
    data = PNG_SIG + _ihdr(32, 32) + _chunk(b"IDAT", zlib.compress(b"\x00" * 50)) + _chunk(b"IEND", b"")
    p = tmp_path / "short-idat.png"
    p.write_bytes(data)
    _assert_fail_closed(inspect_asset(p, "repo-generic"), TRUNCATED_IMAGE)
    assert ImageFile.LOAD_TRUNCATED_IMAGES is True  # caller's setting restored


def test_corrupt_failure_report_is_deterministic(tmp_path: Path):
    p = tmp_path / "bad.png"
    p.write_bytes(PNG_SIG + _ihdr(32, 32) + _chunk(b"IDAT", b"junk") + _chunk(b"IEND", b""))
    assert inspect_asset(p, "repo-generic") == inspect_asset(p, "repo-generic")


# ------------------------------------------------------------- decompression-bomb guard


def test_declared_huge_dimensions_are_rejected_before_decode(tmp_path: Path):
    data = _png_declaring(100_000, 100_000)
    assert len(data) < 100  # tiny file, 10 gigapixel claim
    p = tmp_path / "bomb.png"
    p.write_bytes(data)
    report = inspect_asset(p, "repo-generic")
    _assert_fail_closed(report, DECOMPRESSION_BOMB)
    assert "Unsafe image dimensions" in report["gates"]["FILE_IDENTITY"]["reason"]


def test_bomb_between_pillow_warning_and_error_thresholds_fails(tmp_path: Path):
    # 1x < pixels <= 2x the limit only triggers a Pillow *warning*; the guard must still fail.
    p = tmp_path / "warn-zone.png"
    p.write_bytes(_png_declaring(150, 100))  # 15_000 px vs limit 10_000
    report = inspect_asset(p, "repo-generic", max_pixels=10_000)
    _assert_fail_closed(report, DECOMPRESSION_BOMB)
    metrics = report["gates"]["FILE_IDENTITY"]["metrics"]
    assert metrics["max_pixels"] == 10_000
    assert metrics["pixels"] == 15_000


def test_max_pixels_boundary_is_inclusive():
    data = _encode(Image.new("RGBA", (8, 8), (0, 0, 0, 0)), "PNG")
    assert load_image_guarded(data, max_pixels=64).pixels == 64
    with pytest.raises(ImageLoadError) as exc:
        load_image_guarded(data, max_pixels=63)
    assert exc.value.code == DECOMPRESSION_BOMB
    assert (exc.value.width, exc.value.height, exc.value.max_pixels) == (8, 8, 63)


def test_real_image_over_configured_limit_fails_closed(tmp_path: Path):
    p = tmp_path / "real.png"
    p.write_bytes(_cutout_png(64))
    _assert_fail_closed(inspect_asset(p, "repo-generic", max_pixels=16), DECOMPRESSION_BOMB)
    assert inspect_asset(p, "repo-generic", max_pixels=64 * 64)["gates"]["FILE_IDENTITY"]["status"] == "PASS"


def test_guard_restores_pillow_globals_after_success_and_failure():
    before = Image.MAX_IMAGE_PIXELS
    load_image_guarded(_cutout_png(), max_pixels=10_000)
    with pytest.raises(ImageLoadError):
        load_image_guarded(_png_declaring(1000, 1000), max_pixels=10)
    with pytest.raises(ImageLoadError):
        load_image_guarded(b"junk")
    assert Image.MAX_IMAGE_PIXELS == before


def test_guard_ignores_a_caller_disabling_pillows_limit(monkeypatch):
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", None)
    with pytest.raises(ImageLoadError) as exc:
        load_image_guarded(_png_declaring(20_000, 20_000))
    assert exc.value.code == DECOMPRESSION_BOMB
    assert exc.value.max_pixels == DEFAULT_MAX_PIXELS
    assert Image.MAX_IMAGE_PIXELS is None


@pytest.mark.parametrize("bad", [0, -1, True, 1.5, "100"])
def test_invalid_max_pixels_is_rejected(bad):
    with pytest.raises(ValueError):
        load_image_guarded(_cutout_png(), max_pixels=bad)


# --------------------------------------------------------------------------- positives


POSITIVE_INPUTS = {
    "png_rgba": lambda: _cutout_png(),
    "png_palette_trns": lambda: _encode(Image.new("P", (16, 16), 0), "PNG", transparency=0),
    "png_la": lambda: _encode(Image.new("LA", (16, 16), (128, 64)), "PNG"),
    "png_16bit_grey": lambda: _encode(Image.new("I;16", (16, 16), 4000), "PNG"),
    "jpeg_rgb": _jpeg,
    "gif_transparent": lambda: _encode(Image.new("P", (16, 16), 1), "GIF", transparency=1),
    "webp_rgba": lambda: _encode(Image.new("RGBA", (16, 16), (1, 2, 3, 128)), "WEBP", lossless=True),
}


@pytest.mark.parametrize("name", sorted(POSITIVE_INPUTS))
def test_valid_images_load_fully(name: str):
    loaded = load_image_guarded(POSITIVE_INPUTS[name]())
    assert loaded.width > 0 and loaded.height > 0
    assert loaded.pixels == loaded.width * loaded.height
    loaded.image.convert("RGBA").getpixel((0, 0))  # pixel data is accessible


def test_valid_png_passes_file_identity_with_guard_metrics(tmp_path: Path):
    p = tmp_path / "ok.png"
    p.write_bytes(_cutout_png())
    report = inspect_asset(p, "repo-generic")
    gate = report["gates"]["FILE_IDENTITY"]
    assert gate["status"] == "PASS"
    assert gate["metrics"] == {"pixels": 48 * 48, "max_pixels": DEFAULT_MAX_PIXELS}
    assert "load_failure_code" not in report
    assert report["target_compliant"] is True


def test_load_from_path_and_bytes_agree(tmp_path: Path):
    data = _cutout_png()
    p = tmp_path / "ok.png"
    p.write_bytes(data)
    a = load_image_guarded(p).image.convert("RGBA").tobytes()
    b = load_image_guarded(data).image.convert("RGBA").tobytes()
    assert a == b


# ------------------------------------------------------------------ repair + CLI paths


def test_repair_refuses_corrupt_source_and_writes_nothing(tmp_path: Path):
    src = tmp_path / "cut.png"
    data = _cutout_png()
    src.write_bytes(data[: len(data) // 2])
    out = tmp_path / "out.png"
    with pytest.raises(ImageLoadError):
        boundary_connected_flat_repair(src, out)
    assert not out.exists()


def test_repair_refuses_bomb_source(tmp_path: Path):
    src = tmp_path / "bomb.png"
    src.write_bytes(_png_declaring(50_000, 50_000))
    out = tmp_path / "out.png"
    with pytest.raises(ImageLoadError) as exc:
        boundary_connected_flat_repair(src, out)
    assert exc.value.code == DECOMPRESSION_BOMB
    assert not out.exists()


def _run_cli(monkeypatch, argv: list[str]) -> int:
    monkeypatch.setattr("sys.argv", ["transparency", *argv])
    with pytest.raises(SystemExit) as exc:
        main()
    return exc.value.code


def test_cli_validate_max_pixels_fails_closed(tmp_path: Path, monkeypatch, capsys):
    p = tmp_path / "ok.png"
    p.write_bytes(_cutout_png(64))
    assert _run_cli(monkeypatch, ["validate", str(p), "--max-pixels", "16"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["load_failure_code"] == DECOMPRESSION_BOMB
    assert report["target_compliant"] is False


@pytest.mark.parametrize("command", ["contact-sheet", "repair"])
def test_cli_image_commands_report_load_failure(tmp_path: Path, monkeypatch, capsys, command: str):
    src = tmp_path / "cut.png"
    data = _cutout_png()
    src.write_bytes(data[: len(data) // 2])
    out = tmp_path / "out.png"
    assert _run_cli(monkeypatch, [command, str(src), "--output", str(out)]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"] == "IMAGE_LOAD_FAILED"
    assert payload["failure_code"] in FAILURE_CODES
    assert not out.exists()


def test_cli_rejects_non_positive_max_pixels(tmp_path: Path, monkeypatch):
    p = tmp_path / "ok.png"
    p.write_bytes(_cutout_png())
    assert _run_cli(monkeypatch, ["validate", str(p), "--max-pixels", "0"]) == 2
