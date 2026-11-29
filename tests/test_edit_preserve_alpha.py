"""EDIT_PRESERVE_ALPHA before/after alpha-diff validation.

All images are generated in-code; no binary fixtures.
"""

from __future__ import annotations

import io
import json
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw

from transparency_assurance import alpha_diff as ad
from transparency_assurance.alpha_diff import AlphaDiffThresholds, compare_alpha_files, compare_alpha_images
from transparency_assurance.cli import main
from transparency_assurance.validator import EDIT_PRESERVE_ALPHA_UNVERIFIED, inspect_asset, report_without_asset_bytes

SCHEMA = Path(__file__).resolve().parents[1] / "schemas" / "qa-attestation.schema.json"


def _source() -> Image.Image:
    """128x128 cutout: opaque disc, soft 1px ring, transparent background."""
    im = Image.new("RGBA", (128, 128), (0, 0, 0, 0))
    draw = ImageDraw.Draw(im)
    draw.ellipse((22, 22, 106, 106), fill=(200, 30, 30, 128))
    draw.ellipse((24, 24, 104, 104), fill=(200, 30, 30, 255))
    return im


def _recolour(im: Image.Image) -> Image.Image:
    """An alpha-preserving edit: new RGB (red -> blue), identical alpha."""
    arr = np.asarray(im).copy()
    arr[:, :, :3] = np.roll(arr[:, :, :3], 2, axis=2)
    return Image.fromarray(arr, "RGBA")


def _with_alpha(im: Image.Image, fn) -> Image.Image:
    arr = np.asarray(im).copy()
    arr[:, :, 3] = fn(arr[:, :, 3].astype(np.int16)).clip(0, 255).astype(np.uint8)
    return Image.fromarray(arr, "RGBA")


def _save(im: Image.Image, path: Path) -> Path:
    im.save(path, "PNG")
    return path


# ---------------------------------------------------------------- pure comparison

def test_identical_alpha_passes_with_exact_metrics():
    src = _source()
    r = compare_alpha_images(src, _recolour(src))
    assert r.status == "PASS" and r.code == ad.ALPHA_PRESERVED and r.failure_codes == []
    assert r.metrics["max_abs_delta"] == 0
    assert r.metrics["changed_pixels"] == 0
    assert r.metrics["opaque_mask_iou"] == 1.0
    assert r.metrics["source_alpha_sha256"] == r.metrics["output_alpha_sha256"]
    assert r.reason == "Alpha identical to source"


def test_rounding_noise_within_tolerance_passes():
    src = _source()
    # +/-1 on every partially transparent pixel: below change_tolerance (2) and max delta (8).
    out = _with_alpha(_recolour(src), lambda a: np.where((a > 0) & (a < 255), a + 1, a))
    r = compare_alpha_images(src, out)
    assert r.status == "PASS" and r.code == ad.ALPHA_PRESERVED
    assert r.metrics["max_abs_delta"] == 1
    assert r.metrics["changed_pixels"] == 0
    assert r.reason == "Alpha within EDIT_PRESERVE_ALPHA tolerances"


def test_fully_opaque_source_and_opaque_rgb_output_passes():
    src = Image.new("RGB", (32, 32), "white")
    out = Image.new("RGB", (32, 32), "black")
    r = compare_alpha_images(src, out)
    assert r.status == "PASS"
    assert r.metrics["source_has_alpha_representation"] is False
    assert r.metrics["output_has_alpha_representation"] is False


def test_palette_trns_output_with_same_alpha_passes():
    src = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
    ImageDraw.Draw(src).rectangle((4, 4, 11, 11), fill=(200, 10, 10, 255))
    pal = src.convert("P")  # palette with tRNS transparency
    buf = io.BytesIO()
    pal.save(buf, "PNG")
    reloaded = Image.open(io.BytesIO(buf.getvalue()))
    reloaded.load()
    assert reloaded.mode == "P"
    r = compare_alpha_images(src, reloaded)
    assert r.status == "PASS", r.reason
    assert r.metrics["output_has_alpha_representation"] is True


