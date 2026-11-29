"""EXIF/XMP/IPTC/text metadata inventory and METADATA_POLICY gate (plus ICC preservation).

Every image is generated in-code; no binary fixtures.
"""

from __future__ import annotations

import io
import json
import struct
import zlib
from pathlib import Path

import pytest
from PIL import Image, ImageCms, PngImagePlugin

from tests.test_animation import SCHEMA, _check, _cutout, _good_apng, main_args
from transparency_assurance import metadata_policy as mp
from transparency_assurance.metadata_policy import describe_metadata, evaluate_metadata_policy, parse_exif
from transparency_assurance.repair import boundary_connected_flat_repair
from transparency_assurance.validator import METADATA_POLICY_GATE, inspect_asset, report_without_asset_bytes

CONTRACT = json.loads((Path(__file__).resolve().parents[1] / "schemas" / "asset-contract.schema.json").read_text())

XMP_GPS = (
    b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
    b'<rdf:Description xmlns:exif="http://ns.adobe.com/exif/1.0/" exif:GPSLatitude="31,57.0S" '
    b'exif:GPSLongitude="115,51.0E"/></rdf:RDF></x:xmpmeta>'
)
XMP_PLAIN = (
    b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
    b'<rdf:Description xmlns:xmp="http://ns.adobe.com/xap/1.0/" xmp:CreatorTool="Studio"/></rdf:RDF></x:xmpmeta>'
)
SECRET = "SN-SECRET-4242"


# ---------------------------------------------------------------- helpers

def _exif(*, gps: bool = False, serial: bool = False, orientation: int | None = None, artist: bool = False,
          make: bool = True) -> bytes:
    ex = Image.Exif()
    if make:
        ex[0x010F] = "CamCo"
    if orientation is not None:
        ex[0x0112] = orientation
    if artist:
        ex[0x013B] = "Jane Doe"
    if gps:
        ex.get_ifd(0x8825)[2] = (31.0, 57.0, 0.0)
        ex.get_ifd(0x8825)[1] = "S"
    if serial:
        ex.get_ifd(0x8769)[0xA431] = SECRET
    return ex.tobytes()


def _png(im: Image.Image | None = None, *, exif: bytes | None = None, texts=(), itxt=(), icc: bytes | None = None) -> bytes:
    im = im or _cutout()
    info = PngImagePlugin.PngInfo()
    for key, value in texts:
        info.add_text(key, value)
    for key, value in itxt:
        info.add_itxt(key, value, zip=True)
    kw = {"pnginfo": info}
    if exif is not None:
        kw["exif"] = exif
    if icc is not None:
        kw["icc_profile"] = icc
    buf = io.BytesIO()
    im.save(buf, "PNG", **kw)
    return buf.getvalue()


def _webp(im: Image.Image | None = None, **kw) -> bytes:
    buf = io.BytesIO()
    (im or _cutout()).save(buf, "WEBP", lossless=True, **kw)
    return buf.getvalue()


def _jpeg(im: Image.Image | None = None, **kw) -> bytes:
    buf = io.BytesIO()
    (im or _cutout()).convert("RGB").save(buf, "JPEG", quality=90, **kw)
    return buf.getvalue()


def _write(tmp_path: Path, data: bytes, name: str = "out.png") -> Path:
    p = tmp_path / name
    p.write_bytes(data)
    return p


def _icc() -> bytes:
    return ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()


def _other_icc() -> bytes:
    return ImageCms.ImageCmsProfile(ImageCms.createProfile("LAB")).tobytes()


def _app_segment(marker: int, payload: bytes) -> bytes:
    return bytes([0xFF, marker]) + struct.pack(">H", len(payload) + 2) + payload


def _inject_jpeg(data: bytes, *segments: bytes) -> bytes:
    return data[:2] + b"".join(segments) + data[2:]


