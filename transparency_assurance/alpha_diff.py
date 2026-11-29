"""EDIT_PRESERVE_ALPHA: before/after alpha-diff validation.

When an edit is supposed to leave transparency untouched (recolour, retouch, text
change, sharpening, metadata cleanup ...), the edited output's alpha channel must
match the pre-edit source within explicit tolerances. This module compares the two
alpha channels and returns deterministic, machine-readable codes plus the measured
metrics so an attestation can show *why* the edit was accepted or rejected.

Both images are decoded through :func:`safe_image.load_image_guarded`, so a corrupt,
truncated or oversized *source* fails closed as well.
"""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from .safe_image import ImageLoadError, load_image_guarded

# Stable result codes. Callers and attestations should key off these, not reason text.
ALPHA_PRESERVED = "ALPHA_PRESERVED"
DIMENSION_MISMATCH = "DIMENSION_MISMATCH"
ALPHA_LOST = "ALPHA_LOST"
ALPHA_MAX_DELTA_EXCEEDED = "ALPHA_MAX_DELTA_EXCEEDED"
ALPHA_CHANGED_FRACTION_EXCEEDED = "ALPHA_CHANGED_FRACTION_EXCEEDED"
ALPHA_MASK_IOU_BELOW_MIN = "ALPHA_MASK_IOU_BELOW_MIN"
# Capability (not pass/fail) codes: preservation could not be measured at all.
SOURCE_NOT_PROVIDED = "SOURCE_NOT_PROVIDED"
SOURCE_NOT_ACCESSIBLE = "SOURCE_NOT_ACCESSIBLE"
SOURCE_LOAD_FAILED = "SOURCE_LOAD_FAILED"

FAIL_CODES = (
    DIMENSION_MISMATCH,
    ALPHA_LOST,
    ALPHA_MAX_DELTA_EXCEEDED,
    ALPHA_CHANGED_FRACTION_EXCEEDED,
    ALPHA_MASK_IOU_BELOW_MIN,
)
UNVERIFIED_CODES = (SOURCE_NOT_PROVIDED, SOURCE_NOT_ACCESSIBLE, SOURCE_LOAD_FAILED)


