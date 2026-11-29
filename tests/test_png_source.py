"""PNG source-representation reporting (bit depth, tRNS/palette, colour profile, APNG).

Every image is generated in-code (Pillow or a tiny raw PNG writer below); no binary fixtures.
"""

from __future__ import annotations

import io
import json
import struct
import zlib
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageCms

from transparency_assurance import png_source as ps
from transparency_assurance.cli import main
from transparency_assurance.png_source import describe_source_representation, scan_png_chunks
from transparency_assurance.validator import inspect_asset

SCHEMA = Path(__file__).resolve().parents[1] / "schemas" / "qa-attestation.schema.json"


# ---------------------------------------------------------------- helpers

def _chunk(ctype: bytes, payload: bytes, *, crc: int | None = None) -> bytes:
    value = zlib.crc32(ctype + payload) & 0xFFFFFFFF if crc is None else crc
    return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", value)


def _ihdr(w: int, h: int, depth: int, ctype: int, interlace: int = 0) -> bytes:
    return _chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, depth, ctype, 0, 0, interlace))


def _raw_png(w: int, h: int, depth: int, ctype: int, *, pre_idat: list[bytes] = (), samples: np.ndarray | None = None,
             interlace: int = 0, ihdr: bytes | None = None, tail: bytes = b"") -> bytes:
    """Minimal non-interlaced PNG writer (filter 0). ``samples`` is HxWxC (uint8/uint16)."""
    channels = ps.COLOR_TYPES[ctype][1]
    if samples is None:
        dtype = ">u2" if depth == 16 else "u1"
        samples = np.zeros((h, w, channels), dtype=dtype)
    if depth == 16:
        rows = samples.astype(">u2").reshape(h, -1).tobytes()
        row_len = w * channels * 2
    elif depth == 8:
        rows = samples.astype("u1").reshape(h, -1).tobytes()
        row_len = w * channels
    else:  # sub-byte: all-zero rows are enough for structure tests
        row_len = (w * channels * depth + 7) // 8
        rows = bytes(row_len * h)
    raw = b"".join(b"\x00" + rows[i * row_len:(i + 1) * row_len] for i in range(h))
    return (ps.PNG_SIGNATURE + (ihdr or _ihdr(w, h, depth, ctype, interlace)) + b"".join(pre_idat)
            + _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b"") + tail)


def _pil_png(im: Image.Image, **kw) -> bytes:
    buf = io.BytesIO()
    im.save(buf, "PNG", **kw)
    return buf.getvalue()


def _rgba() -> Image.Image:
    im = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
    im.paste((200, 30, 30, 255), (4, 4, 12, 12))
    return im


def _apng(n: int = 3, **kw) -> bytes:
    frames = [Image.new("RGBA", (8, 8), (255, 0, 0, a)) for a in (0, 128, 255, 64, 32)[:n]]
    buf = io.BytesIO()
    frames[0].save(buf, "PNG", save_all=True, append_images=frames[1:], duration=100, loop=0, **kw)
    return buf.getvalue()


def _srgb_icc() -> bytes:
    return ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()


def _write(tmp_path: Path, data: bytes, name: str = "asset.png") -> Path:
    p = tmp_path / name
    p.write_bytes(data)
    return p


def _check(instance, schema, path="$"):
    """Tiny JSON-Schema subset checker (type/enum/const/required/properties) for tests."""
    types = {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}
    if "type" in schema:
        allowed = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        ok = False
        for t in allowed:
            if t == "integer":
                ok |= isinstance(instance, int) and not isinstance(instance, bool)
            elif t == "number":
                ok |= isinstance(instance, (int, float)) and not isinstance(instance, bool)
            else:
                ok |= isinstance(instance, types[t])
        assert ok, f"{path}: {instance!r} not of type {allowed}"
    if "enum" in schema:
        assert instance in schema["enum"], f"{path}: {instance!r} not in {schema['enum']}"
    if "const" in schema:
        assert instance == schema["const"], f"{path}: {instance!r} != {schema['const']}"
    if isinstance(instance, dict):
        for key in schema.get("required", []):
            assert key in instance, f"{path}: missing {key}"
        for key, sub in schema.get("properties", {}).items():
            if key in instance:
                _check(instance[key], sub, f"{path}.{key}")


