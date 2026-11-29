"""Deterministic EXIF/XMP/text metadata inventory and policy gate.

The inventory is built by walking container structure only (PNG chunks, WebP RIFF chunks,
JPEG markers); pixels are never decoded. Other formats fall back to Pillow ``info``.
Every walk is bounded and never raises on malformed input; problems become stable
``parse_issues`` codes.

Metadata *values* are never copied into reports or attestations (SECURITY.md: no private
metadata in QA output). Only presence, sizes, tag/keyword names, sensitive-category flags
and the EXIF orientation number are reported.

Policies (``METADATA_POLICY`` gate):

``report``   inventory only; the gate passes unless sensitive metadata leaks (see below).
``strip``    the output must carry no EXIF, XMP, IPTC or text/comment metadata. ICC colour
             profiles are colour data, not metadata, and are allowed.
``preserve`` every metadata kind present in the source (``metadata_source``) must still be
             present in the output, and an ICC profile must be kept byte-identical. Without
             a usable source the gate is ``UNVERIFIED`` (never a pass).

Under every policy, output metadata in a fail-by-default sensitive category (GPS, location
text, device serial numbers) fails the gate unless ``allow_sensitive=True``; other
categories (owner identity, timestamps, generation parameters, edit history, maker notes)
are reported and produce warnings. When a source is available, a rotating EXIF orientation
(5-8) that was dropped from a non-square output whose dimensions were not swapped fails
with ``ORIENTATION_LOST`` (the image now displays rotated).
"""

from __future__ import annotations

import hashlib
import io
import re
import struct
import warnings as _warnings
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image

from .png_source import PNG_SIGNATURE, scan_png_chunks
from .safe_image import ImageLoadError, read_input_bounded

REPORT = "report"
STRIP = "strip"
PRESERVE = "preserve"
POLICIES = (REPORT, STRIP, PRESERVE)

# Bounds.
MAX_JPEG_SEGMENTS = 4096
MAX_RIFF_CHUNKS = 4096
MAX_IFD_ENTRIES = 1024
MAX_IFDS = 16
MAX_XMP_SCAN_BYTES = 4 * 1024 * 1024
MAX_TEXT_INFLATE_BYTES = 4 * 1024 * 1024
MAX_TEXT_KEYWORDS = 64

# Sensitive categories.
GPS = "gps"
LOCATION = "location"
DEVICE_SERIAL = "device_serial"
OWNER_IDENTITY = "owner_identity"
TIMESTAMPS = "timestamps"
GENERATION_PARAMETERS = "generation_parameters"
EDIT_HISTORY = "edit_history"
MAKER_NOTE = "maker_note"
FREE_TEXT = "free_text"
CATEGORIES = (GPS, LOCATION, DEVICE_SERIAL, OWNER_IDENTITY, TIMESTAMPS, GENERATION_PARAMETERS, EDIT_HISTORY, MAKER_NOTE, FREE_TEXT)
FAIL_BY_DEFAULT = (GPS, LOCATION, DEVICE_SERIAL)

# Gate codes.
METADATA_OK = "METADATA_OK"
METADATA_NOT_STRIPPED = "METADATA_NOT_STRIPPED"
METADATA_LOST = "METADATA_LOST"
SENSITIVE_METADATA_PRESENT = "SENSITIVE_METADATA_PRESENT"
ORIENTATION_LOST = "ORIENTATION_LOST"
METADATA_SOURCE_NOT_PROVIDED = "METADATA_SOURCE_NOT_PROVIDED"
METADATA_SOURCE_NOT_ACCESSIBLE = "METADATA_SOURCE_NOT_ACCESSIBLE"
# The source exists but is not a recognised image container, or its inventory is
# incomplete (truncated/malformed), so it cannot prove what needed preserving.
METADATA_SOURCE_UNUSABLE = "METADATA_SOURCE_UNUSABLE"
GATE_CODES = (
    METADATA_OK, ORIENTATION_LOST, SENSITIVE_METADATA_PRESENT, METADATA_NOT_STRIPPED, METADATA_LOST,
    METADATA_SOURCE_NOT_PROVIDED, METADATA_SOURCE_NOT_ACCESSIBLE, METADATA_SOURCE_UNUSABLE,
)

# Detail failure codes.
KIND_PRESENT = {"exif": "EXIF_PRESENT", "xmp": "XMP_PRESENT", "iptc": "IPTC_PRESENT", "text": "TEXT_PRESENT"}
KIND_LOST = {"exif": "EXIF_LOST", "xmp": "XMP_LOST", "iptc": "IPTC_LOST", "text": "TEXT_LOST"}
ICC_LOST = "ICC_LOST"
ICC_CHANGED = "ICC_CHANGED"
CATEGORY_PRESENT = {GPS: "GPS_PRESENT", LOCATION: "LOCATION_PRESENT", DEVICE_SERIAL: "DEVICE_SERIAL_PRESENT"}
METADATA_KINDS = ("exif", "xmp", "iptc", "text")

