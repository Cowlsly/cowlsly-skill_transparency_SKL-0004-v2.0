"""Regression tests for the automated-review findings on PR #11 (2.0.0a12)."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from tests.test_review_fixes import _check_full, _png, _with_xmp, _write
from transparency_assurance import alpha_diff as ad
from transparency_assurance import safe_image
from transparency_assurance.metadata_policy import _xml_attr_value, describe_metadata, evaluate_metadata_policy
from transparency_assurance.safe_image import INPUT_TOO_LARGE
from transparency_assurance.validator import inspect_asset

EXIF_NS = "http://ns.adobe.com/exif/1.0/"


# ======================================================== PR #11 XMP namespace references

@pytest.mark.parametrize("uri", [
    b"http://ns.adobe.com/exif/1.0&#x2f;",
    b"http://ns.adobe.com/exif/1.0&#X2F;",
    b"http://ns.adobe.com/exif/1.0&#47;",
    b"&#104;ttp://ns.adobe.com/exif/1.0/",
    b"http&#x3a;//ns.adobe.com&#x2F;exif&#x2f;1.0&#x2f;",
    b"\n  http://ns.adobe.com/exif/1.0/\t",
])
def test_pr11_xmp_namespace_with_character_references_resolves(uri):
    # PR #11: xmlns:exif="http://ns.adobe.com/exif/1.0&#x2f;" was stored literally and
    # GPS passed the default policy.
    xmp = b'<rdf:Description xmlns:exif="' + uri + b'" exif:GPSLatitude="31,57.0S"/>'
    data = _with_xmp(xmp)
    assert "gps" in describe_metadata(data)["sensitive_categories"]
    result = evaluate_metadata_policy(data, "report")
    assert result.status == "FAIL" and "GPS_PRESENT" in result.failure_codes


def test_pr11_xmp_namespace_reference_under_other_prefix_and_single_quotes():
    xmp = b"<rdf:Description xmlns:g='http://ns.adobe.com/exif/1.0&#x2f;'><g:GPSLongitude>1</g:GPSLongitude></rdf:Description>"
    assert "gps" in describe_metadata(_with_xmp(xmp))["sensitive_categories"]


@pytest.mark.parametrize("uri", [b"&exifns;", b"http://ns.adobe.com/exif/1.0&#x110000;", b"http://x/&broken"])
def test_pr11_unresolvable_namespace_declaration_fails_closed(uri):
    # A DTD entity, out-of-range code point or stray "&" cannot be resolved safely:
    # the conventional-prefix fallback still applies.
    xmp = b'<rdf:Description xmlns:exif="' + uri + b'" exif:GPSLatitude="1"/>'
    assert "gps" in describe_metadata(_with_xmp(xmp))["sensitive_categories"]


def test_pr11_resolved_unrelated_namespace_still_not_sensitive():
    xmp = b'<rdf:Description xmlns:exif="urn:example&#x3a;not-exif" exif:GPSLatitude="0"/>'
    data = _with_xmp(xmp)
    assert describe_metadata(data)["sensitive_categories"] == []
    assert evaluate_metadata_policy(data, "report").status == "PASS"


def test_pr11_xml_attr_value_resolution():
    assert _xml_attr_value(b"a&amp;b&lt;&gt;&quot;&apos;") == (b"a&b<>\"'", True)
    assert _xml_attr_value(b" http://ns.adobe.com/exif/1.0&#x2f; ") == (EXIF_NS.encode(), True)
    assert _xml_attr_value(b"x&#xE9;") == ("x\u00e9".encode(), True)
    assert _xml_attr_value(b"&custom;")[1] is False
    assert _xml_attr_value(b"&#99999999999;")[1] is False


# ======================================================== PR #11 raised byte budget forwarded

@pytest.fixture
def tiny_default_budget(monkeypatch):
    """Shrink the default byte budget so a small PNG is 'over default' without 256 MiB files."""
    monkeypatch.setattr(safe_image, "DEFAULT_MAX_INPUT_BYTES", 64)


def test_pr11_raised_budget_reaches_asset_decode(tmp_path, tiny_default_budget):
    path = _write(tmp_path, _png())
    assert path.stat().st_size > 64
    refused = inspect_asset(path)
    assert refused["load_failure_code"] == INPUT_TOO_LARGE
    report = inspect_asset(path, max_input_bytes=1_000_000)
    assert report["gates"]["FILE_IDENTITY"]["status"] == "PASS"
    assert report.get("load_failure_code") is None
    _check_full(report)


def test_pr11_raised_budget_reaches_edit_source_decode(tmp_path, tiny_default_budget):
    out = _write(tmp_path, _png())
    src = _write(tmp_path, _png(), "src.png")
    refused = ad.compare_alpha_files(src, Image.open(out))
    assert refused.status == "UNVERIFIED" and refused.metrics["source_load_failure_code"] == INPUT_TOO_LARGE
    ok = ad.compare_alpha_files(src, Image.open(out), max_input_bytes=1_000_000)
    assert ok.status == "PASS", ok.reason


def test_pr11_raised_budget_end_to_end_with_edit_source(tmp_path, tiny_default_budget):
    out = _write(tmp_path, _png())
    src = _write(tmp_path, _png(), "src.png")
    report = inspect_asset(out, edit_preserve_alpha=True, edit_source=src, max_input_bytes=1_000_000)
    assert report["gates"]["FILE_IDENTITY"]["status"] == "PASS"
    assert report["gates"]["EDIT_PRESERVE_ALPHA"]["status"] == "PASS"
    _check_full(report)
