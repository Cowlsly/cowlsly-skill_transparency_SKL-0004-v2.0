"""EDIT_PRESERVE_ALPHA: before/after alpha-diff validation.

When an edit is supposed to leave transparency untouched (recolour, retouch, text
change, sharpening, metadata cleanup ...), the edited output's alpha channel must
match the pre-edit source within explicit tolerances. This module compares the two
alpha channels and returns deterministic, machine-readable codes plus the measured
metrics so an attestation can show *why* the edit was accepted or rejected.

Both images are decoded through :func:`safe_image.load_image_guarded`, so a corrupt,
truncated or oversized *source* fails closed as well.

Animated inputs (APNG, animated GIF/WebP) are compared frame by frame on Pillow's
composited frames when both source and output are animated, within the
:class:`animation.AnimationBudget`. A frame-count mismatch (including an animated
source edited into a still, or vice versa) fails with ``FRAME_COUNT_MISMATCH``.
Single-frame inputs keep the original single-image comparison.
"""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from .animation import AnimationBudget, AnimationError, open_frames
from .safe_image import ImageLoadError, _validate_limit, load_image_guarded, read_input_bounded

# Stable result codes. Callers and attestations should key off these, not reason text.
ALPHA_PRESERVED = "ALPHA_PRESERVED"
DIMENSION_MISMATCH = "DIMENSION_MISMATCH"
ALPHA_LOST = "ALPHA_LOST"
ALPHA_MAX_DELTA_EXCEEDED = "ALPHA_MAX_DELTA_EXCEEDED"
ALPHA_CHANGED_FRACTION_EXCEEDED = "ALPHA_CHANGED_FRACTION_EXCEEDED"
ALPHA_MASK_IOU_BELOW_MIN = "ALPHA_MASK_IOU_BELOW_MIN"
FRAME_COUNT_MISMATCH = "FRAME_COUNT_MISMATCH"
# Capability (not pass/fail) codes: preservation could not be measured at all.
SOURCE_NOT_PROVIDED = "SOURCE_NOT_PROVIDED"
SOURCE_NOT_ACCESSIBLE = "SOURCE_NOT_ACCESSIBLE"
SOURCE_LOAD_FAILED = "SOURCE_LOAD_FAILED"
# Animated comparison could not be completed (frame budget exceeded or a frame failed
# to decode on either side), or the caller passed an animated output without its bytes.
FRAMES_NOT_VERIFIABLE = "FRAMES_NOT_VERIFIABLE"
OUTPUT_FRAMES_UNAVAILABLE = "OUTPUT_FRAMES_UNAVAILABLE"

FAIL_CODES = (
    DIMENSION_MISMATCH,
    ALPHA_LOST,
    ALPHA_MAX_DELTA_EXCEEDED,
    ALPHA_CHANGED_FRACTION_EXCEEDED,
    ALPHA_MASK_IOU_BELOW_MIN,
    FRAME_COUNT_MISMATCH,
)
UNVERIFIED_CODES = (
    SOURCE_NOT_PROVIDED,
    SOURCE_NOT_ACCESSIBLE,
    SOURCE_LOAD_FAILED,
    FRAMES_NOT_VERIFIABLE,
    OUTPUT_FRAMES_UNAVAILABLE,
)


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


def _n_frames(im: Image.Image) -> int:
    return int(getattr(im, "n_frames", 1) or 1)