# Parse issue codes.
EXIF_MALFORMED = "EXIF_MALFORMED"
EXIF_IFD_LIMIT = "EXIF_IFD_LIMIT_EXCEEDED"
XMP_TRUNCATED_SCAN = "XMP_SCAN_TRUNCATED"
TEXT_CHUNK_MALFORMED = "TEXT_CHUNK_MALFORMED"
TEXT_INFLATE_FAILED = "TEXT_INFLATE_FAILED"
TEXT_KEYWORD_LIMIT = "TEXT_KEYWORD_LIMIT_EXCEEDED"
JPEG_STRUCTURE_INVALID = "JPEG_STRUCTURE_INVALID"
JPEG_SEGMENT_TRUNCATED = "JPEG_SEGMENT_TRUNCATED"
JPEG_SEGMENT_LIMIT = "JPEG_SEGMENT_LIMIT_EXCEEDED"
RIFF_CHUNK_TRUNCATED = "RIFF_CHUNK_TRUNCATED"
RIFF_CHUNK_LIMIT = "RIFF_CHUNK_LIMIT_EXCEEDED"
PNG_SCAN_INCOMPLETE = "PNG_SCAN_INCOMPLETE"

# EXIF tags (TIFF tag ids).
TAG_EXIF_IFD = 0x8769
TAG_GPS_IFD = 0x8825
TAG_INTEROP_IFD = 0xA005
TAG_ORIENTATION = 0x0112
_EXIF_TAG_CATEGORY = {
    0x013B: OWNER_IDENTITY,  # Artist
    0xA430: OWNER_IDENTITY,  # CameraOwnerName
    0xA431: DEVICE_SERIAL,  # BodySerialNumber
    0xA435: DEVICE_SERIAL,  # LensSerialNumber
    0xA420: DEVICE_SERIAL,  # ImageUniqueID
    0x0132: TIMESTAMPS,  # DateTime
    0x9003: TIMESTAMPS,  # DateTimeOriginal
    0x9004: TIMESTAMPS,  # DateTimeDigitized
    0x927C: MAKER_NOTE,  # MakerNote
    0x9286: FREE_TEXT,  # UserComment
    0x010E: FREE_TEXT,  # ImageDescription
}
_EXIF_TAG_NAMES = {
    0x010E: "ImageDescription", 0x010F: "Make", 0x0110: "Model", 0x0112: "Orientation", 0x0131: "Software",
    0x0132: "DateTime", 0x013B: "Artist", 0x8298: "Copyright", 0x8769: "ExifIFD", 0x8825: "GPSIFD",
    0x9003: "DateTimeOriginal", 0x9004: "DateTimeDigitized", 0x927C: "MakerNote", 0x9286: "UserComment",
    0xA005: "InteropIFD", 0xA420: "ImageUniqueID", 0xA430: "CameraOwnerName", 0xA431: "BodySerialNumber",
    0xA435: "LensSerialNumber",
}

