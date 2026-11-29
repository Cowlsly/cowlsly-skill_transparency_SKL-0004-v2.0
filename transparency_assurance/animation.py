"""Animation-aware alpha validation for multi-frame sources (APNG, animated GIF/WebP).

Every frame is decoded through Pillow as Pillow presents it (the *composited* canvas
after dispose/blend), under the same fail-closed Pillow guard as
:func:`safe_image.load_image_guarded`. Decoding is bounded before any frame beyond the
first is touched:

* ``max_frames``: the declared frame count may not exceed this;
* ``max_total_frame_pixels``: ``frames * width * height`` may not exceed this. It
  defaults to ``FRAME_BUDGET_MULTIPLIER * max_pixels``, extending the decompression-bomb
  philosophy (inclusive limits, checked on declared sizes) from one frame to the whole
  animation.

Exceeding either limit, or any frame failing to decode, fails closed with a stable
code. Only one composited frame (two for an alpha diff) is held in memory at a time.
"""

from __future__ import annotations

import hashlib
import io
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np
from PIL import Image

from .checkerboard import detect_baked_checkerboard
from .profiles import TransparencyPolicy
from .safe_image import DEFAULT_MAX_PIXELS, _validate_limit, pillow_guard

DEFAULT_MAX_FRAMES = 1000
FRAME_BUDGET_MULTIPLIER = 4
# Checkerboard detection costs ~0.6 s per megapixel, so per-frame checks share a
# separate cumulative budget; identical frames reuse an earlier result. Frame 0 is
# always covered by the main FAKE_CHECKERBOARD gate as well.
CHECKERBOARD_PIXEL_BUDGET = 8_000_000

# Stable result codes.
ANIMATION_ALPHA_VALID = "ANIMATION_ALPHA_VALID"
FRAME_ALPHA_LOST = "FRAME_ALPHA_LOST"
FRAME_TRANSPARENCY_FORBIDDEN = "FRAME_TRANSPARENCY_FORBIDDEN"
FRAME_FAKE_CHECKERBOARD = "FRAME_FAKE_CHECKERBOARD"
ANIMATION_FRAME_LIMIT_EXCEEDED = "ANIMATION_FRAME_LIMIT_EXCEEDED"
ANIMATION_PIXEL_BUDGET_EXCEEDED = "ANIMATION_PIXEL_BUDGET_EXCEEDED"
ANIMATION_FRAME_DECODE_FAILED = "ANIMATION_FRAME_DECODE_FAILED"
ANIMATION_FRAME_SIZE_CHANGED = "ANIMATION_FRAME_SIZE_CHANGED"

FRAME_FAIL_CODES = (FRAME_ALPHA_LOST, FRAME_TRANSPARENCY_FORBIDDEN, FRAME_FAKE_CHECKERBOARD)
# Animation could not be fully decoded/inspected: fail closed, regenerate.
BUDGET_CODES = (ANIMATION_FRAME_LIMIT_EXCEEDED, ANIMATION_PIXEL_BUDGET_EXCEEDED)
DECODE_CODES = (ANIMATION_FRAME_DECODE_FAILED, ANIMATION_FRAME_SIZE_CHANGED)
UNINSPECTABLE_CODES = BUDGET_CODES + DECODE_CODES


def default_total_frame_pixels(max_pixels: int | None = None) -> int:
    return FRAME_BUDGET_MULTIPLIER * _validate_limit(max_pixels)