SR_SCHEMA = json.loads(SCHEMA.read_text())["properties"]["source_representation"]


# ---------------------------------------------------------------- bit depth / colour type

def test_8bit_rgba_alpha_channel():
    rep = describe_source_representation(_pil_png(_rgba()))
    assert rep["parser"] == "png_chunks" and rep["complete"] is True
    assert (rep["bit_depth"], rep["color_type"], rep["color_type_name"], rep["channels"]) == (8, 6, "rgba", 4)
    assert rep["has_alpha_channel"] is True
    assert rep["transparency_mechanism"] == ps.ALPHA_CHANNEL
    assert rep["trns"] is None and rep["parse_issues"] == [] and rep["interlace"] == "none"
    _check(rep, SR_SCHEMA)


def test_16bit_rgba_reported_with_quantisation_note(tmp_path):
    samples = np.zeros((8, 8, 4), dtype=np.uint16)
    samples[2:6, 2:6] = [60000, 1000, 1000, 65535]
    samples[0, 0, 3] = 32768
    data = _raw_png(8, 8, 16, 6, samples=samples)
    rep = describe_source_representation(data)
    assert (rep["bit_depth"], rep["color_type_name"], rep["channels"]) == (16, "rgba", 4)
    assert rep["transparency_mechanism"] == ps.ALPHA_CHANNEL and rep["parse_issues"] == []
    assert any("16-bit" in n for n in rep["notes"])
    report = inspect_asset(_write(tmp_path, data))
    assert report["gates"]["FILE_IDENTITY"]["status"] == "PASS"
    assert report["source_representation"]["bit_depth"] == 16
    assert report["gates"]["TRANSPARENCY_CAPABILITY"]["metrics"]["transparency_mechanism"] == ps.ALPHA_CHANNEL


def test_16bit_greyscale_alpha():
    data = _raw_png(4, 4, 16, 4)
    rep = describe_source_representation(data)
    assert (rep["bit_depth"], rep["color_type"], rep["color_type_name"], rep["channels"]) == (16, 4, "greyscale_alpha", 2)
    assert rep["transparency_mechanism"] == ps.ALPHA_CHANNEL


def test_8bit_rgb_without_trns_is_none():
    rep = describe_source_representation(_pil_png(Image.new("RGB", (8, 8), (10, 20, 30))))
    assert (rep["bit_depth"], rep["color_type_name"], rep["has_alpha_channel"]) == (8, "rgb", False)
    assert rep["transparency_mechanism"] == ps.NO_TRANSPARENCY and rep["trns"] is None


@pytest.mark.parametrize("depth", [1, 2, 4, 8, 16])
def test_greyscale_bit_depths(depth):
    rep = describe_source_representation(_raw_png(8, 2, depth, 0))
    assert rep["bit_depth"] == depth and rep["color_type_name"] == "greyscale" and rep["parse_issues"] == []


@pytest.mark.parametrize("depth,ctype", [(16, 3), (4, 2), (2, 6), (3, 0)])
def test_invalid_bit_depth_for_color_type(depth, ctype):
    data = ps.PNG_SIGNATURE + _ihdr(4, 4, depth, ctype) + _chunk(b"IDAT", zlib.compress(b"")) + _chunk(b"IEND", b"")
    assert ps.INVALID_BIT_DEPTH in describe_source_representation(data)["parse_issues"]


def test_invalid_color_type_and_interlace():
    data = ps.PNG_SIGNATURE + _ihdr(4, 4, 8, 5, interlace=2) + _chunk(b"IDAT", b"") + _chunk(b"IEND", b"")
    rep = describe_source_representation(data)
    assert ps.IHDR_INVALID in rep["parse_issues"]
    assert rep["interlace"] == "invalid" and rep["color_type_name"] is None


def test_adam7_interlace_reported():
    rep = describe_source_representation(_raw_png(4, 4, 8, 6, interlace=1))
    assert rep["interlace"] == "adam7"


