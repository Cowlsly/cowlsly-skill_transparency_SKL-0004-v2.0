"""Guarded image loading for untrusted asset bytes.

Every decode path in the package should go through :func:`load_image_guarded` so that
empty, non-image, corrupt, truncated or oversized inputs fail closed with a stable
``failure_code`` instead of crashing, silently loading partial pixels, or passing QA.
"""

from __future__ import annotations

import hashlib
import io
import os
import threading
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageFile, UnidentifiedImageError

DEFAULT_MAX_PIXELS = 50_000_000
# Input-byte budget enforced *before* a file is buffered, so a small image followed by
# gigabytes of trailing data cannot exhaust memory ahead of the pixel-limit check.
DEFAULT_MAX_INPUT_BYTES = 256 * 1024 * 1024

# Stable, machine-readable failure codes. Pillow's exception text varies between
# versions, so callers and attestations should key off these codes, not messages.
EMPTY_FILE = "EMPTY_FILE"
UNIDENTIFIED_IMAGE = "UNIDENTIFIED_IMAGE"
TRUNCATED_IMAGE = "TRUNCATED_IMAGE"
CORRUPT_IMAGE = "CORRUPT_IMAGE"
INVALID_DIMENSIONS = "INVALID_DIMENSIONS"
DECOMPRESSION_BOMB = "DECOMPRESSION_BOMB"
INPUT_TOO_LARGE = "INPUT_TOO_LARGE"

FAILURE_CODES = (
    EMPTY_FILE,
    UNIDENTIFIED_IMAGE,
    TRUNCATED_IMAGE,
    CORRUPT_IMAGE,
    INVALID_DIMENSIONS,
    DECOMPRESSION_BOMB,
    INPUT_TOO_LARGE,
)

# Pillow's pixel limit and truncated-load switch are process globals. Serialise our
# temporary overrides so concurrent loads cannot observe each other's settings. Re-entrant
# so animation-aware checks can hold two guarded images open at once (source + output).
_PIL_GLOBALS_LOCK = threading.RLock()


class ImageLoadError(Exception):
    """Raised when asset bytes cannot be decoded safely and completely."""

    def __init__(self, code: str, detail: str, *, width: int | None = None, height: int | None = None, max_pixels: int | None = None):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.width = width
        self.height = height
        self.max_pixels = max_pixels

    def metrics(self) -> dict:
        metrics: dict = {"failure_code": self.code, "max_pixels": self.max_pixels}
        if self.width is not None and self.height is not None:
            metrics.update({"width": self.width, "height": self.height, "pixels": self.width * self.height})
        return metrics


@dataclass
class GuardedImage:
    image: Image.Image
    width: int
    height: int
    pixels: int
    max_pixels: int
    warnings: list[str] = field(default_factory=list)


def _validate_limit(max_pixels: int | None) -> int:
    limit = DEFAULT_MAX_PIXELS if max_pixels is None else max_pixels
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError(f"max_pixels must be a positive integer, got {max_pixels!r}")
    return limit


def _validate_input_limit(max_input_bytes: int | None) -> int:
    limit = DEFAULT_MAX_INPUT_BYTES if max_input_bytes is None else max_input_bytes
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError(f"max_input_bytes must be a positive integer, got {max_input_bytes!r}")
    return limit


def read_input_bounded(path: str | Path, max_input_bytes: int | None = None) -> bytes:
    """Read a file only if it fits ``max_input_bytes``; never buffers more than limit + 1 bytes.

    Raises :class:`ImageLoadError` (``INPUT_TOO_LARGE``) for oversized files and lets
    ``OSError`` (missing, permission denied, I/O error) propagate to the caller.
    """
    limit = _validate_input_limit(max_input_bytes)
    with open(path, "rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        if size > limit:
            raise ImageLoadError(INPUT_TOO_LARGE, f"Input is {size} bytes, above max_input_bytes={limit}")
        data = handle.read(limit + 1)  # bounded even if the file grows after fstat
    if len(data) > limit:
        raise ImageLoadError(INPUT_TOO_LARGE, f"Input grew past max_input_bytes={limit} while reading")
    return data


def hash_file_bounded(path: str | Path, chunk_size: int = 1024 * 1024) -> tuple[str, int]:
    """sha256 and size of a file using constant memory (for reporting oversized inputs)."""
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(chunk_size), b""):
            digest.update(block)
            size += len(block)
    return digest.hexdigest(), size


def _classify_decode_error(exc: BaseException) -> str:
    text = str(exc).lower()
    if isinstance(exc, EOFError) or "truncat" in text:
        return TRUNCATED_IMAGE
    return CORRUPT_IMAGE


