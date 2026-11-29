from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from . import __version__
from .alpha_diff import AlphaDiffThresholds, compare_alpha_files
from .animation import UNINSPECTABLE_CODES, AnimationBudget, validate_animation_alpha
from .checkerboard import detect_baked_checkerboard
from .edge_quality import evaluate_edge_quality
from .metadata_policy import REPORT, evaluate_metadata_policy
from .png_source import describe_source_representation
from .profiles import TransparencyPolicy, get_profile
from .safe_image import (
    DECOMPRESSION_BOMB,
    DEFAULT_MAX_PIXELS,
    INPUT_TOO_LARGE,
    ImageLoadError,
    hash_file_bounded,
    load_image_guarded,
    read_input_bounded,
)

MAX_PIXELS = DEFAULT_MAX_PIXELS

EDIT_PRESERVE_ALPHA_GATE = "EDIT_PRESERVE_ALPHA"
EDIT_PRESERVE_ALPHA_UNVERIFIED = "EDIT_PRESERVE_ALPHA_UNVERIFIED"
ANIMATION_ALPHA_GATE = "ANIMATION_ALPHA"
METADATA_POLICY_GATE = "METADATA_POLICY"
METADATA_POLICY_UNVERIFIED = "METADATA_POLICY_UNVERIFIED"


def _set_animation_status(representation: dict[str, Any] | None, validated: int, note: str) -> None:
    """Record how many frames were actually validated, replacing the parser's note."""
    if not representation or not representation["animation"]["is_animated"]:
        return
    anim = representation["animation"]
    old = anim.get("note")
    anim["validated_frames"] = validated
    anim["note"] = note
    representation["notes"] = [note if n == old else n for n in representation["notes"]]
    if note not in representation["notes"]:
        representation["notes"].append(note)


def _state(value: bool | None, reason: str, metrics: dict[str, Any] | None = None) -> dict[str, Any]:
    status = "UNVERIFIED" if value is None else ("PASS" if value else "FAIL")
    return {"status": status, "reason": reason, "metrics": metrics or {}}


def _not_applicable(reason: str, metrics: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"status": "NOT_APPLICABLE", "reason": reason, "metrics": metrics or {}}