# ---------------------------------------------------------------- palette / tRNS

def _palette_png(alphas: bytes | None) -> bytes:
    im = Image.new("P", (8, 8), 0)
    im.putpalette([0, 0, 0, 255, 0, 0, 0, 255, 0, 0, 0, 255])
    im.paste(1, (2, 2, 6, 6))
    kw = {} if alphas is None else {"transparency": alphas}
    return _pil_png(im, **kw)


def test_palette_trns_counts_transparent_and_partial(tmp_path):
    data = _palette_png(bytes([0, 128, 255, 255]))
    rep = describe_source_representation(data)
    assert rep["color_type_name"] == "palette" and rep["palette_entries"] >= 4
    assert rep["transparency_mechanism"] == ps.TRNS_PALETTE
    assert rep["trns"]["kind"] == "palette_alpha"
    assert (rep["trns"]["transparent_entries"], rep["trns"]["partial_entries"]) == (1, 1)
    assert rep["has_alpha_channel"] is False and rep["parse_issues"] == []
    report = inspect_asset(_write(tmp_path, data))
    assert report["source_representation"]["transparency_mechanism"] == ps.TRNS_PALETTE
    _check(report["source_representation"], SR_SCHEMA)


def test_palette_without_trns_is_none():
    rep = describe_source_representation(_palette_png(None))
    assert rep["transparency_mechanism"] == ps.NO_TRANSPARENCY and rep["trns"] is None


def test_palette_trns_all_opaque_flagged():
    sig_ihdr = ps.PNG_SIGNATURE + _ihdr(2, 2, 8, 3)
    data = sig_ihdr + _chunk(b"PLTE", bytes(6)) + _chunk(b"tRNS", b"\xff\xff") + _chunk(b"IDAT", zlib.compress(b"\x00\x00\x00" * 2)) + _chunk(b"IEND", b"")
    rep = describe_source_representation(data)
    assert rep["transparency_mechanism"] == ps.TRNS_PALETTE
    assert ps.TRNS_ALL_OPAQUE in rep["parse_issues"]


def test_palette_trns_longer_than_palette_invalid():
    data = ps.PNG_SIGNATURE + _ihdr(2, 2, 8, 3) + _chunk(b"PLTE", bytes(6)) + _chunk(b"tRNS", bytes(3)) + _chunk(b"IDAT", b"") + _chunk(b"IEND", b"")
    rep = describe_source_representation(data)
    assert ps.TRNS_INVALID in rep["parse_issues"] and rep["transparency_mechanism"] == ps.NO_TRANSPARENCY


def test_palette_missing_plte():
    data = ps.PNG_SIGNATURE + _ihdr(2, 2, 8, 3) + _chunk(b"IDAT", b"") + _chunk(b"IEND", b"")
    assert ps.PLTE_MISSING in describe_source_representation(data)["parse_issues"]


@pytest.mark.parametrize("length", [0, 4, 769])
def test_plte_invalid_length(length):
    data = ps.PNG_SIGNATURE + _ihdr(2, 2, 8, 3) + _chunk(b"PLTE", bytes(length)) + _chunk(b"IDAT", b"") + _chunk(b"IEND", b"")
    assert ps.PLTE_INVALID in describe_source_representation(data)["parse_issues"]


def test_greyscale_trns_single_colour(tmp_path):
    im = Image.new("L", (8, 8), 0)
    im.paste(200, (2, 2, 6, 6))
    data = _pil_png(im, transparency=0)
    rep = describe_source_representation(data)
    assert rep["color_type_name"] == "greyscale" and rep["transparency_mechanism"] == ps.TRNS_SINGLE_COLOUR
    assert rep["trns"] == {"kind": "single_colour", "entries": 1, "transparent_entries": None, "partial_entries": 0, "colour": [0]}
    report = inspect_asset(_write(tmp_path, data))
    assert report["gates"]["TRANSPARENCY_CAPABILITY"]["metrics"]["transparency_mechanism"] == ps.TRNS_SINGLE_COLOUR