# Sensitive XMP properties keyed by namespace URI (not serialisation prefix): any prefix,
# or the default namespace, bound to one of these URIs is classified the same way.
_NS_EXIF = b"http://ns.adobe.com/exif/1.0/"
_NS_EXIFEX = b"http://cipa.jp/exif/1.0/"
_NS_AUX = b"http://ns.adobe.com/exif/1.0/aux/"
_NS_PHOTOSHOP = b"http://ns.adobe.com/photoshop/1.0/"
_NS_IPTC_CORE = b"http://iptc.org/std/Iptc4xmpCore/1.0/xmlns/"
_NS_IPTC_EXT = b"http://iptc.org/std/Iptc4xmpExt/2008-02-29/"
_NS_DC = b"http://purl.org/dc/elements/1.1/"
_NS_XMP = b"http://ns.adobe.com/xap/1.0/"
_NS_XMP_RIGHTS = b"http://ns.adobe.com/xap/1.0/rights/"
_NS_XMP_MM = b"http://ns.adobe.com/xap/1.0/mm/"
_GPS_PROPS = ("GPSLatitude", "GPSLongitude", "GPSAltitude", "GPSPosition", "GPSDestLatitude", "GPSDestLongitude")
_XMP_PROPERTIES: dict[tuple[bytes, str], str] = {
    **{(_NS_EXIF, n): GPS for n in _GPS_PROPS},
    **{(_NS_EXIFEX, n): GPS for n in _GPS_PROPS},
    (_NS_PHOTOSHOP, "City"): LOCATION, (_NS_PHOTOSHOP, "State"): LOCATION, (_NS_PHOTOSHOP, "Country"): LOCATION,
    (_NS_IPTC_CORE, "Location"): LOCATION, (_NS_IPTC_CORE, "CountryCode"): LOCATION,
    (_NS_IPTC_EXT, "LocationShown"): LOCATION, (_NS_IPTC_EXT, "LocationCreated"): LOCATION,
    (_NS_AUX, "SerialNumber"): DEVICE_SERIAL, (_NS_AUX, "LensSerialNumber"): DEVICE_SERIAL,
    (_NS_EXIFEX, "BodySerialNumber"): DEVICE_SERIAL, (_NS_EXIFEX, "LensSerialNumber"): DEVICE_SERIAL,
    (_NS_AUX, "ImageNumber"): DEVICE_SERIAL, (_NS_EXIF, "ImageUniqueID"): DEVICE_SERIAL,
    (_NS_EXIFEX, "ImageUniqueID"): DEVICE_SERIAL,
    (_NS_DC, "creator"): OWNER_IDENTITY, (_NS_EXIFEX, "CameraOwnerName"): OWNER_IDENTITY,
    (_NS_AUX, "OwnerName"): OWNER_IDENTITY, (_NS_PHOTOSHOP, "AuthorsPosition"): OWNER_IDENTITY,
    (_NS_IPTC_CORE, "CreatorContactInfo"): OWNER_IDENTITY, (_NS_XMP_RIGHTS, "Owner"): OWNER_IDENTITY,
    (_NS_EXIF, "DateTimeOriginal"): TIMESTAMPS, (_NS_EXIF, "DateTimeDigitized"): TIMESTAMPS,
    (_NS_XMP, "CreateDate"): TIMESTAMPS, (_NS_PHOTOSHOP, "DateCreated"): TIMESTAMPS,
    (_NS_XMP_MM, "History"): EDIT_HISTORY, (_NS_PHOTOSHOP, "DocumentAncestors"): EDIT_HISTORY,
    (_NS_XMP_MM, "DerivedFrom"): EDIT_HISTORY, (_NS_XMP_MM, "Ingredients"): EDIT_HISTORY,
}
# Conventional prefixes, used as a fail-closed fallback when a packet uses a property
# without (or with a truncated) namespace declaration.
_CONVENTIONAL_PREFIX = {
    _NS_EXIF: (b"exif",), _NS_EXIFEX: (b"exifEX",), _NS_AUX: (b"aux",), _NS_PHOTOSHOP: (b"photoshop",),
    _NS_IPTC_CORE: (b"Iptc4xmpCore",), _NS_IPTC_EXT: (b"Iptc4xmpExt",), _NS_DC: (b"dc",), _NS_XMP: (b"xmp", b"xap"),
    _NS_XMP_RIGHTS: (b"xmpRights",), _NS_XMP_MM: (b"xmpMM",),
}
_XMP_LOCAL_NAMES = sorted({name for _ns, name in _XMP_PROPERTIES}, key=len, reverse=True)
_XMLNS_DECL = re.compile(rb"""\bxmlns(?::([A-Za-z_][\w.\-]*))?\s*=\s*(?:"([^"]*)"|'([^']*)')""")
# A property use: element (<p:Name / <Name), attribute (p:Name=) or rdf:resource-style token.
_XMP_PROPERTY_USE = re.compile(
    rb"(?:([A-Za-z_][\w.\-]*):|(?<=<))(" + b"|".join(n.encode() for n in _XMP_LOCAL_NAMES) + rb")(?![\w.\-])"
)
_XMP_GENERATION = re.compile(rb"\b(?:sd-metadata|invokeai|comfyui|stable[_ -]?diffusion|dream:prompt)\b", re.IGNORECASE)


_XML_REF = re.compile(rb"&(?:#[xX]([0-9A-Fa-f]{1,8})|#([0-9]{1,10})|(amp|lt|gt|quot|apos));")
_XML_PREDEFINED = {b"amp": "&", b"lt": "<", b"gt": ">", b"quot": '"', b"apos": "'"}


def _xml_attr_value(raw: bytes) -> tuple[bytes, bool]:
    """Resolve an XML attribute value as a parser would (character + predefined entity refs,
    attribute-value whitespace normalisation, surrounding whitespace stripped).

    Returns ``(value, resolved)``; ``resolved`` is False when the value still contains a
    reference we cannot resolve (out-of-range code point, DTD entity, stray ``&``) so the
    caller can fail closed.
    """
    resolved = True

    def sub(m: re.Match[bytes]) -> bytes:
        nonlocal resolved
        try:
            if m.group(1) is not None:
                cp = int(m.group(1), 16)
            elif m.group(2) is not None:
                cp = int(m.group(2))
            else:
                return _XML_PREDEFINED[m.group(3)].encode()
            return chr(cp).encode("utf-8")
        except (ValueError, OverflowError):
            resolved = False
            return m.group(0)

    value = _XML_REF.sub(sub, raw)
    if b"&" in _XML_REF.sub(b"", raw):
        resolved = False
    value = re.sub(rb"[\t\r\n]", b" ", value).strip()
    return value, resolved


def _xmp_scan_categories(blob: bytes) -> set[str]:
    """Classify XMP properties by resolved namespace URI + local name.

    A prefix may be bound to different URIs in different scopes; every binding seen in the
    packet is considered (over-matching fails closed). Unprefixed elements resolve through
    any default-namespace declaration.
    """
    bindings: dict[bytes, set[bytes]] = {}
    unresolved: set[bytes] = set()
    for m in _XMLNS_DECL.finditer(blob):
        prefix = m.group(1) or b""
        raw = m.group(2) if m.group(2) is not None else (m.group(3) or b"")
        uri, resolved = _xml_attr_value(raw)
        bindings.setdefault(prefix, set()).add(uri)
        if not resolved:
            unresolved.add(prefix)
    for uri, prefixes in _CONVENTIONAL_PREFIX.items():
        for prefix in prefixes:
            # Unbound prefix, or bound through a value we could not resolve safely
            # (e.g. a DTD-defined entity): also consider the conventional URI (fail closed).
            if prefix not in bindings or prefix in unresolved:
                bindings.setdefault(prefix, set()).add(uri)
    found: set[str] = set()
    for m in _XMP_PROPERTY_USE.finditer(blob):
        prefix = m.group(1) or b""
        name = m.group(2).decode("ascii")
        for uri in bindings.get(prefix, ()):
            cat = _XMP_PROPERTIES.get((uri, name))
            if cat:
                found.add(cat)
    if _XMP_GENERATION.search(blob):
        found.add(GENERATION_PARAMETERS)
    return found