def load_image_guarded(
    source: str | Path | bytes, max_pixels: int | None = None, *, max_input_bytes: int | None = None
) -> GuardedImage:
    """Fully decode an image or raise :class:`ImageLoadError`.

    Guarantees, regardless of caller-modified Pillow globals:

    * zero-byte and non-image inputs fail with ``EMPTY_FILE`` / ``UNIDENTIFIED_IMAGE``;
    * declared ``width * height`` above ``max_pixels`` fails with ``DECOMPRESSION_BOMB``
      *before* pixel data is decoded (Pillow ``DecompressionBombWarning``/``Error`` are
      also mapped to this code);
    * truncated or corrupt pixel data fails with ``TRUNCATED_IMAGE`` / ``CORRUPT_IMAGE``
      instead of being partially loaded (``ImageFile.LOAD_TRUNCATED_IMAGES`` is forced off);
    * inputs larger than ``max_input_bytes`` fail with ``INPUT_TOO_LARGE`` before a path is
      buffered (default :data:`DEFAULT_MAX_INPUT_BYTES`);
    * the returned image is fully loaded and detached from any file handle.
    """
    limit = _validate_limit(max_pixels)
    byte_limit = _validate_input_limit(max_input_bytes)
    if isinstance(source, bytes):
        data = source
        if len(data) > byte_limit:
            raise ImageLoadError(INPUT_TOO_LARGE, f"Input is {len(data)} bytes, above max_input_bytes={byte_limit}", max_pixels=limit)
    else:
        try:
            data = read_input_bounded(source, byte_limit)
        except ImageLoadError as exc:
            raise ImageLoadError(exc.code, exc.detail, max_pixels=limit) from exc
    if not data:
        raise ImageLoadError(EMPTY_FILE, "File is empty (0 bytes)", max_pixels=limit)

    with pillow_guard(limit) as caught:
        return _decode(data, limit, caught)


@contextmanager
def pillow_guard(limit: int) -> Iterator[list]:
    """Hold Pillow's globals in the fail-closed state for the duration of a decode.

    Sets ``Image.MAX_IMAGE_PIXELS = limit``, forces ``ImageFile.LOAD_TRUNCATED_IMAGES``
    off, turns ``DecompressionBombWarning`` into an error and records other warnings in
    the yielded list. Previous values are restored on exit. Re-entrant.
    """
    limit = _validate_limit(limit)
    with _PIL_GLOBALS_LOCK:
        old_max = Image.MAX_IMAGE_PIXELS
        old_truncated = ImageFile.LOAD_TRUNCATED_IMAGES
        Image.MAX_IMAGE_PIXELS = limit
        ImageFile.LOAD_TRUNCATED_IMAGES = False
        try:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                yield caught
        finally:
            Image.MAX_IMAGE_PIXELS = old_max
            ImageFile.LOAD_TRUNCATED_IMAGES = old_truncated


def _decode(data: bytes, limit: int, caught: list) -> GuardedImage:
    width = height = None
    try:
        # Header-only open: dimensions are known before any pixel buffer is allocated.
        # Pillow's own bomb check is suspended for this step only so the explicit,
        # inclusive limit below is authoritative and reports the declared size; it is
        # re-armed before verify()/load(), which is where pixels are actually decoded.
        Image.MAX_IMAGE_PIXELS = None
        try:
            probe = Image.open(io.BytesIO(data))
        finally:
            Image.MAX_IMAGE_PIXELS = limit
        width, height = probe.size
        if width < 1 or height < 1:
            raise ImageLoadError(INVALID_DIMENSIONS, f"Invalid declared dimensions {width}x{height}", width=width, height=height, max_pixels=limit)
        if width * height > limit:
            raise ImageLoadError(
                DECOMPRESSION_BOMB,
                f"Declared size {width}x{height} ({width * height} pixels) exceeds max_pixels={limit}",
                width=width, height=height, max_pixels=limit,
            )
        probe.verify()

        im = Image.open(io.BytesIO(data))
        im.load()
    except ImageLoadError:
        raise
    except (Image.DecompressionBombWarning, Image.DecompressionBombError) as exc:
        raise ImageLoadError(DECOMPRESSION_BOMB, str(exc), width=width, height=height, max_pixels=limit) from exc
    except UnidentifiedImageError as exc:
        raise ImageLoadError(UNIDENTIFIED_IMAGE, "Bytes are not a recognised image format", max_pixels=limit) from exc
    except MemoryError as exc:
        raise ImageLoadError(DECOMPRESSION_BOMB, "Decoder ran out of memory", width=width, height=height, max_pixels=limit) from exc
    except Exception as exc:  # noqa: BLE001 - any decoder failure must fail closed
        code = _classify_decode_error(exc)
        raise ImageLoadError(code, f"{type(exc).__name__}: {exc}", width=width, height=height, max_pixels=limit) from exc

    return GuardedImage(
        image=im,
        width=im.width,
        height=im.height,
        pixels=im.width * im.height,
        max_pixels=limit,
        warnings=[str(item.message) for item in caught],
    )
