"""PNG source-representation reporting.

Describes *how* an asset stores colour and transparency, independent of the decoded
pixels: bit depth, colour type, interlace, palette / ``tRNS`` transparency, colour
profile metadata (``iCCP`` / ``sRGB`` / ``gAMA`` / ``cHRM``) and APNG animation
(``acTL`` / ``fcTL``).

PNG files are parsed directly with a small bounded chunk reader that never decodes
pixel data, caps the number of chunks and the bytes it reads from any metadata chunk,
bounds ``iCCP`` decompression, and turns every truncation or malformation into a stable
``parse_issues`` code instead of an exception. Other formats fall back to Pillow's
``mode`` / ``info``.

The result of :func:`describe_source_representation` is a plain, deterministic dict
(no floats derived from timing, no unordered collections) suitable for reports and
attestations.
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass, field
from typing import Any

from PIL import Image

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

# Chunk-reader bounds.
MAX_CHUNKS = 65_536
MAX_CHUNK_LENGTH = 2**31 - 1  # PNG spec limit for a chunk's length field
MAX_ICC_COMPRESSED_BYTES = 4 * 1024 * 1024
MAX_ICC_DECOMPRESSED_BYTES = 16 * 1024 * 1024

# Transparency mechanisms (stable values used in reports and the attestation schema).
ALPHA_CHANNEL = "alpha_channel"
TRNS_PALETTE = "trns_palette"
TRNS_SINGLE_COLOUR = "trns_single_colour"
PALETTE_TRANSPARENCY = "palette_transparency"  # non-PNG palette index/alpha (e.g. GIF)
COLOUR_KEY = "colour_key"  # non-PNG single-colour key
NO_TRANSPARENCY = "none"
TRANSPARENCY_MECHANISMS = (
    ALPHA_CHANNEL,
    TRNS_PALETTE,
    TRNS_SINGLE_COLOUR,
    PALETTE_TRANSPARENCY,
    COLOUR_KEY,
    NO_TRANSPARENCY,
)

# Parse issue codes.
NOT_PNG_SIGNATURE = "NOT_PNG_SIGNATURE"
CHUNK_HEADER_TRUNCATED = "CHUNK_HEADER_TRUNCATED"
CHUNK_DATA_TRUNCATED = "CHUNK_DATA_TRUNCATED"
CHUNK_LENGTH_INVALID = "CHUNK_LENGTH_INVALID"
CHUNK_TYPE_INVALID = "CHUNK_TYPE_INVALID"
CHUNK_LIMIT_EXCEEDED = "CHUNK_LIMIT_EXCEEDED"
CRC_MISMATCH = "CRC_MISMATCH"
IHDR_MISSING = "IHDR_MISSING"
IHDR_NOT_FIRST = "IHDR_NOT_FIRST"
IHDR_INVALID = "IHDR_INVALID"
INVALID_BIT_DEPTH = "INVALID_BIT_DEPTH"
PLTE_MISSING = "PLTE_MISSING"
PLTE_INVALID = "PLTE_INVALID"
TRNS_INVALID = "TRNS_INVALID"
TRNS_NOT_ALLOWED = "TRNS_NOT_ALLOWED_FOR_COLOR_TYPE"
TRNS_ALL_OPAQUE = "TRNS_ALL_OPAQUE"
ICCP_INVALID = "ICCP_INVALID"
ICCP_TOO_LARGE = "ICCP_TOO_LARGE"
SRGB_INVALID = "SRGB_INVALID"
GAMA_INVALID = "GAMA_INVALID"
CHRM_INVALID = "CHRM_INVALID"
ACTL_INVALID = "ACTL_INVALID"
FCTL_INVALID = "FCTL_INVALID"
FRAME_COUNT_MISMATCH = "FRAME_COUNT_MISMATCH"
IDAT_MISSING = "IDAT_MISSING"
IEND_MISSING = "IEND_MISSING"
DATA_AFTER_IEND = "DATA_AFTER_IEND"

COLOR_TYPES = {
    0: ("greyscale", 1, (1, 2, 4, 8, 16)),
    2: ("rgb", 3, (8, 16)),
    3: ("palette", 1, (1, 2, 4, 8)),
    4: ("greyscale_alpha", 2, (8, 16)),
    6: ("rgba", 4, (8, 16)),
}

# Chunk/info parsing never decodes frames; ``validated_frames`` stays None here and is
# filled in (with an accurate note) by the animation-aware validator.
APNG_FIRST_FRAME_NOTE = (
    "APNG with {n} frames: source-representation parsing does not decode frames; "
    "per-frame alpha is checked by the ANIMATION_ALPHA gate."
)
APNG_SEPARATE_DEFAULT_NOTE = (
    "APNG with a separate default image plus {n} animation frame(s): the default image is not "
    "part of the animation; source-representation parsing does not decode frames; "
    "per-frame alpha is checked by the ANIMATION_ALPHA gate."
)
MULTI_FRAME_NOTE = (
    "Multi-frame {fmt} with {n} frames: source-representation parsing does not decode frames; "
    "per-frame alpha is checked by the ANIMATION_ALPHA gate."
)

_PILLOW_MODE_BITS = {
    "1": 1, "L": 8, "P": 8, "RGB": 8, "RGBA": 8, "LA": 8, "PA": 8, "La": 8, "RGBa": 8,
    "CMYK": 8, "YCbCr": 8, "LAB": 8, "HSV": 8, "I;16": 16, "I;16B": 16, "I;16L": 16,
    "I": 32, "F": 32,
}


@dataclass
class Chunk:
    type: str
    offset: int
    length: int
    crc_ok: bool
    data: bytes = b""  # only populated for small metadata chunks (bounded)


@dataclass
class ChunkScan:
    chunks: list[Chunk] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    complete: bool = False  # reached IEND with no structural error

    def add_issue(self, code: str) -> None:
        if code not in self.issues:
            self.issues.append(code)


# Metadata chunks whose payload we keep, with the max bytes we keep from each.
_KEEP = {
    "IHDR": 13,
    "PLTE": 768,
    "tRNS": 256,
    "gAMA": 4,
    "cHRM": 32,
    "sRGB": 1,
    "acTL": 8,
    "fcTL": 26,
    "iCCP": None,  # bounded by MAX_ICC_COMPRESSED_BYTES at scan time
}


def scan_png_chunks(data: bytes, *, max_chunks: int = MAX_CHUNKS) -> ChunkScan:
    """Walk PNG chunks without decoding pixels. Never raises on malformed input."""
    scan = ChunkScan()
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("data must be bytes")
    data = bytes(data)
    if data[:8] != PNG_SIGNATURE:
        scan.add_issue(NOT_PNG_SIGNATURE)
        return scan
    pos = 8
    total = len(data)
    view = memoryview(data)
    while True:
        if pos == total:
            scan.add_issue(IEND_MISSING)
            return scan
        if len(scan.chunks) >= max_chunks:
            scan.add_issue(CHUNK_LIMIT_EXCEEDED)
            return scan
        if total - pos < 8:
            scan.add_issue(CHUNK_HEADER_TRUNCATED)
            return scan
        (length,) = struct.unpack(">I", data[pos:pos + 4])
        raw_type = data[pos + 4:pos + 8]
        if length > MAX_CHUNK_LENGTH:
            scan.add_issue(CHUNK_LENGTH_INVALID)
            return scan
        if not all(65 <= b <= 90 or 97 <= b <= 122 for b in raw_type):
            scan.add_issue(CHUNK_TYPE_INVALID)
            return scan
        ctype = raw_type.decode("ascii")
        start = pos + 8
        end = start + length
        if end + 4 > total:
            scan.add_issue(CHUNK_DATA_TRUNCATED)
            # Partial payloads are never interpreted.
            return scan
        (crc,) = struct.unpack(">I", data[end:end + 4])
        # Incremental CRC over a memoryview: no payload copies (IDAT may approach 2 GiB).
        crc_ok = (zlib.crc32(view[start:end], zlib.crc32(raw_type)) & 0xFFFFFFFF) == crc
        if not crc_ok:
            scan.add_issue(CRC_MISMATCH)
        keep = MAX_ICC_COMPRESSED_BYTES if ctype == "iCCP" else _KEEP.get(ctype)
        payload = data[start:start + min(length, keep)] if keep is not None and length <= keep else b""
        if keep is not None and length > keep:
            if ctype == "iCCP":
                scan.add_issue(ICCP_TOO_LARGE)
            # Oversized fixed-size metadata is flagged by the interpreter as invalid.
        scan.chunks.append(Chunk(ctype, pos, length, crc_ok, payload))
        pos = end + 4
        if ctype == "IEND":
            if pos != total:
                scan.add_issue(DATA_AFTER_IEND)
            scan.complete = not any(
                code in scan.issues for code in (CHUNK_LENGTH_INVALID, CHUNK_TYPE_INVALID, CHUNK_DATA_TRUNCATED)
            )
            return scan


def _base(container: str | None, parser: str) -> dict[str, Any]:
    return {
        "container": container,
        "parser": parser,
        "complete": False,
        "bit_depth": None,
        "color_type": None,
        "color_type_name": None,
        "channels": None,
        "interlace": None,
        "has_alpha_channel": False,
        "palette_entries": None,
        "trns": None,
        "transparency_mechanism": NO_TRANSPARENCY,
        "color_profile": {
            "icc_profile_present": False,
            "icc_profile_name": None,
            "icc_compressed_bytes": None,
            "icc_profile_bytes": None,
            "icc_color_space": None,
            "icc_version": None,
            "srgb_rendering_intent": None,
            "gamma": None,
            "chromaticities": None,
        },
        "animation": {
            "is_animated": False,
            "frame_count": 1,
            "num_plays": None,
            "fctl_chunks": 0,
            "default_image_is_first_frame": None,
            "validated_frames": None,
            "note": None,
        },
        "chunks": None,
        "parse_issues": [],
        "notes": [],
    }


def _icc_header(profile: bytes) -> tuple[str | None, str | None]:
    if len(profile) < 20:
        return None, None
    space = profile[16:20].decode("ascii", "replace").strip() or None
    major, minor = profile[8], profile[9] >> 4
    return space, f"{major}.{minor}"


def _bounded_inflate(blob: bytes, limit: int) -> tuple[bytes | None, str | None]:
    """Inflate at most ``limit`` bytes. Returns (data, None) or (None, issue_code)."""
    try:
        d = zlib.decompressobj()
        out = d.decompress(blob, limit + 1)
    except zlib.error:
        return None, ICCP_INVALID
    if len(out) > limit:
        return None, ICCP_TOO_LARGE
    if not d.eof:
        return None, ICCP_INVALID
    return out, None


def _describe_png(data: bytes) -> dict[str, Any]:
    scan = scan_png_chunks(data)
    rep = _base("PNG", "png_chunks")
    issues = list(scan.issues)

    def issue(code: str) -> None:
        if code not in issues:
            issues.append(code)

    if NOT_PNG_SIGNATURE in issues:
        rep["parse_issues"] = issues
        return rep

    chunks = scan.chunks
    types = [c.type for c in chunks]
    by_type: dict[str, list[Chunk]] = {}
    for c in chunks:
        by_type.setdefault(c.type, []).append(c)

    # IHDR
    color_type = bit_depth = None
    ihdr = by_type.get("IHDR")
    if not ihdr:
        issue(IHDR_MISSING)
    else:
        if types[0] != "IHDR":
            issue(IHDR_NOT_FIRST)
        h = ihdr[0]
        if h.length != 13 or len(h.data) != 13:
            issue(IHDR_INVALID)
        else:
            _w, _h, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(">IIBBBBB", h.data)
            spec = COLOR_TYPES.get(color_type)
            if spec is None:
                issue(IHDR_INVALID)
                color_type_name, channels = None, None
            else:
                color_type_name, channels, depths = spec
                if bit_depth not in depths:
                    issue(INVALID_BIT_DEPTH)
            rep.update({
                "bit_depth": bit_depth,
                # Unsupported raw values (e.g. 5) are reported as IHDR_INVALID, not echoed.
                "color_type": color_type if spec is not None else None,
                "color_type_name": color_type_name,
                "channels": channels,
                "interlace": {0: "none", 1: "adam7"}.get(interlace, "invalid"),
                "has_alpha_channel": color_type in (4, 6),
            })
            if interlace not in (0, 1):
                issue(IHDR_INVALID)

    # PLTE
    plte = by_type.get("PLTE")
    palette_entries = None
    if plte:
        p = plte[0]
        if p.length == 0 or p.length % 3 or p.length > 768:
            issue(PLTE_INVALID)
        else:
            palette_entries = p.length // 3
        rep["palette_entries"] = palette_entries
    elif color_type == 3:
        issue(PLTE_MISSING)

    # tRNS
    trns_chunks = by_type.get("tRNS")
    mechanism = ALPHA_CHANNEL if color_type in (4, 6) else NO_TRANSPARENCY
    if trns_chunks:
        t = trns_chunks[0]
        if color_type in (4, 6):
            issue(TRNS_NOT_ALLOWED)
        elif color_type == 3:
            limit = palette_entries if palette_entries is not None else 256
            if t.length > 256 or t.length > limit or len(t.data) != t.length:
                issue(TRNS_INVALID)
            else:
                values = list(t.data)
                transparent = sum(1 for v in values if v == 0)
                partial = sum(1 for v in values if 0 < v < 255)
                rep["trns"] = {
                    "kind": "palette_alpha",
                    "entries": len(values),
                    "transparent_entries": transparent,
                    "partial_entries": partial,
                    "colour": None,
                }
                mechanism = TRNS_PALETTE
                if transparent + partial == 0:
                    issue(TRNS_ALL_OPAQUE)
        elif color_type in (0, 2):
            want = 2 if color_type == 0 else 6
            if t.length != want or len(t.data) != want:
                issue(TRNS_INVALID)
            else:
                colour = list(struct.unpack(">" + "H" * (want // 2), t.data))
                rep["trns"] = {
                    "kind": "single_colour",
                    "entries": 1,
                    "transparent_entries": None,
                    "partial_entries": 0,
                    "colour": colour,
                }
                mechanism = TRNS_SINGLE_COLOUR
    rep["transparency_mechanism"] = mechanism

    # Colour profile metadata
    cp = rep["color_profile"]
    iccp = by_type.get("iCCP")
    if iccp:
        c = iccp[0]
        cp["icc_profile_present"] = True
        if c.data:
            nul = c.data.find(b"\x00", 0, 80)
            if nul < 1 or len(c.data) < nul + 2 or c.data[nul + 1] != 0:
                issue(ICCP_INVALID)
            else:
                cp["icc_profile_name"] = c.data[:nul].decode("latin-1")
                blob = c.data[nul + 2:]
                cp["icc_compressed_bytes"] = len(blob)
                profile, problem = _bounded_inflate(blob, MAX_ICC_DECOMPRESSED_BYTES)
                if profile is None:
                    issue(problem)
                else:
                    cp["icc_profile_bytes"] = len(profile)
                    cp["icc_color_space"], cp["icc_version"] = _icc_header(profile)
    srgb = by_type.get("sRGB")
    if srgb:
        s = srgb[0]
        if s.length != 1 or len(s.data) != 1 or s.data[0] > 3:
            issue(SRGB_INVALID)
        else:
            cp["srgb_rendering_intent"] = ("perceptual", "relative_colorimetric", "saturation", "absolute_colorimetric")[s.data[0]]
    gama = by_type.get("gAMA")
    if gama:
        g = gama[0]
        if g.length != 4 or len(g.data) != 4:
            issue(GAMA_INVALID)
        else:
            (value,) = struct.unpack(">I", g.data)
            if value == 0:
                issue(GAMA_INVALID)
            else:
                cp["gamma"] = value / 100000
    chrm = by_type.get("cHRM")
    if chrm:
        c = chrm[0]
        if c.length != 32 or len(c.data) != 32:
            issue(CHRM_INVALID)
        else:
            v = [x / 100000 for x in struct.unpack(">8I", c.data)]
            cp["chromaticities"] = {
                "white": [v[0], v[1]], "red": [v[2], v[3]], "green": [v[4], v[5]], "blue": [v[6], v[7]],
            }

    # APNG
    anim = rep["animation"]
    fctl = by_type.get("fcTL", [])
    anim["fctl_chunks"] = len(fctl)
    for f in fctl:
        if f.length != 26 or len(f.data) != 26:
            issue(FCTL_INVALID)
    actl = by_type.get("acTL")
    if actl:
        a = actl[0]
        if a.length != 8 or len(a.data) != 8:
            issue(ACTL_INVALID)
        else:
            num_frames, num_plays = struct.unpack(">II", a.data)
            if num_frames == 0:
                issue(ACTL_INVALID)
            else:
                first_idat = types.index("IDAT") if "IDAT" in types else None
                first_fctl = types.index("fcTL") if "fcTL" in types else None
                default_is_first = first_fctl is not None and first_idat is not None and first_fctl < first_idat
                # A default image outside the animation is an extra, distinct image: even
                # acTL.num_frames == 1 then means two images, only one of which is the default.
                images = num_frames + (0 if default_is_first else 1)
                anim.update({
                    "is_animated": images > 1,
                    "frame_count": num_frames,
                    "num_plays": num_plays,
                    "default_image_is_first_frame": default_is_first,
                })
                if scan.complete and len(fctl) != num_frames:
                    issue(FRAME_COUNT_MISMATCH)
                if images > 1:
                    if default_is_first:
                        anim["note"] = APNG_FIRST_FRAME_NOTE.format(n=num_frames)
                    else:
                        anim["note"] = APNG_SEPARATE_DEFAULT_NOTE.format(n=num_frames)
                    rep["notes"].append(anim["note"])

    if scan.complete and "IDAT" not in types:
        issue(IDAT_MISSING)

    idat = by_type.get("IDAT", [])
    ordered_types = list(dict.fromkeys(types))  # O(n), insertion-ordered
    rep["chunks"] = {
        "count": len(chunks),
        "types": ordered_types,
        "idat_chunks": len(idat),
        "idat_bytes": sum(c.length for c in idat),
        "fdat_chunks": len(by_type.get("fdAT", [])),
        "crc_mismatches": sum(1 for c in chunks if not c.crc_ok),
    }
    if bit_depth == 16:
        rep["notes"].append(
            "16-bit samples are quantised to 8 bits when decoded for alpha metrics; "
            "sub-8-bit alpha differences are not measured."
        )
    rep["complete"] = scan.complete
    rep["parse_issues"] = issues
    return rep


def _describe_pillow(image: Image.Image) -> dict[str, Any]:
    rep = _base(image.format, "pillow_info")
    mode = image.mode
    bands = image.getbands()
    info = image.info
    rep.update({
        "complete": True,
        "bit_depth": _PILLOW_MODE_BITS.get(mode),
        "color_type_name": mode,
        "channels": len(bands),
        "has_alpha_channel": "A" in bands or "a" in bands,
    })
    if "interlace" in info:
        rep["interlace"] = "adam7" if info.get("interlace") else "none"
    elif "progressive" in info or "progression" in info:
        rep["interlace"] = "progressive"
    if mode in ("P", "PA"):
        palette = image.getpalette() or []
        rep["palette_entries"] = len(palette) // 3 if palette else None

    if rep["has_alpha_channel"]:
        mechanism = ALPHA_CHANNEL
    elif "transparency" in info:
        mechanism = PALETTE_TRANSPARENCY if mode in ("P", "1") else COLOUR_KEY
        value = info["transparency"]
        if isinstance(value, (bytes, bytearray)):
            rep["trns"] = {
                "kind": "palette_alpha",
                "entries": len(value),
                "transparent_entries": sum(1 for v in value if v == 0),
                "partial_entries": sum(1 for v in value if 0 < v < 255),
                "colour": None,
            }
        elif isinstance(value, int):
            kind = "palette_index" if mode in ("P", "1") else "single_colour"
            rep["trns"] = {"kind": kind, "entries": 1, "transparent_entries": 1 if kind == "palette_index" else None,
                           "partial_entries": 0, "colour": [value]}
        elif isinstance(value, tuple):
            rep["trns"] = {"kind": "single_colour", "entries": 1, "transparent_entries": None,
                           "partial_entries": 0, "colour": [int(x) for x in value]}
    else:
        mechanism = NO_TRANSPARENCY
    rep["transparency_mechanism"] = mechanism

    icc = info.get("icc_profile")
    cp = rep["color_profile"]
    if icc:
        cp["icc_profile_present"] = True
        cp["icc_profile_bytes"] = len(icc)
        cp["icc_color_space"], cp["icc_version"] = _icc_header(bytes(icc))
    gamma = info.get("gamma")
    if isinstance(gamma, (int, float)):
        cp["gamma"] = float(gamma)

    n = int(getattr(image, "n_frames", 1) or 1)
    if n > 1:
        note = MULTI_FRAME_NOTE.format(fmt=image.format or "image", n=n)
        rep["animation"].update({"is_animated": True, "frame_count": n, "note": note})
        loop = info.get("loop")
        rep["animation"]["num_plays"] = int(loop) if isinstance(loop, int) else None
        rep["notes"].append(note)
    return rep


def describe_source_representation(data: bytes, image: Image.Image | None = None) -> dict[str, Any] | None:
    """Return a deterministic ``source_representation`` dict.

    PNG bytes are parsed with :func:`scan_png_chunks` (works even when the image failed
    to decode). Other formats need a decoded Pillow ``image``; without one, None.
    """
    if bytes(data[:8]) == PNG_SIGNATURE:
        return _describe_png(bytes(data))
    if image is None:
        return None
    return _describe_pillow(image)