_TEXT_KEYWORD_CATEGORY = {
    "parameters": GENERATION_PARAMETERS, "prompt": GENERATION_PARAMETERS, "workflow": GENERATION_PARAMETERS,
    "sd-metadata": GENERATION_PARAMETERS, "invokeai_metadata": GENERATION_PARAMETERS, "dream": GENERATION_PARAMETERS,
    "generation_data": GENERATION_PARAMETERS, "negative_prompt": GENERATION_PARAMETERS,
    "author": OWNER_IDENTITY, "artist": OWNER_IDENTITY, "creator": OWNER_IDENTITY, "owner": OWNER_IDENTITY,
    "creation time": TIMESTAMPS, "date": TIMESTAMPS,
    "comment": FREE_TEXT, "com": FREE_TEXT, "description": FREE_TEXT, "title": FREE_TEXT, "disclaimer": FREE_TEXT, "warning": FREE_TEXT,
    "serialnumber": DEVICE_SERIAL, "serial number": DEVICE_SERIAL,
}
# PNG text keywords that actually carry another metadata kind.
_TEXT_KEYWORD_KIND = {
    "xml:com.adobe.xmp": "xmp",
    "raw profile type exif": "exif",
    "raw profile type app1": "exif",
    "raw profile type xmp": "xmp",
    "raw profile type iptc": "iptc",
    "raw profile type 8bim": "iptc",
}


@dataclass
class _Inventory:
    container: str | None
    parser: str
    exif_blobs: list[bytes] = field(default_factory=list)
    exif_opaque: int = 0  # EXIF present but not parseable here (e.g. hex "Raw profile type exif")
    xmp_blobs: list[bytes] = field(default_factory=list)
    iptc_bytes: int = 0
    iptc_count: int = 0
    text_keywords: list[str] = field(default_factory=list)
    # Sensitive categories of *every* text keyword seen, independent of the
    # MAX_TEXT_KEYWORDS report bound (a keyword past the cap must still fail the gate).
    text_categories: set[str] = field(default_factory=set)
    text_bytes: int = 0
    text_count: int = 0
    icc: bytes | None = None
    icc_bytes: int | None = None
    issues: list[str] = field(default_factory=list)
    complete: bool = True

    def issue(self, code: str) -> None:
        if code not in self.issues:
            self.issues.append(code)


# ------------------------------------------------------------------ EXIF (TIFF) walk

def _strip_exif_header(blob: bytes) -> bytes:
    return blob[6:] if blob[:6] == b"Exif\x00\x00" else blob


def parse_exif(blob: bytes) -> dict[str, Any]:
    """Bounded TIFF/EXIF IFD walk. Returns tag ids per IFD, GPS presence and orientation."""
    out: dict[str, Any] = {"tags": [], "gps_tag_count": 0, "orientation": None, "issues": []}
    data = _strip_exif_header(bytes(blob))
    if len(data) < 8 or data[:4] not in (b"II*\x00", b"MM\x00*"):
        out["issues"].append(EXIF_MALFORMED)
        return out
    endian = "<" if data[:2] == b"II" else ">"
    (first,) = struct.unpack(endian + "I", data[4:8])
    tags: list[tuple[str, int]] = []
    queue: list[tuple[str, int]] = [("ifd0", first)]
    seen: set[int] = set()
    ifds = 0
    while queue:
        name, offset = queue.pop(0)
        if offset == 0 or offset in seen:
            continue
        if ifds >= MAX_IFDS:
            out["issues"].append(EXIF_IFD_LIMIT)
            break
        seen.add(offset)
        ifds += 1
        if offset + 2 > len(data):
            out["issues"].append(EXIF_MALFORMED)
            continue
        (count,) = struct.unpack(endian + "H", data[offset:offset + 2])
        if count > MAX_IFD_ENTRIES or offset + 2 + 12 * count > len(data):
            out["issues"].append(EXIF_MALFORMED)
            continue
        for i in range(count):
            entry = data[offset + 2 + 12 * i: offset + 14 + 12 * i]
            tag, typ, n = struct.unpack(endian + "HHI", entry[:8])
            value = entry[8:12]
            tags.append((name, tag))
            if name == "gps":
                out["gps_tag_count"] += 1
            if tag in (TAG_EXIF_IFD, TAG_GPS_IFD, TAG_INTEROP_IFD) and typ in (4, 13) and name in ("ifd0", "exif"):
                (ptr,) = struct.unpack(endian + "I", value)
                queue.append(({TAG_EXIF_IFD: "exif", TAG_GPS_IFD: "gps", TAG_INTEROP_IFD: "interop"}[tag], ptr))
            if tag == TAG_ORIENTATION and name == "ifd0" and typ == 3 and n >= 1:
                (orient,) = struct.unpack(endian + "H", value[:2])
                out["orientation"] = int(orient)
        if name == "ifd0":
            nxt_at = offset + 2 + 12 * count
            if nxt_at + 4 <= len(data):
                (nxt,) = struct.unpack(endian + "I", data[nxt_at:nxt_at + 4])
                queue.append(("ifd1", nxt))
    out["tags"] = tags
    out["issues"] = sorted(set(out["issues"]))
    return out