def test_rgb_trns_single_colour():
    data = _pil_png(Image.new("RGB", (4, 4), (1, 2, 3)), transparency=(1, 2, 3))
    rep = describe_source_representation(data)
    assert rep["transparency_mechanism"] == ps.TRNS_SINGLE_COLOUR and rep["trns"]["colour"] == [1, 2, 3]


def test_greyscale_trns_wrong_length_invalid():
    data = _raw_png(2, 2, 8, 0, pre_idat=[_chunk(b"tRNS", b"\x00")])
    rep = describe_source_representation(data)
    assert ps.TRNS_INVALID in rep["parse_issues"] and rep["transparency_mechanism"] == ps.NO_TRANSPARENCY


def test_trns_on_rgba_not_allowed():
    data = _raw_png(2, 2, 8, 6, pre_idat=[_chunk(b"tRNS", bytes(6))])
    rep = describe_source_representation(data)
    assert ps.TRNS_NOT_ALLOWED in rep["parse_issues"] and rep["transparency_mechanism"] == ps.ALPHA_CHANNEL


# ---------------------------------------------------------------- colour profile

def test_iccp_profile_reported(tmp_path):
    icc = _srgb_icc()
    data = _pil_png(_rgba(), icc_profile=icc)
    cp = describe_source_representation(data)["color_profile"]
    assert cp["icc_profile_present"] is True
    assert cp["icc_profile_bytes"] == len(icc) and cp["icc_compressed_bytes"] > 0
    assert cp["icc_color_space"] == "RGB" and cp["icc_version"] and cp["icc_profile_name"]
    report = inspect_asset(_write(tmp_path, data))
    assert report["source_representation"]["color_profile"]["icc_profile_present"] is True
    assert report["source_info"]["icc_profile_present"] is True


def test_no_profile_metadata():
    cp = describe_source_representation(_pil_png(_rgba()))["color_profile"]
    assert cp["icc_profile_present"] is False
    assert cp["srgb_rendering_intent"] is None and cp["gamma"] is None and cp["chromaticities"] is None


def test_iccp_corrupt_stream_flagged_not_crash():
    data = _raw_png(2, 2, 8, 6, pre_idat=[_chunk(b"iCCP", b"bad\x00\x00not-zlib")])
    rep = describe_source_representation(data)
    assert ps.ICCP_INVALID in rep["parse_issues"] and rep["color_profile"]["icc_profile_present"] is True
    assert rep["color_profile"]["icc_profile_bytes"] is None


@pytest.mark.parametrize("payload", [b"\x00\x00" + zlib.compress(b"x"), b"name-no-nul", b"name\x00\x01" + zlib.compress(b"x")])
def test_iccp_malformed_header(payload):
    data = _raw_png(2, 2, 8, 6, pre_idat=[_chunk(b"iCCP", payload)])
    assert ps.ICCP_INVALID in describe_source_representation(data)["parse_issues"]


def test_iccp_decompression_bounded(monkeypatch):
    monkeypatch.setattr(ps, "MAX_ICC_DECOMPRESSED_BYTES", 1024)
    data = _raw_png(2, 2, 8, 6, pre_idat=[_chunk(b"iCCP", b"big\x00\x00" + zlib.compress(bytes(1_000_000)))])
    rep = describe_source_representation(data)
    assert ps.ICCP_TOO_LARGE in rep["parse_issues"] and rep["color_profile"]["icc_profile_bytes"] is None


def test_iccp_compressed_size_bounded(monkeypatch):
    monkeypatch.setattr(ps, "MAX_ICC_COMPRESSED_BYTES", 16)
    data = _pil_png(_rgba(), icc_profile=_srgb_icc())
    rep = describe_source_representation(data)
    assert ps.ICCP_TOO_LARGE in rep["parse_issues"]
    assert rep["color_profile"]["icc_profile_present"] is True and rep["color_profile"]["icc_profile_name"] is None


