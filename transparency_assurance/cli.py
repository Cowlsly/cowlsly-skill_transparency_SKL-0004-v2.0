from __future__ import annotations

import argparse
import json
from pathlib import Path

from .alpha_diff import AlphaDiffThresholds
from .animation import DEFAULT_MAX_FRAMES, FRAME_BUDGET_MULTIPLIER
from .composite import DEFAULT_BACKGROUNDS, make_contact_sheet
from .metadata_policy import POLICIES, REPORT
from .profiles import PROFILES
from .repair import boundary_connected_flat_repair
from .safe_image import DEFAULT_MAX_INPUT_BYTES, DEFAULT_MAX_PIXELS, ImageLoadError, load_image_guarded
from .validator import inspect_asset, report_without_asset_bytes, write_report


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def _fraction(value: str) -> float:
    number = float(value)
    if not 0.0 <= number <= 1.0:
        raise argparse.ArgumentTypeError("must be a number between 0 and 1")
    return number


def _alpha_level(value: str) -> int:
    number = int(value)
    if not 0 <= number <= 255:
        raise argparse.ArgumentTypeError("must be an integer between 0 and 255")
    return number


def _add_edit_alpha_options(cmd: argparse.ArgumentParser) -> None:
    defaults = AlphaDiffThresholds()
    group = cmd.add_argument_group("EDIT_PRESERVE_ALPHA", "Diff the output's alpha against the pre-edit source image")
    group.add_argument("--source", "--reference", dest="edit_source", default=None, help="Pre-edit source image; enables the EDIT_PRESERVE_ALPHA gate")
    group.add_argument("--edit-preserve-alpha", action="store_true", help="Require alpha preservation; without --source the gate is UNVERIFIED and the asset is not compliant")
    group.add_argument("--alpha-max-delta", type=_alpha_level, default=defaults.max_abs_delta, help=f"Max per-pixel |alpha delta| (default {defaults.max_abs_delta})")
    group.add_argument("--alpha-change-tolerance", type=_alpha_level, default=defaults.change_tolerance, help=f"Delta above which a pixel counts as changed (default {defaults.change_tolerance})")
    group.add_argument("--alpha-max-changed-fraction", type=_fraction, default=defaults.max_changed_fraction, help=f"Max fraction of changed pixels (default {defaults.max_changed_fraction})")
    group.add_argument("--alpha-min-iou", type=_fraction, default=defaults.min_mask_iou, help=f"Min IoU of opaque masks (default {defaults.min_mask_iou})")
    group.add_argument("--alpha-mask-threshold", type=_alpha_level, default=defaults.mask_threshold, help=f"Alpha level counted as opaque region (default {defaults.mask_threshold})")


def _add_animation_options(cmd: argparse.ArgumentParser) -> None:
    group = cmd.add_argument_group("Animation budget", "Bounds on frame decoding for APNG / animated GIF / animated WebP")
    group.add_argument("--max-frames", type=_positive_int, default=DEFAULT_MAX_FRAMES, help=f"Maximum declared frame count (default {DEFAULT_MAX_FRAMES})")
    group.add_argument(
        "--max-total-frame-pixels", type=_positive_int, default=None,
        help=f"Maximum frames*width*height decoded (default {FRAME_BUDGET_MULTIPLIER} x --max-pixels)",
    )


def _add_metadata_options(cmd: argparse.ArgumentParser) -> None:
    group = cmd.add_argument_group("Metadata policy", "EXIF/XMP/IPTC/text metadata inventory and METADATA_POLICY gate")
    group.add_argument(
        "--metadata-policy", choices=POLICIES, default=REPORT,
        help="report (default): inventory only; strip: output must carry no EXIF/XMP/IPTC/text; preserve: keep every metadata kind and the ICC profile from the source",
    )
    group.add_argument("--metadata-source", default=None, help="Source image for metadata comparison (default: --source)")
    group.add_argument(
        "--allow-sensitive-metadata", action="store_true",
        help="Do not fail on GPS, location or device-serial metadata in the output (still reported)",
    )


def _inspect(args: argparse.Namespace) -> dict:
    try:
        thresholds = AlphaDiffThresholds(
            max_abs_delta=args.alpha_max_delta,
            change_tolerance=args.alpha_change_tolerance,
            max_changed_fraction=args.alpha_max_changed_fraction,
            min_mask_iou=args.alpha_min_iou,
            mask_threshold=args.alpha_mask_threshold,
        )
    except ValueError as exc:
        raise SystemExit(f"transparency: error: {exc}") from exc
    return inspect_asset(
        args.asset,
        args.profile,
        max_pixels=args.max_pixels,
        edit_preserve_alpha=args.edit_preserve_alpha,
        edit_source=args.edit_source,
        alpha_thresholds=thresholds,
        max_frames=args.max_frames,
        max_total_frame_pixels=args.max_total_frame_pixels,
        metadata_policy=args.metadata_policy,
        metadata_source=args.metadata_source,
        allow_sensitive_metadata=args.allow_sensitive_metadata,
        max_input_bytes=args.max_input_bytes,
    )


def _load_failure(exc: ImageLoadError) -> None:
    print(json.dumps({"error": "IMAGE_LOAD_FAILED", "detail": exc.detail, **exc.metrics()}, indent=2, sort_keys=True))
    raise SystemExit(2)