def _png_chunk(ctype: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", zlib.crc32(ctype + payload) & 0xFFFFFFFF)


def _inject_png(data: bytes, *chunks: bytes) -> bytes:
    # after IHDR (8 sig + 25 IHDR)
    return data[:33] + b"".join(chunks) + data[33:]


# ---------------------------------------------------------------- inventory: clean files

@pytest.mark.parametrize("encode,container,parser", [
    (lambda: _png(), "PNG", "png_chunks"),
    (lambda: _webp(), "WEBP", "riff_chunks"),
    (lambda: _jpeg(), "JPEG", "jpeg_markers"),
])
def test_clean_files_have_no_metadata(encode, container, parser):
    inv = describe_metadata(encode())
    assert inv["container"] == container and inv["parser"] == parser and inv["complete"] is True
    assert mp.kinds_present(inv) == []
    assert inv["sensitive_categories"] == [] and inv["parse_issues"] == []
    assert inv["icc"] == {"present": False, "bytes": None, "sha256": None}


def test_clean_png_is_compliant_and_gate_passes(tmp_path):
    report = inspect_asset(_write(tmp_path, _png()))
    gate = report["gates"][METADATA_POLICY_GATE]
    assert gate["status"] == "PASS" and gate["metrics"]["metadata_code"] == mp.METADATA_OK
    assert gate["metrics"]["policy"] == "report" and gate["metrics"]["output_kinds"] == []
    assert report["metadata"]["source"] is None
    assert report["target_compliant"] is True
    _check(report, SCHEMA)


# ---------------------------------------------------------------- inventory: EXIF per container

@pytest.mark.parametrize("encode", [
    lambda e: _png(exif=e),
    lambda e: _webp(exif=e),
    lambda e: _jpeg(exif=e),
])
def test_exif_detected_with_gps_and_serial(encode):
    inv = describe_metadata(encode(_exif(gps=True, serial=True, orientation=6)))
    exif = inv["exif"]
    assert exif["present"] and exif["parsed"] and exif["blocks"] == 1 and exif["bytes"] > 0
    assert exif["gps_present"] and exif["gps_tag_count"] == 2
    assert exif["orientation"] == 6
    assert "ifd0:Make" in exif["tags"] and "exif:BodySerialNumber" in exif["tags"] and "ifd0:GPSIFD" in exif["tags"]
    assert inv["sensitive_categories"][:2] == ["gps", "device_serial"]


def test_exif_values_never_leak_into_report(tmp_path):
    report = inspect_asset(_write(tmp_path, _png(exif=_exif(serial=True, artist=True), texts=[("Author", "Jane Doe")])),
                           allow_sensitive_metadata=True)
    blob = json.dumps(report)
    assert SECRET not in blob and "Jane Doe" not in blob and "CamCo" not in blob
    assert "owner_identity" in report["metadata"]["output"]["sensitive_categories"]


def test_exif_without_gps_has_no_gps_flag():
    inv = describe_metadata(_png(exif=_exif()))
    assert inv["exif"]["present"] and not inv["exif"]["gps_present"] and inv["sensitive_categories"] == []


def test_exif_artist_and_timestamps_categories():
    ex = Image.Exif()
    ex[0x013B] = "x"
    ex[0x0132] = "2026:11:29 10:00:00"
    ex.get_ifd(0x8769)[0x927C] = b"maker"
    inv = describe_metadata(_png(exif=ex.tobytes()))
    assert inv["sensitive_categories"] == ["owner_identity", "timestamps", "maker_note"]


def test_png_exif_with_exif_header_prefix():
    raw = _exif(gps=True)
    tiff = raw[6:] if raw.startswith(b"Exif\x00\x00") else raw
    data = _inject_png(_png(), _png_chunk(b"eXIf", b"Exif\x00\x00" + tiff))
    assert describe_metadata(_inject_png(_png(), _png_chunk(b"eXIf", tiff)))["exif"]["gps_present"]
    inv = describe_metadata(data)
    assert inv["exif"]["gps_present"] and inv["parse_issues"] == []


def test_big_endian_exif_parsed():
    # Hand-built MM TIFF: IFD0 with Orientation=8 and a GPS IFD pointer with one entry.
    ifd0 = struct.pack(">H", 2) + struct.pack(">HHI", 0x0112, 3, 1) + struct.pack(">HH", 8, 0)
    ifd0 += struct.pack(">HHII", 0x8825, 4, 1, 8 + 2 + 24 + 4) + struct.pack(">I", 0)
    gps = struct.pack(">H", 1) + struct.pack(">HHI", 1, 2, 2) + b"N\x00\x00\x00" + struct.pack(">I", 0)
    tiff = b"MM\x00*" + struct.pack(">I", 8) + ifd0 + gps
    parsed = parse_exif(tiff)
    assert parsed["orientation"] == 8 and parsed["gps_tag_count"] == 1 and parsed["issues"] == []


@pytest.mark.parametrize("blob", [
    b"", b"Exif\x00\x00", b"XX*\x00\x08\x00\x00\x00", b"II*\x00\xff\xff\x00\x00",
    b"II*\x00\x08\x00\x00\x00\xff\xff", b"II*\x00\x08\x00\x00\x00\x02\x00" + b"\x00" * 5,
])
def test_malformed_exif_never_raises(blob):
    parsed = parse_exif(blob)
    assert mp.EXIF_MALFORMED in parsed["issues"]


def test_exif_ifd_loop_is_bounded():
    # IFD0 whose next-IFD pointer points to itself; ExifIFD pointing to IFD0.
    ifd0 = struct.pack("<H", 1) + struct.pack("<HHII", 0x8769, 4, 1, 8) + struct.pack("<I", 8)
    parsed = parse_exif(b"II*\x00" + struct.pack("<I", 8) + ifd0)
    assert parsed["tags"] == [("ifd0", 0x8769)] and parsed["issues"] == []


def test_exif_huge_entry_count_rejected():
    tiff = b"II*\x00" + struct.pack("<I", 8) + struct.pack("<H", 60000) + b"\x00" * 64
    assert parse_exif(tiff)["issues"] == [mp.EXIF_MALFORMED]


# ---------------------------------------------------------------- inventory: XMP / text / IPTC

def test_png_itxt_xmp_detected_with_gps():
    inv = describe_metadata(_png(itxt=[("XML:com.adobe.xmp", XMP_GPS.decode())]))
    assert inv["xmp"]["present"] and inv["xmp"]["packets"] == 1 and inv["xmp"]["gps_present"]
    assert not inv["text"]["present"]  # XMP iTXt is not counted as text
    assert inv["sensitive_categories"] == ["gps"]


def test_png_uncompressed_itxt_xmp():
    payload = b"XML:com.adobe.xmp\x00\x00\x00\x00\x00" + XMP_PLAIN
    inv = describe_metadata(_inject_png(_png(), _png_chunk(b"iTXt", payload)))
    assert inv["xmp"]["present"] and not inv["xmp"]["gps_present"] and inv["sensitive_categories"] == []


@pytest.mark.parametrize("encode", [lambda x: _webp(xmp=x), lambda x: _jpeg(xmp=x)])
def test_webp_and_jpeg_xmp(encode):
    inv = describe_metadata(encode(XMP_GPS))
    assert inv["xmp"]["present"] and inv["xmp"]["gps_present"] and "gps" in inv["sensitive_categories"]


def test_jpeg_extended_xmp_counted():
    seg = _app_segment(0xE1, b"http://ns.adobe.com/xmp/extension/\x00" + b"0" * 32 + b"\x00" * 8 + XMP_GPS)
    inv = describe_metadata(_inject_jpeg(_jpeg(), seg))
    assert inv["xmp"]["packets"] == 1 and inv["xmp"]["gps_present"]


@pytest.mark.parametrize("keyword,category", [
    ("parameters", "generation_parameters"), ("prompt", "generation_parameters"), ("workflow", "generation_parameters"),
    ("Author", "owner_identity"), ("Creation Time", "timestamps"), ("Comment", "free_text"),
    ("GPSPosition", "gps"), ("Location", "location"), ("Camera Serial", "device_serial"),
])
def test_png_text_keyword_categories(keyword, category):
    inv = describe_metadata(_png(texts=[(keyword, "value")]))
    assert inv["text"] == {"present": True, "count": 1, "bytes": len(keyword) + 1 + 5, "keywords": [keyword]}
    assert inv["sensitive_categories"] == [category]


def test_png_unknown_text_keyword_has_no_category():
    inv = describe_metadata(_png(texts=[("Software", "Studio 1.0")]))
    assert inv["text"]["keywords"] == ["Software"] and inv["sensitive_categories"] == []


def test_png_ztxt_and_compressed_itxt_text():
    info = PngImagePlugin.PngInfo()
    info.add_text("Comment", "hello", zip=True)
    info.add_itxt("Title", "t", zip=True)
    buf = io.BytesIO()
    _cutout().save(buf, "PNG", pnginfo=info)
    inv = describe_metadata(buf.getvalue())
    assert inv["text"]["keywords"] == ["Comment", "Title"] and inv["parse_issues"] == []


@pytest.mark.parametrize("payload,code", [
    (b"nokeyword", mp.TEXT_CHUNK_MALFORMED),
    (b"\x00empty", mp.TEXT_CHUNK_MALFORMED),
    (b"K" * 80 + b"\x00v", mp.TEXT_CHUNK_MALFORMED),
])
def test_malformed_text_chunks(payload, code):
    inv = describe_metadata(_inject_png(_png(), _png_chunk(b"tEXt", payload)))
    assert code in inv["parse_issues"] and inv["text"]["count"] == 0


def test_ztxt_bad_stream_and_bomb_bounded():
    bad = _png_chunk(b"zTXt", b"Comment\x00\x00not-zlib")
    bomb = _png_chunk(b"iTXt", b"XML:com.adobe.xmp\x00\x01\x00\x00\x00" + zlib.compress(b"\x00" * (mp.MAX_TEXT_INFLATE_BYTES + 10)))
    inv = describe_metadata(_inject_png(_png(), bad, bomb))
    assert mp.TEXT_INFLATE_FAILED in inv["parse_issues"]
    assert inv["xmp"]["present"] is False  # unbounded packet not kept


def test_legacy_raw_profile_keywords():
    inv = describe_metadata(_png(texts=[("Raw profile type exif", "\nexif\n 4\n00000000")], itxt=[("Raw profile type iptc", "x")]))
    assert inv["exif"]["present"] and not inv["exif"]["parsed"] and inv["exif"]["blocks"] == 1
    assert inv["iptc"]["present"] and not inv["text"]["present"]


def test_text_keyword_list_is_bounded():
    inv = describe_metadata(_png(texts=[(f"k{i}", "v") for i in range(mp.MAX_TEXT_KEYWORDS + 5)]))
    assert inv["text"]["count"] == mp.MAX_TEXT_KEYWORDS + 5
    assert len(inv["text"]["keywords"]) == mp.MAX_TEXT_KEYWORDS
    assert mp.TEXT_KEYWORD_LIMIT in inv["parse_issues"]


def test_keyword_control_chars_sanitised():
    inv = describe_metadata(_inject_png(_png(), _png_chunk(b"tEXt", b"a\x07b\x00v")))
    assert inv["text"]["keywords"] == ["a?b"]


def test_jpeg_comment_and_iptc():
    data = _inject_jpeg(_jpeg(comment=b"note"), _app_segment(0xED, b"Photoshop 3.0\x008BIM\x04\x04\x00\x00\x00\x00\x00\x00"))
    inv = describe_metadata(data)
    assert inv["text"]["keywords"] == ["COM"] and inv["iptc"]["present"] and inv["iptc"]["blocks"] == 1
    assert inv["sensitive_categories"] == ["owner_identity", "free_text"]


def test_gif_falls_back_to_pillow_info():
    buf = io.BytesIO()
    _cutout().convert("P").save(buf, "GIF", comment=b"hello")
    data = buf.getvalue()
    inv = describe_metadata(data, Image.open(io.BytesIO(data)))
    assert inv["parser"] == "pillow_info" and inv["container"] == "GIF" and inv["text"]["keywords"] == ["comment"]


def test_unknown_bytes_without_image():
    inv = describe_metadata(b"not an image")
    assert inv["parser"] == "none" and inv["complete"] is False and mp.kinds_present(inv) == []


# ---------------------------------------------------------------- inventory: malformed containers

@pytest.mark.parametrize("cut", [10, 20, 40, 60])
def test_truncated_png_scan_incomplete(cut):
    data = _png(exif=_exif(gps=True))
    inv = describe_metadata(data[:cut])
    assert inv["complete"] is False and mp.PNG_SCAN_INCOMPLETE in inv["parse_issues"]


@pytest.mark.parametrize("mutate,code", [
    (lambda d: d[:-3], mp.RIFF_CHUNK_TRUNCATED),
    (lambda d: d[:16] + struct.pack("<I", 2**30) + d[20:], mp.RIFF_CHUNK_TRUNCATED),
    (lambda d: d[:4] + struct.pack("<I", len(d) + 100) + d[8:], mp.RIFF_CHUNK_TRUNCATED),
])
def test_truncated_webp(mutate, code):
    inv = describe_metadata(mutate(_webp(exif=_exif())))
    assert inv["complete"] is False and code in inv["parse_issues"]


@pytest.mark.parametrize("mutate,code", [
    (lambda d: d[:2] + b"\x00" + d[3:], mp.JPEG_STRUCTURE_INVALID),
    (lambda d: d[:5], mp.JPEG_SEGMENT_TRUNCATED),
    (lambda d: d[:2] + b"\xff\xe1\xff\xff" + b"\x00" * 10, mp.JPEG_SEGMENT_TRUNCATED),
    (lambda d: d[:2] + b"\xff\xe1\x00\x01" + d[2:], mp.JPEG_SEGMENT_TRUNCATED),
])
def test_malformed_jpeg(mutate, code):
    inv = describe_metadata(mutate(_jpeg(exif=_exif())))
    assert inv["complete"] is False and code in inv["parse_issues"]


def test_jpeg_segment_limit():
    segs = b"".join(_app_segment(0xE5, b"x") for _ in range(mp.MAX_JPEG_SEGMENTS + 1))
    inv = describe_metadata(_inject_jpeg(_jpeg(), segs))
    assert mp.JPEG_SEGMENT_LIMIT in inv["parse_issues"]


def test_inventory_is_deterministic():
    data = _png(exif=_exif(gps=True, serial=True), texts=[("parameters", "x")], itxt=[("XML:com.adobe.xmp", XMP_GPS.decode())])
    assert describe_metadata(data) == describe_metadata(data)


# ---------------------------------------------------------------- policy: report

def test_report_policy_gps_fails_by_default(tmp_path):
    report = inspect_asset(_write(tmp_path, _png(exif=_exif(gps=True))))
    gate = report["gates"][METADATA_POLICY_GATE]
    assert gate["status"] == "FAIL" and gate["metrics"]["metadata_code"] == mp.SENSITIVE_METADATA_PRESENT
    assert gate["metrics"]["failure_codes"] == ["GPS_PRESENT"]
    assert report["target_compliant"] is False and report["capability_state"] == "FAILED_QA_REPAIRABLE"
    _check(report, SCHEMA)


@pytest.mark.parametrize("data,codes", [
    (lambda: _png(itxt=[("XML:com.adobe.xmp", XMP_GPS.decode())]), ["GPS_PRESENT"]),
    (lambda: _png(exif=_exif(serial=True)), ["DEVICE_SERIAL_PRESENT"]),
    (lambda: _png(texts=[("Location", "Perth")]), ["LOCATION_PRESENT"]),
    (lambda: _webp(exif=_exif(gps=True, serial=True)), ["GPS_PRESENT", "DEVICE_SERIAL_PRESENT"]),
    (lambda: _jpeg(xmp=XMP_GPS), ["GPS_PRESENT"]),
])
def test_report_policy_sensitive_leaks(data, codes):
    result = evaluate_metadata_policy(data())
    assert result.status == "FAIL" and result.code == mp.SENSITIVE_METADATA_PRESENT and result.failure_codes == codes


def test_allow_sensitive_turns_leak_into_warning(tmp_path):
    report = inspect_asset(_write(tmp_path, _png(exif=_exif(gps=True))), allow_sensitive_metadata=True)
    assert report["gates"][METADATA_POLICY_GATE]["status"] == "PASS"
    assert any("Sensitive metadata allowed" in w for w in report["warnings"])
    assert report["metadata"]["allow_sensitive"] is True and report["target_compliant"] is True


def test_report_policy_soft_categories_warn_only(tmp_path):
    report = inspect_asset(_write(tmp_path, _png(texts=[("parameters", "a cat"), ("Author", "me")])))
    gate = report["gates"][METADATA_POLICY_GATE]
    assert gate["status"] == "PASS" and gate["metrics"]["output_kinds"] == ["text"]
    assert any("generation_parameters" in w and "owner_identity" in w for w in report["warnings"])
    assert report["target_compliant"] is True


# ---------------------------------------------------------------- policy: strip

def test_strip_clean_output_passes(tmp_path):
    report = inspect_asset(_write(tmp_path, _png(icc=_icc())), metadata_policy="strip")
    gate = report["gates"][METADATA_POLICY_GATE]
    assert gate["status"] == "PASS" and gate["metrics"]["icc_present"] is True  # ICC is colour data
    assert report["target_compliant"] is True


@pytest.mark.parametrize("data,codes", [
    (lambda: _png(exif=_exif()), ["EXIF_PRESENT"]),
    (lambda: _png(itxt=[("XML:com.adobe.xmp", XMP_PLAIN.decode())]), ["XMP_PRESENT"]),
    (lambda: _png(texts=[("Software", "x")]), ["TEXT_PRESENT"]),
    (lambda: _inject_jpeg(_jpeg(), _app_segment(0xED, b"Photoshop 3.0\x00")), ["IPTC_PRESENT"]),
    (lambda: _webp(exif=_exif(), xmp=XMP_PLAIN), ["EXIF_PRESENT", "XMP_PRESENT"]),
    (lambda: _jpeg(comment=b"c"), ["TEXT_PRESENT"]),
])
def test_strip_detects_remaining_metadata(data, codes):
    result = evaluate_metadata_policy(data(), "strip")
    assert result.status == "FAIL" and result.code == mp.METADATA_NOT_STRIPPED and result.failure_codes == codes


def test_strip_with_gps_reports_sensitive_code_first():
    result = evaluate_metadata_policy(_png(exif=_exif(gps=True)), "strip")
    assert result.code == mp.SENSITIVE_METADATA_PRESENT and result.failure_codes == ["EXIF_PRESENT", "GPS_PRESENT"]


def test_strip_from_gps_source_passes(tmp_path):
    src = _write(tmp_path, _jpeg(exif=_exif(gps=True)), "src.jpg")
    report = inspect_asset(_write(tmp_path, _png()), metadata_policy="strip", metadata_source=src)
    assert report["gates"][METADATA_POLICY_GATE]["status"] == "PASS"
    assert report["metadata"]["source"]["exif"]["gps_present"] is True
    assert report["metadata"]["source_path"] == str(src)
    assert "EDIT_PRESERVE_ALPHA" not in report["gates"]  # --metadata-source does not imply an alpha diff
    _check(report, SCHEMA)


# ---------------------------------------------------------------- policy: preserve

def test_preserve_without_source_is_unverified(tmp_path):
    report = inspect_asset(_write(tmp_path, _png()), metadata_policy="preserve")
    gate = report["gates"][METADATA_POLICY_GATE]
    assert gate["status"] == "UNVERIFIED" and gate["metrics"]["metadata_code"] == mp.METADATA_SOURCE_NOT_PROVIDED
    assert report["target_compliant"] is False and report["capability_state"] == "METADATA_POLICY_UNVERIFIED"
    _check(report, SCHEMA)


def test_preserve_missing_source_file_is_unverified(tmp_path):
    report = inspect_asset(_write(tmp_path, _png()), metadata_policy="preserve", metadata_source=tmp_path / "nope.png")
    assert report["metadata"]["code"] == mp.METADATA_SOURCE_NOT_ACCESSIBLE and report["target_compliant"] is False


def test_preserve_all_kept_passes(tmp_path):
    kw = dict(exif=_exif(), texts=[("Software", "x")], itxt=[("XML:com.adobe.xmp", XMP_PLAIN.decode())], icc=_icc())
    src = _write(tmp_path, _png(**kw), "src.png")
    report = inspect_asset(_write(tmp_path, _png(**kw)), metadata_policy="preserve", metadata_source=src)
    assert report["gates"][METADATA_POLICY_GATE]["status"] == "PASS"
    assert report["target_compliant"] is True


@pytest.mark.parametrize("out_kw,codes", [
    (dict(texts=[("Software", "x")], itxt=[("XML:com.adobe.xmp", XMP_PLAIN.decode())], icc=None), ["EXIF_LOST"]),
    (dict(exif=_exif(), texts=[("Software", "x")], icc=None), ["XMP_LOST"]),
    (dict(exif=_exif(), itxt=[("XML:com.adobe.xmp", XMP_PLAIN.decode())], icc=None), ["TEXT_LOST"]),
    (dict(icc=None), ["EXIF_LOST", "XMP_LOST", "TEXT_LOST"]),
])
def test_preserve_detects_loss(out_kw, codes):
    src = _png(exif=_exif(), texts=[("Software", "x")], itxt=[("XML:com.adobe.xmp", XMP_PLAIN.decode())])
    result = evaluate_metadata_policy(_png(**out_kw), "preserve", source=src)
    assert result.status == "FAIL" and result.code == mp.METADATA_LOST and result.failure_codes == codes


def test_preserve_cross_container_png_to_webp():
    src = _png(exif=_exif(), itxt=[("XML:com.adobe.xmp", XMP_PLAIN.decode())])
    assert evaluate_metadata_policy(_webp(exif=_exif(), xmp=XMP_PLAIN), "preserve", source=src).status == "PASS"
    assert evaluate_metadata_policy(_webp(exif=_exif()), "preserve", source=src).failure_codes == ["XMP_LOST"]


def test_preserve_still_fails_on_gps_unless_allowed():
    src = _png(exif=_exif(gps=True))
    out = _png(exif=_exif(gps=True))
    assert evaluate_metadata_policy(out, "preserve", source=src).failure_codes == ["GPS_PRESENT"]
    assert evaluate_metadata_policy(out, "preserve", source=src, allow_sensitive=True).status == "PASS"


def test_unsupported_policy_rejected():
    with pytest.raises(ValueError):
        evaluate_metadata_policy(_png(), "keep")


# ---------------------------------------------------------------- orientation

def _wide() -> Image.Image:
    im = Image.new("RGBA", (64, 32), (0, 0, 0, 0))
    im.paste((200, 30, 30, 255), (16, 8, 48, 24))
    return im


@pytest.mark.parametrize("policy", ["report", "strip"])
def test_orientation_dropped_without_rotation_fails(policy):
    src = _jpeg(_wide(), exif=_exif(orientation=6))
    result = evaluate_metadata_policy(_png(_wide()), policy, output_size=(64, 32), source=src)
    assert result.status == "FAIL" and result.code == mp.ORIENTATION_LOST and mp.ORIENTATION_LOST in result.failure_codes


def test_orientation_baked_into_pixels_passes_with_warning():
    src = _jpeg(_wide(), exif=_exif(orientation=6))
    rotated = _wide().transpose(Image.Transpose.ROTATE_270)
    result = evaluate_metadata_policy(_png(rotated), "strip", output_size=rotated.size, source=src)
    assert result.status == "PASS" and any("orientation 6" in w for w in result.warnings)


def test_orientation_flip_only_warns():
    src = _jpeg(_wide(), exif=_exif(orientation=2))
    result = evaluate_metadata_policy(_png(_wide()), "report", output_size=(64, 32), source=src)
    assert result.status == "PASS" and any("orientation 2" in w for w in result.warnings)


def test_preserve_orientation_removed_but_exif_kept_fails():
    src = _png(_wide(), exif=_exif(orientation=3))
    result = evaluate_metadata_policy(_png(_wide(), exif=_exif()), "preserve", output_size=(64, 32), source=src)
    assert result.failure_codes == [mp.ORIENTATION_LOST]


def test_orientation_kept_passes():
    src = _png(_wide(), exif=_exif(orientation=6))
    result = evaluate_metadata_policy(_png(_wide(), exif=_exif(orientation=6)), "preserve", output_size=(64, 32), source=src)
    assert result.status == "PASS" and result.output["exif"]["orientation"] == 6


# ---------------------------------------------------------------- ICC preservation

@pytest.mark.parametrize("encode", [lambda icc: _png(icc=icc), lambda icc: _webp(icc_profile=icc), lambda icc: _jpeg(icc_profile=icc)])
def test_icc_detected_and_hashed_identically_across_containers(encode):
    icc = _icc()
    inv = describe_metadata(encode(icc))
    assert inv["icc"]["present"] and inv["icc"]["bytes"] == len(icc)
    assert inv["icc"]["sha256"] == __import__("hashlib").sha256(icc).hexdigest()


def test_jpeg_multi_segment_icc_reassembled():
    icc = _icc() + b"\x00" * 70000  # forces Pillow to split over several APP2 segments
    inv = describe_metadata(_jpeg(icc_profile=icc))
    assert inv["icc"]["bytes"] == len(icc)


def test_preserve_icc_kept_passes_lost_and_changed_fail():
    src = _png(icc=_icc())
    assert evaluate_metadata_policy(_png(icc=_icc()), "preserve", source=src).status == "PASS"
    assert evaluate_metadata_policy(_webp(icc_profile=_icc()), "preserve", source=src).status == "PASS"
    assert evaluate_metadata_policy(_png(), "preserve", source=src).failure_codes == [mp.ICC_LOST]
    assert evaluate_metadata_policy(_png(icc=_other_icc()), "preserve", source=src).failure_codes == [mp.ICC_CHANGED]


def test_icc_dropped_warns_under_report_and_strip():
    src = _png(icc=_icc())
    for policy in ("report", "strip"):
        result = evaluate_metadata_policy(_png(), policy, source=src)
        assert result.status == "PASS" and any("ICC_LOST" in w for w in result.warnings)


def test_validator_round_trip_keeps_icc_report(tmp_path):
    report = inspect_asset(_write(tmp_path, _png(icc=_icc())))
    assert report["metadata"]["output"]["icc"]["present"] is True
    assert report["source_representation"]["color_profile"]["icc_profile_present"] is True


def test_repair_preserves_icc_and_strips_metadata(tmp_path):
    im = Image.new("RGBA", (32, 32), (255, 255, 255, 255))
    im.paste((200, 30, 30, 255), (8, 8, 24, 24))
    src = _write(tmp_path, _png(im, icc=_icc(), exif=_exif(gps=True), texts=[("parameters", "x")]), "src.png")
    out = tmp_path / "fixed.png"
    result = boundary_connected_flat_repair(src, out)
    assert result["icc_profile_preserved"] is True and result["metadata_stripped"] is True
    inv = describe_metadata(out.read_bytes())
    assert inv["icc"]["sha256"] == describe_metadata(src.read_bytes())["icc"]["sha256"]
    assert mp.kinds_present(inv) == [] and inv["sensitive_categories"] == []
    assert evaluate_metadata_policy(out.read_bytes(), "strip", source=src).status == "PASS"


# ---------------------------------------------------------------- integration

def test_edit_source_is_default_metadata_source(tmp_path):
    src = _write(tmp_path, _png(exif=_exif()), "src.png")
    report = inspect_asset(_write(tmp_path, _png()), edit_source=src, metadata_policy="preserve")
    assert report["metadata"]["source_path"] == str(src) and report["metadata"]["failure_codes"] == ["EXIF_LOST"]
    assert report["gates"]["EDIT_PRESERVE_ALPHA"]["status"] == "PASS"
    assert report["target_compliant"] is False


def test_animated_png_metadata_inventory(tmp_path):
    report = inspect_asset(_write(tmp_path, _good_apng(3)), metadata_policy="strip")
    assert report["gates"][METADATA_POLICY_GATE]["status"] == "PASS"


def test_load_failure_has_no_metadata_gate(tmp_path):
    report = inspect_asset(_write(tmp_path, b"\x89PNG\r\n\x1a\nbroken"))
    assert METADATA_POLICY_GATE not in report["gates"] and "metadata" not in report


def test_unavailable_report_has_unverified_metadata_gate():
    report = report_without_asset_bytes()
    assert report["gates"][METADATA_POLICY_GATE]["status"] == "UNVERIFIED"


def test_unknown_policy_raises_from_inspect(tmp_path):
    with pytest.raises(ValueError):
        inspect_asset(_write(tmp_path, _png()), metadata_policy="nope")


def test_schema_enums_cover_codes():
    props = SCHEMA["properties"]["metadata"]["properties"]
    assert set(props["code"]["enum"]) == set(mp.GATE_CODES)
    failure = set(props["failure_codes"]["items"]["enum"])
    expected = set(mp.KIND_PRESENT.values()) | set(mp.KIND_LOST.values()) | set(mp.CATEGORY_PRESENT.values())
    assert failure == expected | {mp.ICC_LOST, mp.ICC_CHANGED, mp.ORIENTATION_LOST}
    assert set(props["policy"]["enum"]) == set(mp.POLICIES)
    assert "METADATA_POLICY_UNVERIFIED" in SCHEMA["properties"]["capability_state"]["enum"]
    assert set(CONTRACT["properties"]["metadata_policy"]["enum"]) == set(mp.POLICIES) | {None}


def test_source_inventory_matches_schema(tmp_path):
    src = _write(tmp_path, _jpeg(exif=_exif(gps=True), xmp=XMP_GPS, icc_profile=_icc()), "src.jpg")
    report = inspect_asset(_write(tmp_path, _png()), metadata_source=src, metadata_policy="strip")
    _check(report["metadata"]["source"], SCHEMA["properties"]["metadata"]["properties"]["source"]["oneOf"][1])
    _check(report, SCHEMA)


# ---------------------------------------------------------------- CLI

def test_cli_strip_fails_and_attest_prints_code(tmp_path, capsys):
    asset = _write(tmp_path, _png(exif=_exif()))
    with pytest.raises(SystemExit) as exc:
        main_args(["validate", str(asset), "--metadata-policy", "strip"])
    assert exc.value.code == 2
    assert json.loads(capsys.readouterr().out)["metadata"]["code"] == mp.METADATA_NOT_STRIPPED
    out = tmp_path / "att.json"
    with pytest.raises(SystemExit) as exc:
        main_args(["attest", str(asset), "--json", str(out), "--metadata-policy", "report"])
    assert exc.value.code == 0
    assert json.loads(capsys.readouterr().out)["metadata_code"] == mp.METADATA_OK
    _check(json.loads(out.read_text()), SCHEMA)


def test_cli_allow_sensitive_and_metadata_source(tmp_path, capsys):
    asset = _write(tmp_path, _png(exif=_exif(gps=True)))
    with pytest.raises(SystemExit) as exc:
        main_args(["validate", str(asset)])
    assert exc.value.code == 2
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        main_args(["validate", str(asset), "--allow-sensitive-metadata"])
    assert exc.value.code == 0
    capsys.readouterr()
    src = _write(tmp_path, _png(exif=_exif(gps=True)), "src.png")
    with pytest.raises(SystemExit) as exc:
        main_args(["validate", str(asset), "--metadata-policy", "preserve", "--metadata-source", str(src), "--allow-sensitive-metadata"])
    assert exc.value.code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["metadata"]["policy"] == "preserve" and report["metadata"]["source"]["exif"]["present"]


def test_cli_rejects_unknown_policy(tmp_path):
    with pytest.raises(SystemExit) as exc:
        main_args(["validate", str(_write(tmp_path, _png())), "--metadata-policy", "keep"])
    assert exc.value.code == 2