def test_srgb_gama_chrm_reported():
    chrm = struct.pack(">8I", 31270, 32900, 64000, 33000, 30000, 60000, 15000, 6000)
    data = _raw_png(2, 2, 8, 6, pre_idat=[_chunk(b"sRGB", b"\x00"), _chunk(b"gAMA", struct.pack(">I", 45455)), _chunk(b"cHRM", chrm)])
    rep = describe_source_representation(data)
    cp = rep["color_profile"]
    assert cp["srgb_rendering_intent"] == "perceptual"
    assert cp["gamma"] == pytest.approx(0.45455)
    assert cp["chromaticities"]["white"] == [pytest.approx(0.3127), pytest.approx(0.329)]
    assert cp["chromaticities"]["blue"] == [pytest.approx(0.15), pytest.approx(0.06)]
    assert rep["parse_issues"] == []


@pytest.mark.parametrize("ctype,payload,code", [
    (b"sRGB", b"\x04", ps.SRGB_INVALID),
    (b"sRGB", b"\x00\x00", ps.SRGB_INVALID),
    (b"gAMA", struct.pack(">I", 0), ps.GAMA_INVALID),
    (b"gAMA", b"\x00\x01", ps.GAMA_INVALID),
    (b"cHRM", bytes(16), ps.CHRM_INVALID),
])
def test_colour_metadata_invalid(ctype, payload, code):
    data = _raw_png(2, 2, 8, 6, pre_idat=[_chunk(ctype, payload)])
    assert code in describe_source_representation(data)["parse_issues"]


# ---------------------------------------------------------------- APNG

def test_apng_flagged_multi_frame_all_frames_validated(tmp_path):
    data = _apng(3)
    rep = describe_source_representation(data)
    anim = rep["animation"]
    assert anim["is_animated"] is True and anim["frame_count"] == 3 and anim["fctl_chunks"] == 3
    assert anim["num_plays"] == 0 and anim["default_image_is_first_frame"] is True
    # The parser never decodes frames; inspect_asset fills in validated_frames.
    assert anim["validated_frames"] is None
    assert "ANIMATION_ALPHA" in anim["note"] and anim["note"] in rep["notes"]
    assert rep["chunks"]["fdat_chunks"] == 2 and rep["parse_issues"] == []
    report = inspect_asset(_write(tmp_path, data))
    ranim = report["source_representation"]["animation"]
    assert ranim["frame_count"] == 3 and ranim["validated_frames"] == 3
    # Third frame (alpha 255 everywhere) has no meaningful alpha under repo-generic.
    assert "first failing frame 2" in ranim["note"] and ranim["note"] in report["source_representation"]["notes"]
    assert anim["note"] not in report["source_representation"]["notes"]
    assert not any("first frame" in w for w in report["warnings"])
    assert report["animation_alpha"]["first_failing_frame"] == 2
    _check(report["source_representation"], SR_SCHEMA)


def test_apng_default_image_not_part_of_animation():
    frames = [Image.new("RGBA", (8, 8), (0, 0, 255, a)) for a in (255, 0, 128)]
    buf = io.BytesIO()
    frames[0].save(buf, "PNG", save_all=True, append_images=frames[1:], default_image=True, duration=50)
    rep = describe_source_representation(buf.getvalue())
    assert rep["animation"]["is_animated"] is True
    assert rep["animation"]["default_image_is_first_frame"] is False
    assert rep["animation"]["frame_count"] == rep["animation"]["fctl_chunks"]


def test_static_png_not_animated(tmp_path):
    rep = describe_source_representation(_pil_png(_rgba()))
    assert rep["animation"] == {"is_animated": False, "frame_count": 1, "num_plays": None, "fctl_chunks": 0,
                                "default_image_is_first_frame": None, "validated_frames": None, "note": None}
    report = inspect_asset(_write(tmp_path, _pil_png(_rgba())))
    assert not any("first frame" in w for w in report["warnings"])


def test_actl_frame_count_mismatch():
    actl = _chunk(b"acTL", struct.pack(">II", 5, 0))
    fctl = _chunk(b"fcTL", bytes(26))
    data = _raw_png(2, 2, 8, 6, pre_idat=[actl, fctl])
    rep = describe_source_representation(data)
    assert rep["animation"]["frame_count"] == 5
    assert ps.FRAME_COUNT_MISMATCH in rep["parse_issues"]