def main() -> None:
    parser = argparse.ArgumentParser(prog="transparency")
    sub = parser.add_subparsers(dest="command", required=True)

    validate = sub.add_parser("validate", help="Validate an asset against a target profile")
    validate.add_argument("asset")
    validate.add_argument("--max-pixels", type=_positive_int, default=DEFAULT_MAX_PIXELS, help="Decompression-bomb guard: maximum declared width*height")
    validate.add_argument("--max-input-bytes", type=_positive_int, default=DEFAULT_MAX_INPUT_BYTES, help="Maximum file size read into memory, for the asset and any source (default 256 MiB)")
    validate.add_argument("--profile", default="repo-generic", choices=sorted(PROFILES))
    validate.add_argument("--json", dest="json_path")
    _add_edit_alpha_options(validate)
    _add_animation_options(validate)
    _add_metadata_options(validate)

    attest = sub.add_parser("attest", help="Write a machine-readable QA attestation")
    attest.add_argument("asset")
    attest.add_argument("--max-pixels", type=_positive_int, default=DEFAULT_MAX_PIXELS, help="Decompression-bomb guard: maximum declared width*height")
    attest.add_argument("--max-input-bytes", type=_positive_int, default=DEFAULT_MAX_INPUT_BYTES, help="Maximum file size read into memory, for the asset and any source (default 256 MiB)")
    attest.add_argument("--profile", default="repo-generic", choices=sorted(PROFILES))
    attest.add_argument("--json", dest="json_path", required=True)
    _add_edit_alpha_options(attest)
    _add_animation_options(attest)
    _add_metadata_options(attest)

    sheet = sub.add_parser("contact-sheet", help="Create linear-light QA composites on contrasting backgrounds")
    sheet.add_argument("asset")
    sheet.add_argument("--max-pixels", type=_positive_int, default=DEFAULT_MAX_PIXELS, help="Decompression-bomb guard: maximum declared width*height")
    sheet.add_argument("--max-input-bytes", type=_positive_int, default=DEFAULT_MAX_INPUT_BYTES, help="Maximum file size read into memory, for the asset and any source (default 256 MiB)")
    sheet.add_argument("--output", required=True)

    repair = sub.add_parser("repair", help="Conservatively repair a flat boundary-connected background")
    repair.add_argument("asset")
    repair.add_argument("--max-pixels", type=_positive_int, default=DEFAULT_MAX_PIXELS, help="Decompression-bomb guard: maximum declared width*height")
    repair.add_argument("--max-input-bytes", type=_positive_int, default=DEFAULT_MAX_INPUT_BYTES, help="Maximum file size read into memory, for the asset and any source (default 256 MiB)")
    repair.add_argument("--output", required=True)
    repair.add_argument("--tolerance", type=float, default=18.0)

    unavailable = sub.add_parser(
        "unavailable",
        help="Emit a truthful report when final asset bytes cannot be inspected",
    )
    unavailable.add_argument("--visual-only", action="store_true", help="Only a visual preview was available")
    unavailable.add_argument("--profile", default="repo-generic", choices=sorted(PROFILES))
    unavailable.add_argument("--json", dest="json_path")
    unavailable.add_argument("--source-path", default=None)
    unavailable.add_argument("--edit-preserve-alpha", action="store_true", help="Include an UNVERIFIED EDIT_PRESERVE_ALPHA gate")

    profiles = sub.add_parser("profiles", help="List built-in target profiles")

    args = parser.parse_args()

    if args.command == "validate":
        report = _inspect(args)
        if args.json_path:
            write_report(report, args.json_path)
        print(json.dumps(report, indent=2, sort_keys=True))
        raise SystemExit(0 if report.get("target_compliant") else 2)

    if args.command == "attest":
        report = _inspect(args)
        write_report(report, args.json_path)
        summary = {"attestation": args.json_path, "target_compliant": report.get("target_compliant"), "capability_state": report.get("capability_state")}
        if "edit_alpha_diff" in report:
            summary["edit_alpha_diff_code"] = report["edit_alpha_diff"]["code"]
        if "animation_alpha" in report:
            summary["animation_alpha_code"] = report["animation_alpha"]["code"]
            summary["first_failing_frame"] = report["animation_alpha"]["first_failing_frame"]
        if "metadata" in report:
            summary["metadata_code"] = report["metadata"]["code"]
        print(json.dumps(summary, indent=2))
        raise SystemExit(0 if report.get("target_compliant") else 2)

    if args.command == "contact-sheet":
        try:
            im = load_image_guarded(args.asset, max_pixels=args.max_pixels, max_input_bytes=args.max_input_bytes).image
        except ImageLoadError as exc:
            _load_failure(exc)
        output = make_contact_sheet(im, DEFAULT_BACKGROUNDS, args.output)
        print(json.dumps({"contact_sheet": str(output), "backgrounds": [name for name, _ in DEFAULT_BACKGROUNDS]}, indent=2))
        return

    if args.command == "repair":
        try:
            result = boundary_connected_flat_repair(
                args.asset, args.output, args.tolerance, max_pixels=args.max_pixels, max_input_bytes=args.max_input_bytes
            )
        except ImageLoadError as exc:
            _load_failure(exc)
        print(json.dumps(result, indent=2, sort_keys=True))
        return

    if args.command == "unavailable":
        report = report_without_asset_bytes(
            visual_only=args.visual_only,
            profile_name=args.profile,
            source_path=args.source_path,
            edit_preserve_alpha=args.edit_preserve_alpha,
        )
        if args.json_path:
            write_report(report, args.json_path)
        print(json.dumps(report, indent=2, sort_keys=True))
        raise SystemExit(2)

    if args.command == "profiles":
        print(json.dumps({name: {"transparency": p.transparency.value, "width": p.width, "height": p.height, "max_bytes": p.max_bytes, "notes": p.notes} for name, p in sorted(PROFILES.items())}, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