def test_dimension_mismatch_fails():
    src = _source()
    r = compare_alpha_images(src, src.resize((64, 64)))
    assert r.status == "FAIL" and r.code == ad.DIMENSION_MISMATCH
    assert r.failure_codes == [ad.DIMENSION_MISMATCH]
    assert r.metrics["source_size"] == [128, 128] and r.metrics["output_size"] == [64, 64]


def test_transposed_dimensions_fail():
    src = Image.new("RGBA", (40, 20), (0, 0, 0, 0))
    r = compare_alpha_images(src, Image.new("RGBA", (20, 40), (0, 0, 0, 0)))
    assert r.code == ad.DIMENSION_MISMATCH


def test_alpha_flattened_to_rgb_is_alpha_lost():
    src = _source()
    out = src.convert("RGB")  # alpha channel dropped entirely
    r = compare_alpha_images(src, out)
    assert r.status == "FAIL" and r.code == ad.ALPHA_LOST
    assert r.metrics["output_has_alpha_representation"] is False
    assert r.metrics["output_non_opaque_pixels"] == 0
    assert "no alpha channel" in r.reason


def test_rgba_but_fully_opaque_is_alpha_lost():
    src = _source()
    out = _with_alpha(src, lambda a: np.full_like(a, 255))
    r = compare_alpha_images(src, out)
    assert r.code == ad.ALPHA_LOST
    assert r.metrics["output_has_alpha_representation"] is True
    # Losing alpha also blows every other threshold; all are reported.
    assert set(r.failure_codes) >= {ad.ALPHA_LOST, ad.ALPHA_MAX_DELTA_EXCEEDED, ad.ALPHA_CHANGED_FRACTION_EXCEEDED, ad.ALPHA_MASK_IOU_BELOW_MIN}


def test_single_pixel_large_delta_fails_max_delta_only():
    src = _source()
    out = src.copy()
    out.putpixel((64, 64), (200, 30, 30, 200))  # one opaque pixel -> 200
    r = compare_alpha_images(src, out)
    assert r.status == "FAIL"
    assert r.failure_codes == [ad.ALPHA_MAX_DELTA_EXCEEDED]
    assert r.metrics["max_abs_delta"] == 55
    assert r.metrics["changed_pixels"] == 1


def test_many_small_changes_fail_changed_fraction_only():
    src = _source()
    # Shift every partial pixel by 5: under max delta 8, over change tolerance 2.
    out = _with_alpha(src, lambda a: np.where((a > 0) & (a < 255), a + 5, a))
    r = compare_alpha_images(src, out)
    assert r.failure_codes == [ad.ALPHA_CHANGED_FRACTION_EXCEEDED]
    assert r.metrics["max_abs_delta"] == 5
    assert r.metrics["changed_fraction"] > AlphaDiffThresholds().max_changed_fraction


def test_shifted_mask_fails_iou():
    src = _source()
    out = Image.fromarray(np.roll(np.asarray(src), 6, axis=1), "RGBA")
    r = compare_alpha_images(src, out)
    assert ad.ALPHA_MASK_IOU_BELOW_MIN in r.failure_codes
    assert r.metrics["opaque_mask_iou"] < 0.995


def test_iou_only_failure_with_loose_delta_thresholds():
    src = _source()
    out = Image.fromarray(np.roll(np.asarray(src), 6, axis=1), "RGBA")
    loose = AlphaDiffThresholds(max_abs_delta=255, max_changed_fraction=1.0, min_mask_iou=0.95)
    r = compare_alpha_images(src, out, loose)
    assert r.failure_codes == [ad.ALPHA_MASK_IOU_BELOW_MIN]


def test_thresholds_are_configurable_to_accept_change():
    src = _source()
    out = _with_alpha(src, lambda a: np.where((a > 0) & (a < 255), a + 5, a))
    loose = AlphaDiffThresholds(max_changed_fraction=0.2)
    assert compare_alpha_images(src, out, loose).status == "PASS"


