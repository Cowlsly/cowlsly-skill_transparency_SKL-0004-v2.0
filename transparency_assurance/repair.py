from __future__ import annotations

import io
import struct
from collections import deque
from pathlib import Path

import numpy as np
from PIL import Image

try:  # Pillow's bundled LittleCMS; absent on some source builds
    from PIL import ImageCms
except ImportError:  # pragma: no cover - depends on the Pillow build
    ImageCms = None  # type: ignore[assignment]

from .safe_image import load_image_guarded


# ICC header colour-space signatures (bytes 16..20) we can map from.
_ICC_SPACE_MODES = {b"RGB ": "RGB", b"GRAY": "L", b"CMYK": "CMYK"}
# Fixed ICC header creation date (2026-01-01T00:00:00) so repair output is reproducible.
_FIXED_ICC_DATE = struct.pack(">6H", 2026, 1, 1, 0, 0, 0)


def icc_colour_space(profile: bytes | None) -> bytes | None:
    """Return the 4-byte ICC data colour space signature, or None if not a usable header."""
    if not profile or len(profile) < 128 or profile[36:40] != b"acsp":
        return None
    return bytes(profile[16:20])


def _srgb_profile_bytes() -> bytes:
    raw = bytearray(ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes())
    raw[24:36] = _FIXED_ICC_DATE  # profile ID (bytes 84..100) is left zero by LittleCMS
    return bytes(raw)


def _rgba_with_compatible_icc(loaded: Image.Image) -> tuple[Image.Image, bytes | None, str]:
    """Convert ``loaded`` to RGBA and return an ICC profile that actually describes RGB.

    * RGB profile on an RGB-family image: carried over unchanged (``preserved``).
    * GRAY/CMYK profile (or an RGB profile on a CMYK/grey image): pixels are colour-managed
      into sRGB and the sRGB profile is embedded (``converted_to_srgb``).
    * Anything else (unknown space, broken profile, no LittleCMS): the profile is dropped
      rather than mislabelling the RGB output (``dropped_incompatible``).
    """
    icc = loaded.info.get("icc_profile") or None
    if not icc:
        return loaded.convert("RGBA"), None, "none"
    space = icc_colour_space(icc)
    base_mode = {"1": "L", "L": "L", "LA": "L", "I": "L", "I;16": "L", "F": "L", "CMYK": "CMYK"}.get(loaded.mode, "RGB")
    if space == b"RGB " and base_mode == "RGB":
        return loaded.convert("RGBA"), icc, "preserved"
    if ImageCms is not None and space in _ICC_SPACE_MODES and _ICC_SPACE_MODES[space] == base_mode:
        try:
            alpha = loaded.getchannel("A") if "A" in loaded.getbands() else None
            src = ImageCms.ImageCmsProfile(io.BytesIO(icc))
            dst = ImageCms.createProfile("sRGB")
            rgb = ImageCms.profileToProfile(loaded.convert(base_mode), src, dst, outputMode="RGB")
            rgba = rgb.convert("RGBA")
            if alpha is not None:
                rgba.putalpha(alpha)
            return rgba, _srgb_profile_bytes(), "converted_to_srgb"
        except (ImageCms.PyCMSError, OSError, ValueError):
            pass
    return loaded.convert("RGBA"), None, "dropped_incompatible"


def boundary_connected_flat_repair(
    source: str | Path,
    output: str | Path,
    tolerance: float = 18.0,
    *,
    max_pixels: int | None = None,
    max_input_bytes: int | None = None,
) -> dict:
    """Remove only background-like pixels connected to the canvas boundary.

    This is intentionally conservative. It preserves same-coloured interior regions that are
    not connected to the boundary and should not be used for complex backgrounds, hair/fur,
    smoke, glass or other semantically entangled edges without additional review.
    """
    source = Path(source)
    output = Path(output)
    loaded = load_image_guarded(source, max_pixels=max_pixels, max_input_bytes=max_input_bytes).image
    im, icc_profile, icc_action = _rgba_with_compatible_icc(loaded)
    arr = np.asarray(im).copy()
    rgb = arr[:, :, :3].astype(np.float32)
    h, w = rgb.shape[:2]

    border = np.concatenate([rgb[0], rgb[-1], rgb[:, 0], rgb[:, -1]], axis=0)
    bg = np.median(border, axis=0)
    distance = np.sqrt(np.sum((rgb - bg) ** 2, axis=2))
    candidate = distance <= tolerance

    connected = np.zeros((h, w), dtype=bool)
    q: deque[tuple[int, int]] = deque()
    for x in range(w):
        if candidate[0, x]: q.append((0, x))
        if candidate[h - 1, x]: q.append((h - 1, x))
    for y in range(h):
        if candidate[y, 0]: q.append((y, 0))
        if candidate[y, w - 1]: q.append((y, w - 1))

    while q:
        y, x = q.popleft()
        if connected[y, x] or not candidate[y, x]:
            continue
        connected[y, x] = True
        if y: q.append((y - 1, x))
        if y + 1 < h: q.append((y + 1, x))
        if x: q.append((y, x - 1))
        if x + 1 < w: q.append((y, x + 1))

    before_opaque = int(np.sum(arr[:, :, 3] > 0))
    arr[connected, 3] = 0
    after_opaque = int(np.sum(arr[:, :, 3] > 0))
    removed_ratio = (before_opaque - after_opaque) / max(before_opaque, 1)

    # The ICC profile is colour data and is carried over deliberately, but only when it
    # describes the RGBA output (see _rgba_with_compatible_icc); EXIF/XMP/text metadata is
    # never written (SECURITY.md: strip from derivatives by default).
    save_kwargs = {"icc_profile": icc_profile} if icc_profile else {}
    Image.fromarray(arr, "RGBA").save(output, "PNG", **save_kwargs)
    return {
        "method": "boundary_connected_flat",
        "estimated_background_rgb": [float(x) for x in bg],
        "tolerance": tolerance,
        "removed_foreground_candidate_ratio": removed_ratio,
        "output": str(output),
        "requires_semantic_review": True,
        "icc_profile_preserved": icc_action == "preserved",
        "icc_action": icc_action,
        "metadata_stripped": True,
    }