# ------------------------------------------------------------------ container walks

def _keyword(raw: bytes) -> str:
    text = raw[:79].decode("latin-1", "replace")
    return "".join(ch if ch.isprintable() else "?" for ch in text)


_PNG_METADATA_CHUNKS = frozenset({"eXIf", "iCCP", "tEXt", "zTXt", "iTXt"})


def _png(data: bytes, inv: _Inventory) -> None:
    scan = scan_png_chunks(data)
    if not scan.complete:
        inv.complete = False
        inv.issue(PNG_SCAN_INCOMPLETE)
    for chunk in scan.chunks:
        if chunk.type not in _PNG_METADATA_CHUNKS:
            continue  # never copy pixel/unknown payloads (IDAT can be ~2 GiB)
        payload = data[chunk.offset + 8: chunk.offset + 8 + chunk.length]
        if chunk.type == "eXIf":
            inv.exif_blobs.append(payload)
        elif chunk.type == "iCCP":
            inv.icc_bytes = chunk.length
            inv.icc = hashlib.sha256(payload).digest()  # compressed identity; normalised below when possible
            nul = payload.find(b"\x00")
            if 0 < nul and nul + 2 <= len(payload):
                try:
                    obj = zlib.decompressobj()
                    raw = obj.decompress(payload[nul + 2:], 16 * 1024 * 1024)
                    if obj.eof:
                        inv.icc = raw
                        inv.icc_bytes = len(raw)
                except zlib.error:
                    pass
        elif chunk.type in ("tEXt", "zTXt", "iTXt"):
            _png_text(chunk.type, payload, inv)


def _png_text(ctype: str, payload: bytes, inv: _Inventory) -> None:
    nul = payload.find(b"\x00")
    if nul < 1 or nul > 79:
        inv.issue(TEXT_CHUNK_MALFORMED)
        return
    keyword = _keyword(payload[:nul])
    rest = payload[nul + 1:]
    value: bytes | None = None
    if ctype == "tEXt":
        value = rest
    elif ctype == "zTXt":
        value = _inflate(rest[1:], inv) if rest[:1] == b"\x00" else None
        if rest[:1] != b"\x00":
            inv.issue(TEXT_CHUNK_MALFORMED)
    else:  # iTXt: flag, method, language\0, translated\0, text
        if len(rest) < 2:
            inv.issue(TEXT_CHUNK_MALFORMED)
            return
        flag, method = rest[0], rest[1]
        parts = rest[2:].split(b"\x00", 2)
        if len(parts) < 3:
            inv.issue(TEXT_CHUNK_MALFORMED)
            return
        text = parts[2]
        value = (_inflate(text, inv) if method == 0 else None) if flag else text
    kind = _TEXT_KEYWORD_KIND.get(keyword.lower())
    if kind == "xmp" and value is not None:
        inv.xmp_blobs.append(value)
    elif kind == "exif":
        inv.exif_opaque += 1
    elif kind == "iptc":
        inv.iptc_count += 1
        inv.iptc_bytes += len(payload)
    else:
        _add_text(inv, keyword, len(payload))


def _inflate(blob: bytes, inv: _Inventory) -> bytes | None:
    try:
        obj = zlib.decompressobj()
        out = obj.decompress(blob, MAX_TEXT_INFLATE_BYTES)
        if not obj.eof:
            inv.issue(TEXT_INFLATE_FAILED)
            return None
        return out
    except zlib.error:
        inv.issue(TEXT_INFLATE_FAILED)
        return None


def _add_text(inv: _Inventory, keyword: str, size: int) -> None:
    inv.text_count += 1
    inv.text_bytes += size
    cat = _keyword_category(keyword)
    if cat:
        inv.text_categories.add(cat)
    if len(inv.text_keywords) < MAX_TEXT_KEYWORDS:
        inv.text_keywords.append(keyword)
    else:
        inv.issue(TEXT_KEYWORD_LIMIT)