def inspect_asset(
    path: str | Path,
    profile_name: str = "repo-generic",
    *,
    max_pixels: int | None = None,
    edit_preserve_alpha: bool = False,
    edit_source: str | Path | None = None,
    alpha_thresholds: AlphaDiffThresholds | None = None,
    max_frames: int | None = None,
    max_total_frame_pixels: int | None = None,
    metadata_policy: str = REPORT,
    metadata_source: str | Path | None = None,
    allow_sensitive_metadata: bool = False,
    max_input_bytes: int | None = None,
) -> dict[str, Any]:
    """Run deterministic QA on asset bytes.

    ``max_pixels`` caps declared ``width * height`` (decompression-bomb guard); it defaults
    to :data:`MAX_PIXELS`. ``max_input_bytes`` caps the file size read into memory (asset
    and sources; default ``DEFAULT_MAX_INPUT_BYTES``); larger files fail closed with
    ``INPUT_TOO_LARGE`` and are hashed in constant memory. Unreadable, corrupt, truncated or oversized inputs fail closed
    with ``FILE_IDENTITY=FAIL``, a stable ``load_failure_code`` and ``FAILED_QA_REGENERATE``.

    ``edit_preserve_alpha`` (implied by ``edit_source``) adds the ``EDIT_PRESERVE_ALPHA``
    gate: the output's alpha is diffed against the pre-edit ``edit_source`` (decoded with
    the same guarded loader and ``max_pixels``) using ``alpha_thresholds``. Without a
    usable source the gate is ``UNVERIFIED``, ``target_compliant`` is False and the
    capability state is ``EDIT_PRESERVE_ALPHA_UNVERIFIED`` rather than a verified state.

    Multi-frame inputs (APNG, animated GIF/WebP) add the ``ANIMATION_ALPHA`` gate and a
    top-level ``animation_alpha`` object: every composited frame is checked, bounded by
    ``max_frames`` and ``max_total_frame_pixels`` (frames x width x height; default
    ``4 * max_pixels``). Exceeding the budget or a frame decode failure fails closed
    (``FAILED_QA_REGENERATE``). With an animated edit, ``EDIT_PRESERVE_ALPHA`` compares
    frame by frame. Single-frame inputs report ``ANIMATION_ALPHA=NOT_APPLICABLE``.

    Every decodable input gets a ``METADATA_POLICY`` gate and a top-level ``metadata``
    object (see :mod:`transparency_assurance.metadata_policy`): an EXIF/XMP/IPTC/text/ICC
    inventory of the output (and of ``metadata_source``, which defaults to ``edit_source``)
    under ``metadata_policy`` = ``report`` (default) / ``strip`` / ``preserve``. GPS,
    location and device-serial metadata fail the gate unless ``allow_sensitive_metadata``.
    ``preserve`` without a usable source is ``UNVERIFIED``: ``target_compliant`` is False
    and, if nothing else failed, the state is ``METADATA_POLICY_UNVERIFIED``.
    """
    path = Path(path)
    profile = get_profile(profile_name)
    edit_requested = bool(edit_preserve_alpha or edit_source is not None)
    report: dict[str, Any] = {
        "validator_version": __version__,
        "asset_profile": profile_name,
        "profile": asdict(profile),
        "source_path": str(path),
        "gates": {},
        "warnings": [],
        "repair_history": [],
    }

    def not_accessible(reason: str) -> dict[str, Any]:
        report["gates"]["FILE_IDENTITY"] = _state(False, reason)
        if edit_requested:
            report["gates"][EDIT_PRESERVE_ALPHA_GATE] = _state(None, "Edited output bytes were not inspected")
        report["capability_state"] = "NATIVE_ALPHA_REQUESTED_FILE_NOT_ACCESSIBLE"
        report["target_compliant"] = False
        return report

    limit = MAX_PIXELS if max_pixels is None else max_pixels
    try:
        if not path.exists() or not path.is_file():
            return not_accessible("File does not exist or is not a regular file")
        data = read_input_bounded(path, max_input_bytes)
    except OSError as exc:  # permissions, removed after the check, I/O errors
        return not_accessible(f"File could not be read ({type(exc).__name__})")
    except ImageLoadError as exc:  # INPUT_TOO_LARGE: never buffered; hashed in constant memory
        try:
            report["sha256"], report["file_size_bytes"] = hash_file_bounded(path)
        except OSError as os_exc:
            return not_accessible(f"File could not be read ({type(os_exc).__name__})")
        report["gates"]["FILE_IDENTITY"] = _state(False, f"Input too large: {exc.detail}", {"failure_code": exc.code, "max_pixels": limit})
        report["load_failure_code"] = exc.code
        if edit_requested:
            report["gates"][EDIT_PRESERVE_ALPHA_GATE] = _state(None, "Edited output was not decoded; alpha preservation not measured")
        report["capability_state"] = "FAILED_QA_REGENERATE"
        report["target_compliant"] = False
        return report
    report["sha256"] = hashlib.sha256(data).hexdigest()
    report["file_size_bytes"] = len(data)

    budget = AnimationBudget.for_max_pixels(limit, max_frames=max_frames, max_total_frame_pixels=max_total_frame_pixels)
    try:
        loaded = load_image_guarded(data, max_pixels=limit, max_input_bytes=max_input_bytes)
    except ImageLoadError as exc:
        if exc.code == DECOMPRESSION_BOMB:
            reason = f"Unsafe image dimensions: {exc.detail}"
        else:
            reason = f"Image verification failed: {exc.detail}"
        report["gates"]["FILE_IDENTITY"] = _state(False, reason, exc.metrics())
        report["load_failure_code"] = exc.code
        # PNG chunk structure is still reported for undecodable PNGs (bounded, never raises).
        representation = describe_source_representation(data)
        if representation is not None:
            report["source_representation"] = representation
            _set_animation_status(representation, 0, "Animated source failed guarded decode; no frames were validated.")
        if edit_requested:
            report["gates"][EDIT_PRESERVE_ALPHA_GATE] = _state(None, "Edited output failed guarded decode; alpha preservation not measured")
        report["capability_state"] = "FAILED_QA_REGENERATE"
        report["target_compliant"] = False
        return report
    report["warnings"].extend(loaded.warnings)
    im = loaded.image

    report.update({
        "format": im.format,
        "mode": im.mode,
        "width": im.width,
        "height": im.height,
        "frames": getattr(im, "n_frames", 1),
        "source_info": {
            "has_transparency_data": bool(getattr(im, "has_transparency_data", False)),
            "transparency_key_present": "transparency" in im.info,
            "icc_profile_present": bool(im.info.get("icc_profile")),
            "gamma": im.info.get("gamma"),
            "srgb": im.info.get("srgb"),
        },
    })
    representation = describe_source_representation(data, im)
    report["source_representation"] = representation
    if representation["parse_issues"]:
        # Decodable but structurally irregular (e.g. missing IEND, bad ancillary CRC).
        report["warnings"].append("PNG structure issues: " + ", ".join(representation["parse_issues"]))
    report["gates"]["FILE_IDENTITY"] = _state(
        True,
        f"Decoded as {im.format}",
        {"pixels": loaded.pixels, "max_pixels": loaded.max_pixels},
    )

    if im.format != "PNG":
        report["warnings"].append("Current deterministic alpha metrics are PNG-first; other formats require a dedicated format profile.")

    rgba = im.convert("RGBA")
    arr = np.asarray(rgba)
    alpha = arr[:, :, 3]

    transparent_ratio = float(np.mean(alpha == 0))
    partial_ratio = float(np.mean((alpha > 0) & (alpha < 255)))
    opaque_ratio = float(np.mean(alpha == 255))
    nonzero = np.argwhere(alpha > 0)
    bbox = None
    if len(nonzero):
        y0, x0 = nonzero.min(axis=0)
        y1, x1 = nonzero.max(axis=0)
        bbox = [int(x0), int(y0), int(x1 + 1), int(y1 + 1)]

    report["alpha"] = {
        "min": int(alpha.min()),
        "max": int(alpha.max()),
        "transparent_ratio": transparent_ratio,
        "partial_alpha_ratio": partial_ratio,
        "opaque_ratio": opaque_ratio,
        "foreground_bbox": bbox,
    }

    source_has_transparency = bool(getattr(im, "has_transparency_data", False) or "A" in im.getbands() or "transparency" in im.info)
    if profile.transparency == TransparencyPolicy.FORBIDDEN:
        report["gates"]["TRANSPARENCY_CAPABILITY"] = _not_applicable("Target profile forbids transparency; absence of source alpha is acceptable")
    else:
        report["gates"]["TRANSPARENCY_CAPABILITY"] = _state(
            source_has_transparency,
            "Source exposes alpha/transparency representation" if source_has_transparency else "No source alpha/transparency representation detected",
            {"transparency_mechanism": representation["transparency_mechanism"]},
        )

    meaningful = alpha.min() < 255 and (transparent_ratio + partial_ratio) >= 0.001
    if profile.transparency == TransparencyPolicy.FORBIDDEN:
        report["gates"]["MEANINGFUL_ALPHA_USAGE"] = _state(alpha.min() == 255, "Profile forbids transparency")
    elif profile.transparency == TransparencyPolicy.LAYER_SPECIFIC:
        report["gates"]["MEANINGFUL_ALPHA_USAGE"] = _not_applicable(
            "Layer-specific profile permits but does not universally require alpha",
            {"transparent_ratio": transparent_ratio, "partial_ratio": partial_ratio},
        )
    else:
        report["gates"]["MEANINGFUL_ALPHA_USAGE"] = _state(meaningful, "Meaningful non-opaque pixels present", {"transparent_ratio": transparent_ratio, "partial_ratio": partial_ratio})

    border = np.concatenate([alpha[0, :], alpha[-1, :], alpha[:, 0], alpha[:, -1]])
    border_transparent = float(np.mean(border == 0))
    report["alpha"]["border_transparent_ratio"] = border_transparent
    if profile.border_transparency_required is None:
        report["gates"]["BORDER_EXPECTATION"] = _state(None, "Border expectation is contract-specific for this profile", {"border_transparent_ratio": border_transparent})
    elif profile.border_transparency_required:
        report["gates"]["BORDER_EXPECTATION"] = _state(border_transparent > 0, "Profile expects some transparent border", {"border_transparent_ratio": border_transparent})
    else:
        report["gates"]["BORDER_EXPECTATION"] = _state(border_transparent == 0, "Profile expects opaque border", {"border_transparent_ratio": border_transparent})

    nearly_empty = opaque_ratio + partial_ratio < 0.001
    noisy_background = 0 < partial_ratio and partial_ratio > 0.70 and opaque_ratio < 0.20
    topology_ok = not nearly_empty and not noisy_background
    report["gates"]["ALPHA_TOPOLOGY"] = _state(topology_ok, "Alpha topology basic sanity check", {"nearly_empty": nearly_empty, "near_transparent_noise_pattern": noisy_background})

    checker = detect_baked_checkerboard(im)
    report["gates"]["FAKE_CHECKERBOARD"] = _state(
        not checker.detected,
        checker.reason,
        {"score": checker.score, "tile_size": checker.tile_size, "visible_fraction": checker.visible_fraction},
    )
    forbidden = profile.transparency == TransparencyPolicy.FORBIDDEN
    edge = evaluate_edge_quality(im, transparency_forbidden=forbidden)
    if edge.status == "NOT_APPLICABLE":
        report["gates"]["EDGE_QUALITY"] = _not_applicable(edge.reason, edge.metrics)
    elif edge.status == "UNVERIFIED":
        report["gates"]["EDGE_QUALITY"] = _state(None, edge.reason, edge.metrics)
    else:
        report["gates"]["EDGE_QUALITY"] = _state(edge.status == "PASS", edge.reason, edge.metrics)
    report["gates"]["SEMANTIC_TRANSPARENCY"] = _state(None, "Requires semantic visual QA")

    width_ok = profile.width is None or im.width == profile.width
    height_ok = profile.height is None or im.height == profile.height
    bytes_ok = profile.max_bytes is None or len(data) <= profile.max_bytes
    target_ok = width_ok and height_ok and bytes_ok
    if profile.transparency == TransparencyPolicy.FORBIDDEN:
        target_ok = target_ok and alpha.min() == 255
    elif profile.transparency == TransparencyPolicy.REQUIRED:
        target_ok = target_ok and meaningful

    report["gates"]["TARGET_CONTRACT"] = _state(target_ok, "Target profile contract", {"width_ok": width_ok, "height_ok": height_ok, "file_size_ok": bytes_ok, "transparency_policy": profile.transparency.value})

    roundtrip = path.with_suffix(path.suffix + ".qa-roundtrip.png")
    try:
        rgba.save(roundtrip, "PNG")
        check = np.asarray(Image.open(roundtrip).convert("RGBA"))[:, :, 3]
        round_ok = bool(np.array_equal(alpha, check))
    finally:
        if roundtrip.exists():
            roundtrip.unlink()
    report["gates"]["ROUND_TRIP"] = _state(round_ok, "Normalized PNG round-trip alpha preservation")

    animation_uninspectable = False
    if report["frames"] > 1:
        anim = validate_animation_alpha(data, profile.transparency, max_pixels=limit, budget=budget)
        report["animation_alpha"] = anim.as_dict()
        report["gates"][ANIMATION_ALPHA_GATE] = _state(
            anim.status == "PASS",
            anim.reason,
            {
                "animation_alpha_code": anim.code,
                "failure_codes": anim.failure_codes,
                "frame_count": anim.frame_count,
                "frames_validated": anim.frames_validated,
                "first_failing_frame": anim.first_failing_frame,
                **anim.budget,
            },
        )
        animation_uninspectable = anim.code in UNINSPECTABLE_CODES
        if animation_uninspectable:
            note = (
                f"Animated {im.format} with {anim.frame_count} frames: only {anim.frames_validated} frame(s) validated "
                f"({anim.code}); the animation fails closed."
            )
            report["warnings"].append(note)
        elif anim.status == "PASS":
            note = f"Animated {im.format} with {anim.frame_count} frames: all {anim.frames_validated} frames' alpha validated."
        else:
            note = (
                f"Animated {im.format} with {anim.frame_count} frames: all {anim.frames_validated} frames validated; "
                f"first failing frame {anim.first_failing_frame} ({anim.code})."
            )
        _set_animation_status(representation, anim.frames_validated, note)
    else:
        report["gates"][ANIMATION_ALPHA_GATE] = _not_applicable("Single-frame image", {"frame_count": 1})

    meta = evaluate_metadata_policy(
        data,
        metadata_policy,
        output_image=im,
        source=metadata_source if metadata_source is not None else edit_source,
        allow_sensitive=allow_sensitive_metadata,
        max_input_bytes=max_input_bytes,
    )
    report["metadata"] = meta.as_dict()
    report["gates"][METADATA_POLICY_GATE] = _state(
        None if meta.status == "UNVERIFIED" else meta.status == "PASS",
        meta.reason,
        {
            "metadata_code": meta.code,
            "policy": meta.policy,
            "failure_codes": meta.failure_codes,
            "output_kinds": [k for k in ("exif", "xmp", "iptc", "text") if meta.output[k]["present"]],
            "icc_present": meta.output["icc"]["present"],
            "sensitive_categories": meta.output["sensitive_categories"],
        },
    )
    report["warnings"].extend(meta.warnings)
    metadata_unverified = meta.status == "UNVERIFIED"
    if metadata_unverified:
        report["warnings"].append(meta.reason)

    edit_unverified = False
    if edit_requested:
        diff = compare_alpha_files(
            edit_source, im, alpha_thresholds, max_pixels=limit, output_data=data, animation_budget=budget,
            max_input_bytes=max_input_bytes,
        )
        gate_metrics = {"alpha_diff_code": diff.code, "failure_codes": diff.failure_codes, **diff.metrics}
        report["gates"][EDIT_PRESERVE_ALPHA_GATE] = _state(
            None if diff.status == "UNVERIFIED" else diff.status == "PASS", diff.reason, gate_metrics
        )
        report["edit_alpha_diff"] = diff.as_dict()
        edit_unverified = diff.status == "UNVERIFIED"
        if edit_unverified:
            report["warnings"].append(diff.reason)

    hard_fail = any(
        gate["status"] == "FAIL"
        for name, gate in report["gates"].items()
        if name not in {"SEMANTIC_TRANSPARENCY"}
    )
    report["target_compliant"] = bool(target_ok and not hard_fail and not edit_unverified and not metadata_unverified)
    if report["target_compliant"]:
        report["capability_state"] = "VERIFIED_TARGET_COMPLIANT"
    elif edit_unverified and target_ok and not hard_fail:
        # Every inspected gate passed, but the requested edit contract could not be measured.
        report["capability_state"] = EDIT_PRESERVE_ALPHA_UNVERIFIED
    elif metadata_unverified and target_ok and not hard_fail:
        report["capability_state"] = METADATA_POLICY_UNVERIFIED
    elif report["gates"]["FILE_IDENTITY"]["status"] == "FAIL" or animation_uninspectable:
        report["capability_state"] = "FAILED_QA_REGENERATE"
    else:
        report["capability_state"] = "FAILED_QA_REPAIRABLE"
    return report