def test_introducing_transparency_into_opaque_source_fails():
    src = Image.new("RGB", (64, 64), "white")
    out = Image.new("RGBA", (64, 64), (255, 255, 255, 255))
    ImageDraw.Draw(out).rectangle((0, 0, 63, 15), fill=(0, 0, 0, 0))
    r = compare_alpha_images(src, out)
    assert r.status == "FAIL"
    assert ad.ALPHA_LOST not in r.failure_codes
    assert ad.ALPHA_CHANGED_FRACTION_EXCEEDED in r.failure_codes


def test_comparison_is_deterministic():
    src = _source()
    out = Image.fromarray(np.roll(np.asarray(src), 3, axis=0), "RGBA")
    assert compare_alpha_images(src, out).as_dict() == compare_alpha_images(src, out).as_dict()


def test_both_fully_transparent_iou_is_one():
    blank = Image.new("RGBA", (8, 8), (0, 0, 0, 0))
    r = compare_alpha_images(blank, blank.copy())
    assert r.status == "PASS" and r.metrics["opaque_mask_iou"] == 1.0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_abs_delta": -1},
        {"max_abs_delta": 256},
        {"change_tolerance": 1.5},
        {"mask_threshold": 0},
        {"max_changed_fraction": 1.5},
        {"min_mask_iou": -0.1},
        {"max_abs_delta": True},
    ],
)
def test_invalid_thresholds_rejected(kwargs):
    with pytest.raises(ValueError):
        AlphaDiffThresholds(**kwargs)


# ---------------------------------------------------------------- source loading

def test_no_source_is_unverified_not_pass():
    r = compare_alpha_files(None, _source())
    assert r.status == "UNVERIFIED" and r.code == ad.SOURCE_NOT_PROVIDED


def test_missing_source_is_unverified(tmp_path: Path):
    r = compare_alpha_files(tmp_path / "nope.png", _source())
    assert r.status == "UNVERIFIED" and r.code == ad.SOURCE_NOT_ACCESSIBLE


def test_corrupt_source_uses_guarded_loader(tmp_path: Path):
    p = tmp_path / "src.png"
    _save(_source(), p)
    p.write_bytes(p.read_bytes()[:60])
    r = compare_alpha_files(p, _source())
    assert r.status == "UNVERIFIED" and r.code == ad.SOURCE_LOAD_FAILED
    assert r.metrics["source_load_failure_code"] in {"TRUNCATED_IMAGE", "CORRUPT_IMAGE"}
    assert len(r.metrics["source_sha256"]) == 64


def test_oversized_source_hits_bomb_guard(tmp_path: Path):
    p = _save(_source(), tmp_path / "src.png")
    r = compare_alpha_files(p, _source(), max_pixels=128 * 128 - 1)
    assert r.code == ad.SOURCE_LOAD_FAILED
    assert r.metrics["source_load_failure_code"] == "DECOMPRESSION_BOMB"


def test_unverified_rejects_fail_codes():
    with pytest.raises(ValueError):
        ad.unverified(ad.ALPHA_LOST, "nope")


# ---------------------------------------------------------------- validator integration

def test_inspect_asset_passes_alpha_preserving_edit(tmp_path: Path):
    src = _save(_source(), tmp_path / "src.png")
    out = _save(_recolour(_source()), tmp_path / "out.png")
    report = inspect_asset(out, "repo-generic", edit_source=src)
    gate = report["gates"]["EDIT_PRESERVE_ALPHA"]
    assert gate["status"] == "PASS"
    assert gate["metrics"]["alpha_diff_code"] == ad.ALPHA_PRESERVED
    assert gate["metrics"]["max_abs_delta"] == 0
    assert report["edit_alpha_diff"]["code"] == ad.ALPHA_PRESERVED
    assert report["target_compliant"] is True
    assert report["capability_state"] == "VERIFIED_TARGET_COMPLIANT"


def test_inspect_asset_fails_alpha_lost_edit(tmp_path: Path):
    src = _save(_source(), tmp_path / "src.png")
    # Output keeps an alpha channel and meaningful transparency elsewhere is NOT enough:
    # here the edit flattened alpha but kept RGBA mode.
    flattened = _with_alpha(_source(), lambda a: np.full_like(a, 255))
    out = _save(flattened, tmp_path / "out.png")
    report = inspect_asset(out, "repo-generic", edit_source=src)
    gate = report["gates"]["EDIT_PRESERVE_ALPHA"]
    assert gate["status"] == "FAIL"
    assert gate["metrics"]["alpha_diff_code"] == ad.ALPHA_LOST
    assert report["target_compliant"] is False
    assert not report["capability_state"].startswith("VERIFIED")