def _webp(data: bytes, inv: _Inventory) -> None:
    declared = 8 + struct.unpack("<I", data[4:8])[0]
    if declared > len(data):
        inv.issue(RIFF_CHUNK_TRUNCATED)
        inv.complete = False
    pos, total, n = 12, min(len(data), declared), 0
    while pos + 8 <= total:
        if n >= MAX_RIFF_CHUNKS:
            inv.issue(RIFF_CHUNK_LIMIT)
            inv.complete = False
            return
        n += 1
        fourcc = data[pos:pos + 4]
        (size,) = struct.unpack("<I", data[pos + 4:pos + 8])
        start, end = pos + 8, pos + 8 + size
        if end > total:
            inv.issue(RIFF_CHUNK_TRUNCATED)
            inv.complete = False
            return
        payload = data[start:end]
        if fourcc == b"EXIF":
            inv.exif_blobs.append(payload)
        elif fourcc == b"XMP ":
            inv.xmp_blobs.append(payload)
        elif fourcc == b"ICCP":
            inv.icc, inv.icc_bytes = payload, len(payload)
        pos = end + (size & 1)
    if pos < total:
        inv.issue(RIFF_CHUNK_TRUNCATED)
        inv.complete = False


_XMP_JPEG = b"http://ns.adobe.com/xap/1.0/\x00"
_XMP_EXT_JPEG = b"http://ns.adobe.com/xmp/extension/\x00"
_ICC_JPEG = b"ICC_PROFILE\x00"


def _jpeg(data: bytes, inv: _Inventory) -> None:
    pos, total, n = 2, len(data), 0
    icc_parts: list[tuple[int, bytes]] = []
    while True:
        if n >= MAX_JPEG_SEGMENTS:
            inv.issue(JPEG_SEGMENT_LIMIT)
            inv.complete = False
            break
        if pos + 2 > total:
            inv.issue(JPEG_SEGMENT_TRUNCATED)
            inv.complete = False
            break
        if data[pos] != 0xFF:
            inv.issue(JPEG_STRUCTURE_INVALID)
            inv.complete = False
            break
        marker = data[pos + 1]
        if marker == 0xFF:  # fill byte
            pos += 1
            continue
        n += 1
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            pos += 2
            continue
        if marker == 0xD9:  # EOI
            break
        if pos + 4 > total:
            inv.issue(JPEG_SEGMENT_TRUNCATED)
            inv.complete = False
            break
        (length,) = struct.unpack(">H", data[pos + 2:pos + 4])
        if length < 2 or pos + 2 + length > total:
            inv.issue(JPEG_SEGMENT_TRUNCATED)
            inv.complete = False
            break
        payload = data[pos + 4: pos + 2 + length]
        if marker == 0xE1 and payload[:6] == b"Exif\x00\x00":
            inv.exif_blobs.append(payload)
        elif marker == 0xE1 and payload.startswith(_XMP_JPEG):
            inv.xmp_blobs.append(payload[len(_XMP_JPEG):])
        elif marker == 0xE1 and payload.startswith(_XMP_EXT_JPEG):
            inv.xmp_blobs.append(payload[len(_XMP_EXT_JPEG) + 40:])
        elif marker == 0xE2 and payload.startswith(_ICC_JPEG) and len(payload) >= 14:
            icc_parts.append((payload[12], payload[14:]))
        elif marker == 0xED:  # APP13 Photoshop / IPTC
            inv.iptc_count += 1
            inv.iptc_bytes += len(payload)
        elif marker == 0xFE:  # COM
            _add_text(inv, "COM", len(payload))
        if marker == 0xDA:  # start of scan: metadata segments precede image data
            break
        pos += 2 + length
    if icc_parts:
        icc = b"".join(part for _, part in sorted(icc_parts, key=lambda p: p[0]))
        inv.icc, inv.icc_bytes = icc, len(icc)


def _pillow(image: Image.Image, inv: _Inventory) -> None:
    info = image.info
    exif = info.get("exif")
    if isinstance(exif, (bytes, bytearray)) and exif:
        inv.exif_blobs.append(bytes(exif))
    xmp = info.get("xmp") or info.get("XML:com.adobe.xmp")
    if isinstance(xmp, str):
        xmp = xmp.encode("utf-8", "replace")
    if isinstance(xmp, (bytes, bytearray)) and xmp:
        inv.xmp_blobs.append(bytes(xmp))
    comment = info.get("comment")
    if comment:
        _add_text(inv, "comment", len(comment))
    icc = info.get("icc_profile")
    if isinstance(icc, (bytes, bytearray)) and icc:
        inv.icc, inv.icc_bytes = bytes(icc), len(icc)


# ------------------------------------------------------------------ inventory

def _container(data: bytes) -> str | None:
    if data[:8] == PNG_SIGNATURE:
        return "PNG"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 12:
        return "WEBP"
    if data[:2] == b"\xff\xd8":
        return "JPEG"
    return None


def _xmp_categories(blob: bytes, issues: list[str]) -> set[str]:
    if len(blob) > MAX_XMP_SCAN_BYTES:
        if XMP_TRUNCATED_SCAN not in issues:
            issues.append(XMP_TRUNCATED_SCAN)
        blob = blob[:MAX_XMP_SCAN_BYTES]
    return _xmp_scan_categories(blob)


def _keyword_category(keyword: str) -> str | None:
    low = keyword.lower()
    if low in _TEXT_KEYWORD_CATEGORY:
        return _TEXT_KEYWORD_CATEGORY[low]
    if "gps" in low or "latitude" in low or "longitude" in low:
        return GPS
    if "location" in low:
        return LOCATION
    if "serial" in low:
        return DEVICE_SERIAL
    return None