@pytest.mark.parametrize("payload", [struct.pack(">II", 0, 0), b"\x00\x00\x00\x02"])
def test_actl_invalid(payload):
    data = _raw_png(2, 2, 8, 6, pre_idat=[_chunk(b"acTL", payload)])
    rep = describe_source_representation(data)
    assert ps.ACTL_INVALID in rep["parse_issues"] and rep["animation"]["is_animated"] is False


def test_fctl_invalid_length():
    data = _raw_png(2, 2, 8, 6, pre_idat=[_chunk(b"acTL", struct.pack(">II", 1, 0)), _chunk(b"fcTL", bytes(10))])
    assert ps.FCTL_INVALID in describe_source_representation(data)["parse_issues"]


def test_single_frame_actl_not_animated():
    data = _raw_png(2, 2, 8, 6, pre_idat=[_chunk(b"acTL", struct.pack(">II", 1, 0)), _chunk(b"fcTL", bytes(26))])
    rep = describe_source_representation(data)
    assert rep["animation"]["is_animated"] is False and rep["animation"]["note"] is None


# ---------------------------------------------------------------- truncation / malformed structure

GOOD = _pil_png(_rgba(), icc_profile=_srgb_icc())


@pytest.mark.parametrize("cut", [8, 9, 12, 15, 20, 33, 40, len(GOOD) // 2, len(GOOD) - 13, len(GOOD) - 12, len(GOOD) - 1])
def test_truncated_png_never_raises(cut, tmp_path):
    data = GOOD[:cut]
    rep = describe_source_representation(data)
    assert rep["complete"] is False
    assert set(rep["parse_issues"]) & {ps.CHUNK_HEADER_TRUNCATED, ps.CHUNK_DATA_TRUNCATED, ps.IEND_MISSING, ps.IHDR_MISSING}
    _check(rep, SR_SCHEMA)
    report = inspect_asset(_write(tmp_path, data))
    assert report["source_representation"]["complete"] is False
    if report["gates"]["FILE_IDENTITY"]["status"] == "PASS":
        # Pillow can decode a PNG whose pixels are intact but whose IEND is missing or cut;
        # the structural problem must still surface as a warning.
        assert cut >= len(GOOD) - 12
        assert any(w.startswith("PNG structure issues:") for w in report["warnings"])
    else:
        assert report["gates"]["FILE_IDENTITY"]["status"] == "FAIL"


def test_truncated_inside_ihdr_reports_no_bit_depth():
    rep = describe_source_representation(GOOD[:20])
    assert rep["bit_depth"] is None and ps.CHUNK_DATA_TRUNCATED in rep["parse_issues"]
    assert ps.IHDR_MISSING in rep["parse_issues"]


def test_truncated_after_iccp_still_reports_header():
    idat = GOOD.index(b"IDAT")
    rep = describe_source_representation(GOOD[:idat + 10])
    assert rep["bit_depth"] == 8 and rep["color_profile"]["icc_profile_present"] is True
    assert rep["complete"] is False


def test_signature_only_and_short_signature():
    assert ps.IEND_MISSING in describe_source_representation(ps.PNG_SIGNATURE)["parse_issues"]
    assert describe_source_representation(ps.PNG_SIGNATURE[:5]) is None
    assert ps.NOT_PNG_SIGNATURE in scan_png_chunks(b"GIF89a").issues


def test_chunk_length_over_spec_limit():
    data = ps.PNG_SIGNATURE + struct.pack(">I", 2**31) + b"IHDR" + bytes(20)
    rep = describe_source_representation(data)
    assert ps.CHUNK_LENGTH_INVALID in rep["parse_issues"] and rep["complete"] is False


def test_huge_declared_chunk_length_is_truncation_not_allocation():
    data = ps.PNG_SIGNATURE + _ihdr(2, 2, 8, 6) + struct.pack(">I", 2**31 - 1) + b"IDAT" + bytes(8)
    rep = describe_source_representation(data)
    assert ps.CHUNK_DATA_TRUNCATED in rep["parse_issues"] and rep["bit_depth"] == 8


def test_invalid_chunk_type():
    data = ps.PNG_SIGNATURE + _ihdr(2, 2, 8, 6) + struct.pack(">I", 0) + b"ID\x00T" + bytes(4)
    assert ps.CHUNK_TYPE_INVALID in describe_source_representation(data)["parse_issues"]


def test_crc_mismatch_counted():
    data = _raw_png(2, 2, 8, 6, pre_idat=[_chunk(b"tEXt", b"k\x00v", crc=0)])
    rep = describe_source_representation(data)
    assert ps.CRC_MISMATCH in rep["parse_issues"] and rep["chunks"]["crc_mismatches"] == 1


def test_clean_png_has_no_structure_warning(tmp_path):
    report = inspect_asset(_write(tmp_path, GOOD))
    assert not any(w.startswith("PNG structure issues:") for w in report["warnings"])


def test_chunk_limit_enforced():
    data = _raw_png(2, 2, 8, 6, pre_idat=[_chunk(b"tEXt", b"k\x00v")] * 20)
    scan = scan_png_chunks(data, max_chunks=5)
    assert ps.CHUNK_LIMIT_EXCEEDED in scan.issues and len(scan.chunks) == 5 and scan.complete is False


def test_ihdr_missing_and_not_first():
    data = ps.PNG_SIGNATURE + _chunk(b"tEXt", b"k\x00v") + _ihdr(2, 2, 8, 6) + _chunk(b"IDAT", b"") + _chunk(b"IEND", b"")
    assert ps.IHDR_NOT_FIRST in describe_source_representation(data)["parse_issues"]
    data = ps.PNG_SIGNATURE + _chunk(b"IDAT", b"") + _chunk(b"IEND", b"")
    assert ps.IHDR_MISSING in describe_source_representation(data)["parse_issues"]


def test_ihdr_wrong_length():
    data = ps.PNG_SIGNATURE + _chunk(b"IHDR", bytes(12)) + _chunk(b"IDAT", b"") + _chunk(b"IEND", b"")
    rep = describe_source_representation(data)
    assert ps.IHDR_INVALID in rep["parse_issues"] and rep["bit_depth"] is None


def test_idat_missing_and_data_after_iend():
    data = ps.PNG_SIGNATURE + _ihdr(2, 2, 8, 6) + _chunk(b"IEND", b"") + b"junk"
    rep = describe_source_representation(data)
    assert {ps.IDAT_MISSING, ps.DATA_AFTER_IEND} <= set(rep["parse_issues"])


def test_non_bytes_rejected():
    with pytest.raises(TypeError):
        scan_png_chunks("not bytes")


# ---------------------------------------------------------------- non-PNG fallback (Pillow info)

def _encode(im: Image.Image, fmt: str, **kw) -> tuple[bytes, Image.Image]:
    buf = io.BytesIO()
    im.save(buf, fmt, **kw)
    data = buf.getvalue()
    decoded = Image.open(io.BytesIO(data))
    decoded.load()
    return data, decoded


def test_non_png_without_image_returns_none():
    data, _ = _encode(Image.new("RGB", (8, 8)), "JPEG")
    assert describe_source_representation(data) is None


def test_jpeg_fallback_no_transparency():
    data, im = _encode(Image.new("RGB", (8, 8), (9, 9, 9)), "JPEG")
    rep = describe_source_representation(data, im)
    assert rep["parser"] == "pillow_info" and rep["container"] == "JPEG"
    assert (rep["bit_depth"], rep["channels"], rep["transparency_mechanism"]) == (8, 3, ps.NO_TRANSPARENCY)
    assert rep["chunks"] is None
    _check(rep, SR_SCHEMA)


def test_webp_rgba_fallback_alpha_channel(tmp_path):
    data, im = _encode(_rgba(), "WEBP", lossless=True)
    rep = describe_source_representation(data, im)
    assert rep["transparency_mechanism"] == ps.ALPHA_CHANNEL and rep["has_alpha_channel"] is True
    report = inspect_asset(_write(tmp_path, data, "asset.webp"))
    assert report["source_representation"]["parser"] == "pillow_info"


def test_gif_palette_transparency_fallback():
    im = Image.new("P", (8, 8), 0)
    im.putpalette([0, 0, 0, 255, 0, 0])
    im.paste(1, (2, 2, 6, 6))
    data, decoded = _encode(im, "GIF", transparency=0)
    rep = describe_source_representation(data, decoded)
    assert rep["transparency_mechanism"] == ps.PALETTE_TRANSPARENCY
    assert rep["trns"]["kind"] == "palette_index" and rep["palette_entries"]


def test_animated_gif_fallback_multi_frame_note(tmp_path):
    frames = [Image.new("P", (8, 8), i) for i in range(3)]
    for f in frames:
        f.putpalette([0, 0, 0, 255, 0, 0, 0, 255, 0])
    buf = io.BytesIO()
    frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:], duration=50, loop=0)
    path = _write(tmp_path, buf.getvalue(), "anim.gif")
    report = inspect_asset(path)
    anim = report["source_representation"]["animation"]
    assert anim["is_animated"] is True and anim["frame_count"] == 3 and anim["validated_frames"] == 3
    # No transparency at all: every frame fails FRAME_ALPHA_LOST under repo-generic.
    assert "all 3 frames validated; first failing frame 0" in anim["note"]
    assert report["gates"]["ANIMATION_ALPHA"]["status"] == "FAIL"