def test_edit_failure_alone_blocks_compliance(tmp_path: Path):
    """Every other gate passes; only the alpha diff fails."""
    src = _save(_source(), tmp_path / "src.png")
    out_im = Image.fromarray(np.roll(np.asarray(_source()), 6, axis=1), "RGBA")
    out = _save(out_im, tmp_path / "out.png")
    plain = inspect_asset(out, "repo-generic")
    assert plain["target_compliant"] is True
    report = inspect_asset(out, "repo-generic", edit_source=src)
    assert report["gates"]["EDIT_PRESERVE_ALPHA"]["status"] == "FAIL"
    assert report["target_compliant"] is False
    assert report["capability_state"] == "FAILED_QA_REPAIRABLE"


def test_inspect_asset_dimension_mismatch(tmp_path: Path):
    src = _save(_source(), tmp_path / "src.png")
    out = _save(_source().resize((96, 96)), tmp_path / "out.png")
    report = inspect_asset(out, "repo-generic", edit_source=src)
    assert report["gates"]["EDIT_PRESERVE_ALPHA"]["metrics"]["alpha_diff_code"] == ad.DIMENSION_MISMATCH
    assert report["target_compliant"] is False


def test_requested_without_source_is_honest_capability_state(tmp_path: Path):
    out = _save(_recolour(_source()), tmp_path / "out.png")
    report = inspect_asset(out, "repo-generic", edit_preserve_alpha=True)
    gate = report["gates"]["EDIT_PRESERVE_ALPHA"]
    assert gate["status"] == "UNVERIFIED"
    assert gate["metrics"]["alpha_diff_code"] == ad.SOURCE_NOT_PROVIDED
    assert report["target_compliant"] is False
    assert report["capability_state"] == EDIT_PRESERVE_ALPHA_UNVERIFIED
    assert not report["capability_state"].startswith("VERIFIED")
    assert any("no pre-edit source" in w for w in report["warnings"])


def test_corrupt_source_in_validator_is_unverified(tmp_path: Path):
    src = tmp_path / "src.png"
    src.write_bytes(b"not an image")
    out = _save(_recolour(_source()), tmp_path / "out.png")
    report = inspect_asset(out, "repo-generic", edit_source=src)
    assert report["gates"]["EDIT_PRESERVE_ALPHA"]["metrics"]["source_load_failure_code"] == "UNIDENTIFIED_IMAGE"
    assert report["capability_state"] == EDIT_PRESERVE_ALPHA_UNVERIFIED
    assert report["target_compliant"] is False


def test_other_failures_take_precedence_over_unverified_edit(tmp_path: Path):
    out = tmp_path / "opaque.png"
    Image.new("RGB", (64, 64), "white").save(out)
    report = inspect_asset(out, "repo-generic", edit_preserve_alpha=True)
    assert report["capability_state"] == "FAILED_QA_REPAIRABLE"


def test_edit_gate_absent_unless_requested(tmp_path: Path):
    out = _save(_source(), tmp_path / "out.png")
    report = inspect_asset(out, "repo-generic")
    assert "EDIT_PRESERVE_ALPHA" not in report["gates"]
    assert "edit_alpha_diff" not in report


def test_unreadable_output_marks_edit_gate_unverified(tmp_path: Path):
    src = _save(_source(), tmp_path / "src.png")
    missing = inspect_asset(tmp_path / "missing.png", "repo-generic", edit_source=src)
    assert missing["gates"]["EDIT_PRESERVE_ALPHA"]["status"] == "UNVERIFIED"
    bad = tmp_path / "bad.png"
    bad.write_bytes(b"\x89PNG\r\n\x1a\n")
    corrupt = inspect_asset(bad, "repo-generic", edit_source=src)
    assert corrupt["gates"]["EDIT_PRESERVE_ALPHA"]["status"] == "UNVERIFIED"
    assert corrupt["capability_state"] == "FAILED_QA_REGENERATE"