@dataclass(frozen=True)
class AnimationBudget:
    """Inclusive limits on how much of an animation may be decoded."""

    max_frames: int = DEFAULT_MAX_FRAMES
    max_total_frame_pixels: int = FRAME_BUDGET_MULTIPLIER * DEFAULT_MAX_PIXELS

    def __post_init__(self) -> None:
        for name in ("max_frames", "max_total_frame_pixels"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer, got {value!r}")

    @classmethod
    def for_max_pixels(
        cls,
        max_pixels: int | None = None,
        *,
        max_frames: int | None = None,
        max_total_frame_pixels: int | None = None,
    ) -> "AnimationBudget":
        return cls(
            max_frames=DEFAULT_MAX_FRAMES if max_frames is None else max_frames,
            max_total_frame_pixels=(
                default_total_frame_pixels(max_pixels) if max_total_frame_pixels is None else max_total_frame_pixels
            ),
        )


class AnimationError(Exception):
    """The animation cannot be inspected within budget or failed to decode."""

    def __init__(self, code: str, detail: str, *, frame_index: int | None = None, metrics: dict[str, Any] | None = None):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.frame_index = frame_index
        self.metrics = metrics or {}


@dataclass
class Frame:
    index: int
    rgba: np.ndarray
    mode: str
    has_alpha_representation: bool
    duration_ms: int | None


class FrameSource:
    """A guarded, seekable multi-frame image. Use via :func:`open_frames`."""

    def __init__(self, image: Image.Image, frame_count: int, budget: AnimationBudget):
        self._image = image
        self.frame_count = frame_count
        self.width, self.height = image.size
        self.total_frame_pixels = frame_count * self.width * self.height
        self.budget = budget

    def budget_metrics(self) -> dict[str, Any]:
        return {
            "frame_count": self.frame_count,
            "width": self.width,
            "height": self.height,
            "total_frame_pixels": self.total_frame_pixels,
            "max_frames": self.budget.max_frames,
            "max_total_frame_pixels": self.budget.max_total_frame_pixels,
        }

    def frame(self, index: int) -> Frame:
        im = self._image
        try:
            im.seek(index)
            im.load()
            if im.size != (self.width, self.height):
                raise AnimationError(
                    ANIMATION_FRAME_SIZE_CHANGED,
                    f"Frame {index} is {im.width}x{im.height}, canvas is {self.width}x{self.height}",
                    frame_index=index,
                )
            has_alpha = bool("A" in im.getbands() or "transparency" in im.info)
            rgba = np.array(im.convert("RGBA"), dtype=np.uint8)
        except AnimationError:
            raise
        except (Image.DecompressionBombWarning, Image.DecompressionBombError) as exc:
            raise AnimationError(ANIMATION_PIXEL_BUDGET_EXCEEDED, str(exc), frame_index=index) from exc
        except Exception as exc:  # noqa: BLE001 - any decoder failure must fail closed
            raise AnimationError(
                ANIMATION_FRAME_DECODE_FAILED, f"Frame {index}: {type(exc).__name__}: {exc}", frame_index=index
            ) from exc
        duration = im.info.get("duration")
        return Frame(index, rgba, im.mode, has_alpha, int(duration) if isinstance(duration, (int, float)) else None)

    def frames(self) -> Iterator[Frame]:
        for index in range(self.frame_count):
            yield self.frame(index)


@contextmanager
def open_frames(data: bytes, *, max_pixels: int | None = None, budget: AnimationBudget | None = None) -> Iterator[FrameSource]:
    """Open ``data`` for frame iteration after enforcing the animation budget.

    Raises :class:`AnimationError` (``ANIMATION_FRAME_LIMIT_EXCEEDED``,
    ``ANIMATION_PIXEL_BUDGET_EXCEEDED`` or ``ANIMATION_FRAME_DECODE_FAILED``) before any
    frame beyond the header is decoded. Callers are expected to have already passed
    ``data`` through :func:`safe_image.load_image_guarded` (per-frame ``max_pixels``).
    """
    limit = _validate_limit(max_pixels)
    budget = budget or AnimationBudget.for_max_pixels(limit)
    with pillow_guard(limit):
        try:
            image = Image.open(io.BytesIO(data))
            frame_count = int(getattr(image, "n_frames", 1) or 1)
        except (Image.DecompressionBombWarning, Image.DecompressionBombError) as exc:
            raise AnimationError(ANIMATION_PIXEL_BUDGET_EXCEEDED, str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise AnimationError(ANIMATION_FRAME_DECODE_FAILED, f"{type(exc).__name__}: {exc}") from exc
        source = FrameSource(image, frame_count, budget)
        metrics = source.budget_metrics()
        if frame_count > budget.max_frames:
            raise AnimationError(
                ANIMATION_FRAME_LIMIT_EXCEEDED,
                f"Declared {frame_count} frames exceeds max_frames={budget.max_frames}",
                metrics=metrics,
            )
        if source.total_frame_pixels > budget.max_total_frame_pixels:
            raise AnimationError(
                ANIMATION_PIXEL_BUDGET_EXCEEDED,
                f"{frame_count} frames x {source.width}x{source.height} = {source.total_frame_pixels} decoded pixels "
                f"exceeds max_total_frame_pixels={budget.max_total_frame_pixels}",
                metrics=metrics,
            )
        try:
            yield source
        finally:
            image.close()


@dataclass
class AnimationAlphaResult:
    status: str  # PASS | FAIL
    code: str
    failure_codes: list[str]
    reason: str
    frame_count: int
    frames_validated: int
    first_failing_frame: int | None
    budget: dict[str, Any]
    checkerboard_frames_checked: int = 0
    frames: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _frame_summary(frame: Frame, policy: TransparencyPolicy, checker: dict[str, Any] | None) -> dict[str, Any]:
    alpha = frame.rgba[:, :, 3]
    transparent = float(np.mean(alpha == 0))
    partial = float(np.mean((alpha > 0) & (alpha < 255)))
    opaque = float(np.mean(alpha == 255))
    border = np.concatenate([alpha[0, :], alpha[-1, :], alpha[:, 0], alpha[:, -1]])
    a_min, a_max = int(alpha.min()), int(alpha.max())
    meaningful = a_min < 255 and (transparent + partial) >= 0.001

    failures: list[str] = []
    if policy == TransparencyPolicy.REQUIRED and not meaningful:
        failures.append(FRAME_ALPHA_LOST)
    elif policy == TransparencyPolicy.FORBIDDEN and a_min < 255:
        failures.append(FRAME_TRANSPARENCY_FORBIDDEN)
    if checker is not None and checker["detected"]:
        failures.append(FRAME_FAKE_CHECKERBOARD)

    return {
        "index": frame.index,
        "status": "FAIL" if failures else "PASS",
        "failure_codes": failures,
        "mode": frame.mode,
        "has_alpha_representation": frame.has_alpha_representation,
        "duration_ms": frame.duration_ms,
        "alpha_min": a_min,
        "alpha_max": a_max,
        "transparent_ratio": round(transparent, 6),
        "partial_alpha_ratio": round(partial, 6),
        "opaque_ratio": round(opaque, 6),
        "border_transparent_ratio": round(float(np.mean(border == 0)), 6),
        "meaningful_alpha": bool(meaningful),
        "checkerboard": checker,
    }


def _budget_dict(budget: AnimationBudget, frame_count: int, width: int | None, height: int | None) -> dict[str, Any]:
    total = frame_count * width * height if width and height else None
    return {
        "max_frames": budget.max_frames,
        "max_total_frame_pixels": budget.max_total_frame_pixels,
        "total_frame_pixels": total,
    }


def validate_animation_alpha(
    data: bytes,
    policy: TransparencyPolicy,
    *,
    max_pixels: int | None = None,
    budget: AnimationBudget | None = None,
    checkerboard_pixel_budget: int = CHECKERBOARD_PIXEL_BUDGET,
) -> AnimationAlphaResult:
    """Validate the alpha of every composited frame. Any failing frame fails the result.

    Per-frame checks: alpha presence (``FRAME_ALPHA_LOST`` when the profile requires
    transparency and the frame has no meaningful alpha), ``FRAME_TRANSPARENCY_FORBIDDEN``
    for forbidding profiles, and baked checkerboard (``FRAME_FAKE_CHECKERBOARD``) within
    ``checkerboard_pixel_budget``. Edge QA runs on frame 0 only (main gate).
    """
    limit = _validate_limit(max_pixels)
    budget = budget or AnimationBudget.for_max_pixels(limit)
    frames: list[dict[str, Any]] = []
    frame_count = 0
    width = height = None
    checker_cache: dict[str, dict[str, Any]] = {}
    checker_pixels = 0
    checked = 0
    try:
        with open_frames(data, max_pixels=limit, budget=budget) as source:
            frame_count, width, height = source.frame_count, source.width, source.height
            for frame in source.frames():
                digest = hashlib.sha256(frame.rgba.tobytes()).hexdigest()
                checker = checker_cache.get(digest)
                if checker is None and checker_pixels + width * height <= checkerboard_pixel_budget:
                    result = detect_baked_checkerboard(Image.fromarray(frame.rgba, "RGBA"))
                    checker = {"detected": bool(result.detected), "score": round(float(result.score), 6), "tile_size": result.tile_size}
                    checker_cache[digest] = checker
                    checker_pixels += width * height
                if checker is not None:
                    checked += 1
                frames.append(_frame_summary(frame, policy, checker))
    except AnimationError as exc:
        frame_count = exc.metrics.get("frame_count", frame_count)
        width = exc.metrics.get("width", width)
        height = exc.metrics.get("height", height)
        failing = exc.frame_index if exc.frame_index is not None else None
        return AnimationAlphaResult(
            "FAIL",
            exc.code,
            [exc.code],
            f"Animation not fully validated ({len(frames)} of {frame_count} frames): {exc.detail}",
            frame_count,
            len(frames),
            failing,
            _budget_dict(budget, frame_count, width, height),
            checked,
            frames,
        )

    failing_frames = [f for f in frames if f["status"] == "FAIL"]
    budget_info = _budget_dict(budget, frame_count, width, height)
    if failing_frames:
        codes: list[str] = []
        for f in failing_frames:
            for c in f["failure_codes"]:
                if c not in codes:
                    codes.append(c)
        first = failing_frames[0]
        indices = [f["index"] for f in failing_frames]
        return AnimationAlphaResult(
            "FAIL",
            first["failure_codes"][0],
            codes,
            f"{len(failing_frames)} of {frame_count} frames failed alpha checks; first failing frame {first['index']} "
            f"({', '.join(first['failure_codes'])}); failing frames {indices}",
            frame_count,
            len(frames),
            first["index"],
            budget_info,
            checked,
            frames,
        )
    return AnimationAlphaResult(
        "PASS",
        ANIMATION_ALPHA_VALID,
        [],
        f"All {frame_count} frames passed per-frame alpha checks",
        frame_count,
        len(frames),
        None,
        budget_info,
        checked,
        frames,
    )