def describe_metadata(data: bytes, image: Image.Image | None = None) -> dict[str, Any]:
    """Deterministic metadata inventory for file bytes. Never raises on malformed input."""
    data = bytes(data)
    container = _container(data)
    if container is not None:
        inv = _Inventory(container, {"PNG": "png_chunks", "WEBP": "riff_chunks", "JPEG": "jpeg_markers"}[container])
        try:
            {"PNG": _png, "WEBP": _webp, "JPEG": _jpeg}[container](data, inv)
        except (struct.error, IndexError, ValueError):  # defensive: walks are bounds-checked
            inv.complete = False
            inv.issue(JPEG_STRUCTURE_INVALID if container == "JPEG" else RIFF_CHUNK_TRUNCATED)
    elif image is not None:
        inv = _Inventory(image.format, "pillow_info")
        _pillow(image, inv)
    else:
        inv = _Inventory(None, "none")
        inv.complete = False

    categories: set[str] = set()
    exif_tags: list[str] = []
    gps_tag_count = 0
    orientation = None
    for blob in inv.exif_blobs:
        parsed = parse_exif(blob)
        for code in parsed["issues"]:
            inv.issue(code)
        gps_tag_count += parsed["gps_tag_count"]
        if orientation is None:
            orientation = parsed["orientation"]
        for ifd, tag in parsed["tags"]:
            label = f"{ifd}:{_EXIF_TAG_NAMES.get(tag, f'0x{tag:04X}')}"
            if label not in exif_tags:
                exif_tags.append(label)
            if tag in _EXIF_TAG_CATEGORY:
                categories.add(_EXIF_TAG_CATEGORY[tag])
    if gps_tag_count:
        categories.add(GPS)
    for blob in inv.xmp_blobs:
        categories |= _xmp_categories(blob, inv.issues)
    categories |= inv.text_categories
    if inv.iptc_count:
        # IPTC IIM payloads routinely hold byline/city/country; treated as owner identity.
        categories.add(OWNER_IDENTITY)

    exif_present = bool(inv.exif_blobs or inv.exif_opaque)
    return {
        "container": inv.container,
        "parser": inv.parser,
        "complete": inv.complete,
        "exif": {
            "present": exif_present,
            "blocks": len(inv.exif_blobs) + inv.exif_opaque,
            "bytes": sum(len(b) for b in inv.exif_blobs),
            "parsed": bool(inv.exif_blobs),
            "tags": exif_tags,
            "gps_present": gps_tag_count > 0,
            "gps_tag_count": gps_tag_count,
            "orientation": orientation,
        },
        "xmp": {
            "present": bool(inv.xmp_blobs),
            "packets": len(inv.xmp_blobs),
            "bytes": sum(len(b) for b in inv.xmp_blobs),
            "gps_present": any(GPS in _xmp_categories(b, []) for b in inv.xmp_blobs),
        },
        "iptc": {"present": inv.iptc_count > 0, "blocks": inv.iptc_count, "bytes": inv.iptc_bytes},
        "text": {"present": inv.text_count > 0, "count": inv.text_count, "bytes": inv.text_bytes, "keywords": list(inv.text_keywords)},
        "icc": {
            "present": inv.icc is not None,
            "bytes": inv.icc_bytes,
            "sha256": hashlib.sha256(inv.icc).hexdigest() if inv.icc is not None else None,
        },
        "sensitive_categories": [c for c in CATEGORIES if c in categories],
        "parse_issues": list(inv.issues),
    }


def kinds_present(inventory: dict[str, Any]) -> list[str]:
    return [kind for kind in METADATA_KINDS if inventory[kind]["present"]]


# ------------------------------------------------------------------ policy

@dataclass
class MetadataPolicyResult:
    policy: str
    status: str  # PASS | FAIL | UNVERIFIED
    code: str
    failure_codes: list[str]
    reason: str
    output: dict[str, Any]
    source: dict[str, Any] | None
    source_path: str | None
    allow_sensitive: bool
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "policy": self.policy,
            "status": self.status,
            "code": self.code,
            "failure_codes": list(self.failure_codes),
            "reason": self.reason,
            "allow_sensitive": self.allow_sensitive,
            "source_path": self.source_path,
            "output": self.output,
            "source": self.source,
            "warnings": list(self.warnings),
        }


def _validate_policy(policy: str) -> str:
    if policy not in POLICIES:
        raise ValueError(f"metadata policy must be one of {', '.join(POLICIES)}; got {policy!r}")
    return policy