def test_report_without_bytes_can_include_edit_gate():
    report = report_without_asset_bytes(edit_preserve_alpha=True)
    assert report["gates"]["EDIT_PRESERVE_ALPHA"]["status"] == "UNVERIFIED"
    assert report["target_compliant"] is False


def test_schema_lists_new_state_and_codes():
    schema = json.loads(SCHEMA.read_text())
    assert EDIT_PRESERVE_ALPHA_UNVERIFIED in schema["properties"]["capability_state"]["enum"]
    codes = set(schema["properties"]["edit_alpha_diff"]["properties"]["code"]["enum"])
    assert codes == {ad.ALPHA_PRESERVED, *ad.FAIL_CODES, *ad.UNVERIFIED_CODES}


# ---------------------------------------------------------------- CLI

def _run(monkeypatch, capsys, argv):
    monkeypatch.setattr("sys.argv", ["transparency", *argv])
    with pytest.raises(SystemExit) as exc:
        main()
    return exc.value.code, capsys.readouterr().out


def test_cli_validate_with_source_passes(tmp_path: Path, monkeypatch, capsys):
    src = _save(_source(), tmp_path / "src.png")
    out = _save(_recolour(_source()), tmp_path / "out.png")
    code, text = _run(monkeypatch, capsys, ["validate", str(out), "--source", str(src)])
    assert code == 0
    report = json.loads(text)
    assert report["edit_alpha_diff"]["code"] == ad.ALPHA_PRESERVED


def test_cli_reference_alias_and_threshold_flags(tmp_path: Path, monkeypatch, capsys):
    src = _save(_source(), tmp_path / "src.png")
    shifted = _with_alpha(_source(), lambda a: np.where((a > 0) & (a < 255), a + 5, a))
    out = _save(shifted, tmp_path / "out.png")
    code, text = _run(monkeypatch, capsys, ["validate", str(out), "--reference", str(src)])
    assert code == 2
    assert json.loads(text)["edit_alpha_diff"]["code"] == ad.ALPHA_CHANGED_FRACTION_EXCEEDED
    code, text = _run(monkeypatch, capsys, ["validate", str(out), "--reference", str(src), "--alpha-max-changed-fraction", "0.5"])
    assert code == 0
    assert json.loads(text)["edit_alpha_diff"]["metrics"]["thresholds"]["max_changed_fraction"] == 0.5


def test_cli_attest_writes_metrics(tmp_path: Path, monkeypatch, capsys):
    src = _save(_source(), tmp_path / "src.png")
    out = _save(_source().convert("RGB"), tmp_path / "out.png")
    qa = tmp_path / "qa.json"
    code, text = _run(monkeypatch, capsys, ["attest", str(out), "--source", str(src), "--json", str(qa)])
    assert code == 2
    assert json.loads(text)["edit_alpha_diff_code"] == ad.ALPHA_LOST
    attestation = json.loads(qa.read_text())
    assert attestation["gates"]["EDIT_PRESERVE_ALPHA"]["status"] == "FAIL"
    assert attestation["edit_alpha_diff"]["metrics"]["source_non_opaque_pixels"] > 0


def test_cli_edit_preserve_alpha_without_source(tmp_path: Path, monkeypatch, capsys):
    out = _save(_source(), tmp_path / "out.png")
    code, text = _run(monkeypatch, capsys, ["validate", str(out), "--edit-preserve-alpha"])
    assert code == 2
    assert json.loads(text)["capability_state"] == EDIT_PRESERVE_ALPHA_UNVERIFIED


def test_cli_rejects_bad_threshold(tmp_path: Path, monkeypatch, capsys):
    out = _save(_source(), tmp_path / "out.png")
    code, _ = _run(monkeypatch, capsys, ["validate", str(out), "--alpha-min-iou", "2"])
    assert code == 2  # argparse usage error
    code, _ = _run(monkeypatch, capsys, ["validate", str(out), "--alpha-mask-threshold", "0", "--edit-preserve-alpha"])
    assert code not in (0, None)