def compare_alpha_files(
    source_path: str | Path | None,
    output: Image.Image,
    thresholds: AlphaDiffThresholds | None = None,
    *,
    max_pixels: int | None = None,
    output_data: bytes | None = None,
    animation_budget: AnimationBudget | None = None,
    max_input_bytes: int | None = None,
) -> AlphaDiffResult:
    """Load the pre-edit source through the guarded loader and compare against ``output``.

    Never returns PASS when the source is missing, unreadable or fails the guarded decode.
    When either side is animated, ``output_data`` (the output's file bytes) is required so
    every frame can be decoded; frame counts must match and each frame is diffed.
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
    try:
        if not path.exists() or not path.is_file():
            return unverified(SOURCE_NOT_ACCESSIBLE, "Pre-edit source image does not exist or is not a regular file", base)
        data = read_input_bounded(path, max_input_bytes)
    except ImageLoadError as exc:  # INPUT_TOO_LARGE: refused before buffering
        return unverified(
            SOURCE_LOAD_FAILED,
            f"Pre-edit source image refused: {exc.detail}",
            {**base, "source_load_failure_code": exc.code},
        )
    except OSError as exc:  # permissions, removed after the check, I/O errors
        return unverified(
            SOURCE_NOT_ACCESSIBLE,
            f"Pre-edit source image could not be read ({type(exc).__name__}); alpha preservation is unverified",
            base,
        )
    base["source_sha256"] = hashlib.sha256(data).hexdigest()
    try:
        loaded = load_image_guarded(data, max_pixels=max_pixels, max_input_bytes=max_input_bytes)
    except ImageLoadError as exc:
        return unverified(
            SOURCE_LOAD_FAILED,
            f"Pre-edit source image failed guarded decode: {exc.detail}",
            {**base, "source_load_failure_code": exc.code, **{f"source_{k}": v for k, v in exc.metrics().items() if k != "failure_code"}},
        )
    src_frames, out_frames = _n_frames(loaded.image), _n_frames(output)
    if src_frames == 1 and out_frames == 1:
        result = compare_alpha_images(loaded.image, output, t)
        result.metrics = {**base, "frame_comparison": "single_frame", "source_frame_count": 1, "output_frame_count": 1, **result.metrics}
        return result
    if output_data is None:
        return unverified(
            OUTPUT_FRAMES_UNAVAILABLE,
            "Animated input but the output file bytes were not supplied; frames cannot be compared",
            {**base, "source_frame_count": src_frames, "output_frame_count": out_frames},
        )
    result = compare_alpha_frames(
        data, output_data, t,
        max_pixels=max_pixels,
        budget=animation_budget,
        source_image=loaded.image,
        output_image=output,
    )
    result.metrics = {**base, **result.metrics}
    return result


def compare_alpha_frames(
    source_data: bytes,
    output_data: bytes,
    thresholds: AlphaDiffThresholds | None = None,
    *,
    max_pixels: int | None = None,
    budget: AnimationBudget | None = None,
    source_image: Image.Image | None = None,
    output_image: Image.Image | None = None,
) -> AlphaDiffResult:
    """Frame-by-frame alpha diff of two (possibly animated) encoded images.

    Both sides are bounded by ``budget`` (default derived from ``max_pixels``). Frame
    counts must match (``FRAME_COUNT_MISMATCH``); otherwise every composited frame pair
    is compared with :func:`compare_alpha_images` and any failing frame fails the result.
    The top-level code is the first failing frame's code.
    """
    t = thresholds or AlphaDiffThresholds()
    limit = _validate_limit(max_pixels)
    budget = budget or AnimationBudget.for_max_pixels(limit)
    metrics: dict[str, Any] = {"thresholds": asdict(t), "frame_comparison": "frame_by_frame"}
    if source_image is not None and output_image is not None:
        metrics.update({
            "source_mode": source_image.mode,
            "output_mode": output_image.mode,
            "source_has_alpha_representation": _has_alpha_representation(source_image),
            "output_has_alpha_representation": _has_alpha_representation(output_image),
        })
    side = "source"
    try:
        with open_frames(source_data, max_pixels=limit, budget=budget) as src:
            side = "output"
            with open_frames(output_data, max_pixels=limit, budget=budget) as out:
                metrics.update({
                    "source_frame_count": src.frame_count,
                    "output_frame_count": out.frame_count,
                    "source_size": [src.width, src.height],
                    "output_size": [out.width, out.height],
                })
                if src.frame_count != out.frame_count:
                    return AlphaDiffResult(
                        "FAIL", FRAME_COUNT_MISMATCH, [FRAME_COUNT_MISMATCH],
                        f"Output has {out.frame_count} frame(s) but source has {src.frame_count}; frames cannot be matched for alpha preservation",
                        metrics,
                    )
                if (src.width, src.height) != (out.width, out.height):
                    return AlphaDiffResult(
                        "FAIL", DIMENSION_MISMATCH, [DIMENSION_MISMATCH],
                        f"Output size {out.width}x{out.height} differs from source {src.width}x{src.height}; alpha cannot be preserved pixel-for-pixel",
                        metrics,
                    )
                per_frame: list[dict[str, Any]] = []
                for index in range(src.frame_count):
                    side = "source"
                    fs = src.frame(index)
                    side = "output"
                    fo = out.frame(index)
                    r = compare_alpha_images(Image.fromarray(fs.rgba, "RGBA"), Image.fromarray(fo.rgba, "RGBA"), t)
                    m = r.metrics
                    per_frame.append({
                        "index": index,
                        "status": r.status,
                        "code": r.code,
                        "failure_codes": r.failure_codes,
                        "max_abs_delta": m["max_abs_delta"],
                        "mean_abs_delta": m["mean_abs_delta"],
                        "changed_pixels": m["changed_pixels"],
                        "changed_fraction": m["changed_fraction"],
                        "opaque_mask_iou": m["opaque_mask_iou"],
                        "source_non_opaque_pixels": m["source_non_opaque_pixels"],
                        "output_non_opaque_pixels": m["output_non_opaque_pixels"],
                        "pixels": m["pixels"],
                        "reason": r.reason,
                    })
    except AnimationError as exc:
        return unverified(
            FRAMES_NOT_VERIFIABLE,
            f"Frame-by-frame alpha comparison incomplete ({side}): {exc.detail}",
            {**metrics, "frames_side": side, "animation_failure_code": exc.code, "failed_frame": exc.frame_index, **exc.metrics},
        )

    total = sum(f["pixels"] for f in per_frame)
    changed = sum(f["changed_pixels"] for f in per_frame)
    failing = [f for f in per_frame if f["status"] == "FAIL"]
    metrics.update({
        "frames_compared": len(per_frame),
        "first_failing_frame": failing[0]["index"] if failing else None,
        "failing_frames": [f["index"] for f in failing],
        "pixels": total,
        "max_abs_delta": max((f["max_abs_delta"] for f in per_frame), default=0),
        "mean_abs_delta": round(sum(f["mean_abs_delta"] * f["pixels"] for f in per_frame) / total, 6) if total else 0.0,
        "changed_pixels": changed,
        "changed_fraction": round(changed / total, 8) if total else 0.0,
        "opaque_mask_iou": min((f["opaque_mask_iou"] for f in per_frame), default=1.0),
        "source_non_opaque_pixels": sum(f["source_non_opaque_pixels"] for f in per_frame),
        "output_non_opaque_pixels": sum(f["output_non_opaque_pixels"] for f in per_frame),
        "frames": [{k: v for k, v in f.items() if k not in ("reason", "pixels")} for f in per_frame],
    })
    if failing:
        codes: list[str] = []
        for f in failing:
            for c in f["failure_codes"]:
                if c not in codes:
                    codes.append(c)
        first = failing[0]
        return AlphaDiffResult(
            "FAIL", first["code"], codes,
            f"{len(failing)} of {len(per_frame)} frames failed; first failing frame {first['index']}: {first['reason']}",
            metrics,
        )
    exact = metrics["max_abs_delta"] == 0
    return AlphaDiffResult(
        "PASS", ALPHA_PRESERVED, [],
        f"All {len(per_frame)} frames' alpha " + ("identical to source" if exact else "within EDIT_PRESERVE_ALPHA tolerances"),
        metrics,
    )