def evaluate_metadata_policy(
    output_data: bytes,
    policy: str = REPORT,
    *,
    output_image: Image.Image | None = None,
    output_size: tuple[int, int] | None = None,
    source: str | Path | bytes | None = None,
    allow_sensitive: bool = False,
    max_input_bytes: int | None = None,
) -> MetadataPolicyResult:
    """Apply ``policy`` to the output bytes, comparing against ``source`` when given."""
    policy = _validate_policy(policy)
    out_inv = describe_metadata(output_data, output_image)
    if output_size is None and output_image is not None:
        output_size = output_image.size
    src_inv: dict[str, Any] | None = None
    src_size: tuple[int, int] | None = None
    source_path: str | None = None
    source_problem: str | None = None
    if source is not None:
        if isinstance(source, (bytes, bytearray)):
            src_data: bytes | None = bytes(source)
        else:
            path = Path(source)
            source_path = str(path)
            try:
                src_data = read_input_bounded(path, max_input_bytes) if path.exists() and path.is_file() else None
            except ImageLoadError:  # INPUT_TOO_LARGE: refused before buffering
                src_data = None
            except OSError:  # permissions, removed between check and read, I/O errors
                src_data = None
        if src_data is None:
            source_problem = METADATA_SOURCE_NOT_ACCESSIBLE
        else:
            src_image = None
            try:
                with _warnings.catch_warnings():
                    _warnings.simplefilter("ignore")
                    src_image = Image.open(io.BytesIO(src_data))
                    src_size = src_image.size  # header only; pixels are not decoded
            except Exception:  # noqa: BLE001 - metadata is container-level; undecodable sources still inventory
                src_image = None
            src_inv = describe_metadata(src_data, src_image)
            if src_inv["parser"] == "none" or not src_inv["complete"]:
                source_problem = METADATA_SOURCE_UNUSABLE

    failures: list[str] = []
    warnings: list[str] = []
    unverified: str | None = None

    present = kinds_present(out_inv)
    if policy == STRIP:
        failures += [KIND_PRESENT[k] for k in present]
    if policy == PRESERVE:
        if src_inv is None:
            unverified = source_problem or METADATA_SOURCE_NOT_PROVIDED
        else:
            if source_problem:
                # Unrecognised/incomplete inventory is not evidence that nothing needed preserving.
                unverified = source_problem
            failures += [KIND_LOST[k] for k in kinds_present(src_inv) if not out_inv[k]["present"]]
            if src_inv["icc"]["present"]:
                if not out_inv["icc"]["present"]:
                    failures.append(ICC_LOST)
                elif src_inv["icc"]["sha256"] != out_inv["icc"]["sha256"]:
                    failures.append(ICC_CHANGED)
    elif src_inv is not None and src_inv["icc"]["present"] and not out_inv["icc"]["present"]:
        warnings.append("Source ICC profile was dropped from the output (ICC_LOST); colours may shift unless the pixels were converted to sRGB deliberately.")
    if policy != PRESERVE and source_problem:
        warnings.append(f"Metadata source not usable ({source_problem}); output inventory only.")

    leaked = [c for c in out_inv["sensitive_categories"] if c in FAIL_BY_DEFAULT]
    if leaked and not allow_sensitive:
        failures += [CATEGORY_PRESENT[c] for c in leaked]
    elif leaked:
        warnings.append("Sensitive metadata allowed by configuration: " + ", ".join(leaked))
    soft = [c for c in out_inv["sensitive_categories"] if c not in FAIL_BY_DEFAULT]
    if soft:
        warnings.append("Output metadata contains: " + ", ".join(soft) + " (reported, not failed)")

    if src_inv is not None:
        src_orient = src_inv["exif"]["orientation"]
        out_orient = out_inv["exif"]["orientation"]
        if src_orient not in (None, 1) and out_orient in (None, 1):
            rotates = src_orient in (5, 6, 7, 8)
            if rotates and src_size and output_size and src_size[0] != src_size[1] and tuple(output_size) == tuple(src_size):
                failures.append(ORIENTATION_LOST)
            elif policy == PRESERVE and out_orient is None and "EXIF_LOST" not in failures:
                failures.append(ORIENTATION_LOST)
            else:
                warnings.append(
                    f"Source EXIF orientation {src_orient} is not carried by the output; check the pixels were transposed."
                )

    failures = list(dict.fromkeys(failures))
    if failures:
        status = "FAIL"
        if ORIENTATION_LOST in failures:
            code = ORIENTATION_LOST
        elif any(f in CATEGORY_PRESENT.values() for f in failures):
            code = SENSITIVE_METADATA_PRESENT
        elif any(f in KIND_PRESENT.values() for f in failures):
            code = METADATA_NOT_STRIPPED
        else:
            code = METADATA_LOST
        reason = f"Metadata policy '{policy}' failed: " + ", ".join(failures)
    elif unverified:
        status, code = "UNVERIFIED", unverified
        reason = (
            "Metadata policy 'preserve' needs the pre-edit source; "
            + {
                METADATA_SOURCE_NOT_PROVIDED: "none was supplied",
                METADATA_SOURCE_NOT_ACCESSIBLE: "the source is not accessible",
                METADATA_SOURCE_UNUSABLE: "the source is not a recognised image or its metadata could not be fully inventoried",
            }[unverified]
            + ", so preservation is unverified"
        )
    else:
        status, code = "PASS", METADATA_OK
        summary = ", ".join(present) if present else "no EXIF/XMP/IPTC/text metadata"
        reason = f"Metadata policy '{policy}' satisfied ({summary})"
    return MetadataPolicyResult(
        policy=policy, status=status, code=code, failure_codes=failures, reason=reason,
        output=out_inv, source=src_inv, source_path=source_path, allow_sensitive=allow_sensitive, warnings=warnings,
    )