@dataclass(frozen=True)
class AlphaDiffThresholds:
    """Tolerances for an alpha-preserving edit. Defaults are deliberately strict.

    * ``max_abs_delta``: largest allowed per-pixel ``|alpha_out - alpha_src|`` (0-255).
    * ``change_tolerance``: a pixel counts as *changed* when its delta exceeds this
      (absorbs 1-2 level rounding from premultiply/resample round-trips).
    * ``max_changed_fraction``: largest allowed fraction of changed pixels (0-1).
    * ``min_mask_iou``: minimum IoU of the opaque masks (``alpha >= mask_threshold``).
    * ``mask_threshold``: alpha level at or above which a pixel is "opaque region".
    """

    max_abs_delta: int = 8
    change_tolerance: int = 2
    max_changed_fraction: float = 0.001
    min_mask_iou: float = 0.995
    mask_threshold: int = 128

    def __post_init__(self) -> None:
        for name in ("max_abs_delta", "change_tolerance", "mask_threshold"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 255:
                raise ValueError(f"{name} must be an int in 0..255, got {value!r}")
        if self.mask_threshold < 1:
            raise ValueError("mask_threshold must be >= 1 so fully transparent pixels are never 'opaque'")
        for name in ("max_changed_fraction", "min_mask_iou"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0.0 <= float(value) <= 1.0:
                raise ValueError(f"{name} must be a number in 0..1, got {value!r}")


@dataclass
class AlphaDiffResult:
    status: str  # PASS | FAIL | UNVERIFIED
    code: str
    failure_codes: list[str]
    reason: str
    metrics: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _has_alpha_representation(im: Image.Image) -> bool:
    return bool(getattr(im, "has_transparency_data", False) or "A" in im.getbands() or "transparency" in im.info)


def _alpha(im: Image.Image) -> np.ndarray:
    return np.asarray(im.convert("RGBA"))[:, :, 3]


def compare_alpha_images(
    source: Image.Image,
    output: Image.Image,
    thresholds: AlphaDiffThresholds | None = None,
) -> AlphaDiffResult:
    """Compare already-decoded source and output images. Pure and deterministic."""
    t = thresholds or AlphaDiffThresholds()
    metrics: dict[str, Any] = {
        "thresholds": asdict(t),
        "source_size": [source.width, source.height],
        "output_size": [output.width, output.height],
        "source_mode": source.mode,
        "output_mode": output.mode,
        "source_has_alpha_representation": _has_alpha_representation(source),
        "output_has_alpha_representation": _has_alpha_representation(output),
    }

    if source.size != output.size:
        return AlphaDiffResult(
            "FAIL",
            DIMENSION_MISMATCH,
            [DIMENSION_MISMATCH],
            f"Output size {output.width}x{output.height} differs from source {source.width}x{source.height}; alpha cannot be preserved pixel-for-pixel",
            metrics,
        )

    a_src = _alpha(source).astype(np.int16)
    a_out = _alpha(output).astype(np.int16)
    delta = np.abs(a_out - a_src)
    total = int(delta.size)
    changed = int(np.count_nonzero(delta > t.change_tolerance))
    mask_src = a_src >= t.mask_threshold
    mask_out = a_out >= t.mask_threshold
    union = int(np.count_nonzero(mask_src | mask_out))
    inter = int(np.count_nonzero(mask_src & mask_out))
    iou = 1.0 if union == 0 else inter / union
    src_non_opaque = int(np.count_nonzero(a_src < 255))
    out_non_opaque = int(np.count_nonzero(a_out < 255))

    metrics.update({
        "pixels": total,
        "max_abs_delta": int(delta.max()) if total else 0,
        "mean_abs_delta": round(float(delta.mean()), 6) if total else 0.0,
        "changed_pixels": changed,
        "changed_fraction": round(changed / total, 8) if total else 0.0,
        "opaque_mask_iou": round(iou, 8),
        "source_non_opaque_pixels": src_non_opaque,
        "output_non_opaque_pixels": out_non_opaque,
        "source_alpha_sha256": hashlib.sha256(a_src.astype(np.uint8).tobytes()).hexdigest(),
        "output_alpha_sha256": hashlib.sha256(a_out.astype(np.uint8).tobytes()).hexdigest(),
    })

    failures: list[str] = []
    reasons: list[str] = []
    if src_non_opaque > 0 and out_non_opaque == 0:
        failures.append(ALPHA_LOST)
        reasons.append(
            "Output is fully opaque" + ("" if metrics["output_has_alpha_representation"] else " with no alpha channel")
            + f" but source had {src_non_opaque} non-opaque pixels"
        )
    if metrics["max_abs_delta"] > t.max_abs_delta:
        failures.append(ALPHA_MAX_DELTA_EXCEEDED)
        reasons.append(f"max per-pixel alpha delta {metrics['max_abs_delta']} > {t.max_abs_delta}")
    if metrics["changed_fraction"] > t.max_changed_fraction:
        failures.append(ALPHA_CHANGED_FRACTION_EXCEEDED)
        reasons.append(f"changed-pixel fraction {metrics['changed_fraction']} > {t.max_changed_fraction}")
    if iou < t.min_mask_iou:
        failures.append(ALPHA_MASK_IOU_BELOW_MIN)
        reasons.append(f"opaque-mask IoU {metrics['opaque_mask_iou']} < {t.min_mask_iou}")

    if failures:
        return AlphaDiffResult("FAIL", failures[0], failures, "; ".join(reasons), metrics)
    exact = metrics["max_abs_delta"] == 0
    return AlphaDiffResult(
        "PASS",
        ALPHA_PRESERVED,
        [],
        "Alpha identical to source" if exact else "Alpha within EDIT_PRESERVE_ALPHA tolerances",
        metrics,
    )


def unverified(code: str, reason: str, metrics: dict[str, Any] | None = None) -> AlphaDiffResult:
    if code not in UNVERIFIED_CODES:
        raise ValueError(f"Not an unverified alpha-diff code: {code}")
    return AlphaDiffResult("UNVERIFIED", code, [], reason, metrics or {})


def compare_alpha_files(
    source_path: str | Path | None,
    output: Image.Image,
    thresholds: AlphaDiffThresholds | None = None,
    *,
    max_pixels: int | None = None,
) -> AlphaDiffResult:
    """Load the pre-edit source through the guarded loader and compare against ``output``.

    Never returns PASS when the source is missing, unreadable or fails the guarded decode.
    """
    t = thresholds or AlphaDiffThresholds()
    base = {"thresholds": asdict(t)}
    if source_path is None:
        return unverified(
            SOURCE_NOT_PROVIDED,
            "EDIT_PRESERVE_ALPHA was requested but no pre-edit source image was supplied; alpha preservation is unverified",
            base,
        )
    path = Path(source_path)
    base["source_path"] = str(path)
    if not path.exists() or not path.is_file():
        return unverified(SOURCE_NOT_ACCESSIBLE, "Pre-edit source image does not exist or is not a regular file", base)
    data = path.read_bytes()
    base["source_sha256"] = hashlib.sha256(data).hexdigest()
    try:
        loaded = load_image_guarded(data, max_pixels=max_pixels)
    except ImageLoadError as exc:
        return unverified(
            SOURCE_LOAD_FAILED,
            f"Pre-edit source image failed guarded decode: {exc.detail}",
            {**base, "source_load_failure_code": exc.code, **{f"source_{k}": v for k, v in exc.metrics().items() if k != "failure_code"}},
        )
    result = compare_alpha_images(loaded.image, output, t)
    result.metrics = {**base, **result.metrics}
    return result