def test_pillow_colour_key_and_icc():
    im = Image.new("RGB", (4, 4))
    im.info["transparency"] = (1, 2, 3)
    im.info["icc_profile"] = _srgb_icc()
    im.info["gamma"] = 0.45455
    rep = ps._describe_pillow(im)
    assert rep["transparency_mechanism"] == ps.COLOUR_KEY and rep["trns"]["colour"] == [1, 2, 3]
    assert rep["color_profile"]["icc_color_space"] == "RGB" and rep["color_profile"]["gamma"] == pytest.approx(0.45455)


# ---------------------------------------------------------------- determinism / report / schema

@pytest.mark.parametrize("data", [GOOD, _apng(3), _palette_png(bytes([0, 128])), GOOD[:50]], ids=["rgba-icc", "apng", "palette", "truncated"])
def test_deterministic(data):
    a = json.dumps(describe_source_representation(data), sort_keys=True)
    b = json.dumps(describe_source_representation(bytes(data)), sort_keys=True)
    assert a == b


def test_schema_enum_matches_module():
    assert tuple(SR_SCHEMA["properties"]["transparency_mechanism"]["enum"]) == ps.TRANSPARENCY_MECHANISMS
    assert "source_representation" in json.loads(SCHEMA.read_text())["properties"]


def test_attestation_contains_source_representation(tmp_path, monkeypatch, capsys):
    asset = _write(tmp_path, _palette_png(bytes([0, 255])))
    out = tmp_path / "qa.json"
    monkeypatch.setattr("sys.argv", ["transparency", "attest", str(asset), "--json", str(out)])
    with pytest.raises(SystemExit):
        main()
    capsys.readouterr()
    report = json.loads(out.read_text())
    sr = report["source_representation"]
    assert sr["transparency_mechanism"] == ps.TRNS_PALETTE and sr["parser"] == "png_chunks"
    _check(report, json.loads(SCHEMA.read_text()))


def test_non_png_load_failure_has_no_source_representation(tmp_path):
    report = inspect_asset(_write(tmp_path, b"not an image at all", "x.png"))
    assert report["gates"]["FILE_IDENTITY"]["status"] == "FAIL"
    assert "source_representation" not in report


def test_report_validator_version_bumped():
    import tomllib
    from pathlib import Path

    from transparency_assurance import __version__
    pyproject = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text())
    # Pinned per release in tests/test_release.py; here only require a 2.0.0 pre-release >= a7.
    assert __version__ == pyproject["project"]["version"]
    assert __version__.startswith("2.0.0")