UNVERIFIED_WHEN_BYTES_UNAVAILABLE = (
    "FILE_IDENTITY",
    "TRANSPARENCY_CAPABILITY",
    "MEANINGFUL_ALPHA_USAGE",
    "BORDER_EXPECTATION",
    "ALPHA_TOPOLOGY",
    "FAKE_CHECKERBOARD",
    "EDGE_QUALITY",
    "SEMANTIC_TRANSPARENCY",
    "ROUND_TRIP",
    "TARGET_CONTRACT",
    ANIMATION_ALPHA_GATE,
    METADATA_POLICY_GATE,
)


def report_without_asset_bytes(
    *,
    visual_only: bool = False,
    profile_name: str = "repo-generic",
    source_path: str | None = None,
    reason: str | None = None,
    edit_preserve_alpha: bool = False,
) -> dict[str, Any]:
    """Tell the truth when final output bytes cannot be inspected.

    Never returns a VERIFIED_* capability state or target_compliant=True.
    """
    profile = get_profile(profile_name)
    if visual_only:
        state = "VISUAL_ONLY_NOT_FILE_VERIFIED"
        default_reason = "Only a visual preview was available; file bytes were not inspected"
    else:
        state = "NATIVE_ALPHA_REQUESTED_FILE_NOT_ACCESSIBLE"
        default_reason = "Native transparency was requested but final output bytes were not accessible"
    message = reason or default_reason
    gates = {name: _state(None, message) for name in UNVERIFIED_WHEN_BYTES_UNAVAILABLE}
    if edit_preserve_alpha:
        gates[EDIT_PRESERVE_ALPHA_GATE] = _state(None, message)
    return {
        "validator_version": __version__,
        "asset_profile": profile_name,
        "profile": asdict(profile),
        "source_path": source_path,
        "gates": gates,
        "warnings": [message],
        "repair_history": [],
        "capability_state": state,
        "target_compliant": False,
    }


def write_report(report: dict[str, Any], output: str | Path) -> None:
    Path(output).write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
