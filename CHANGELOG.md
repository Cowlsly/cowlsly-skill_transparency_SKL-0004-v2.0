# Changelog

## 2.0.0-alpha.8

### Added
- `transparency_assurance.animation`: animation-aware alpha validation for multi-frame inputs (APNG, animated GIF, animated WebP). Every frame is decoded as Pillow presents it (the composited canvas after dispose/blend), under the same fail-closed Pillow guard as the single-image loader, holding at most one frame (two for an alpha diff) in memory.
- Bounded frame budget, checked on declared values before any frame after the first is decoded: `max_frames` (default 1000) and `max_total_frame_pixels` = frames x width x height (default `4 x max_pixels`, i.e. 200,000,000 at the default `max_pixels`). Both limits are inclusive. Exceeding either fails closed with `ANIMATION_FRAME_LIMIT_EXCEEDED` / `ANIMATION_PIXEL_BUDGET_EXCEEDED`; a frame that fails to decode gives `ANIMATION_FRAME_DECODE_FAILED` (or `ANIMATION_FRAME_SIZE_CHANGED`) with the frame index. All of these set `FAILED_QA_REGENERATE`.
- Per-frame checks: `FRAME_ALPHA_LOST` (profile requires transparency and the frame has no meaningful alpha), `FRAME_TRANSPARENCY_FORBIDDEN` (forbidding profile and the frame has any non-opaque pixel) and `FRAME_FAKE_CHECKERBOARD` (baked checkerboard). Checkerboard detection shares an 8,000,000-pixel budget across frames, and identical frames reuse an earlier result. Frames past the budget report `checkerboard: null`. Edge QA still runs on frame 0 only.
- New `ANIMATION_ALPHA` gate and a top-level `animation_alpha` report object: `status`, `code`, `failure_codes`, `frame_count`, `frames_validated`, `first_failing_frame`, `budget`, `checkerboard_frames_checked` and a per-frame summary (`index`, `status`, `failure_codes`, `mode`, `has_alpha_representation`, `duration_ms`, alpha min/max, transparent/partial/opaque/border ratios, `meaningful_alpha`, `checkerboard`). Any failing frame fails the gate. Single-frame inputs report `ANIMATION_ALPHA=NOT_APPLICABLE`; `transparency unavailable` reports it `UNVERIFIED`.
- `EDIT_PRESERVE_ALPHA` compares frame by frame when the source or the output is animated (`compare_alpha_frames()`). Metrics add `frame_comparison`, source/output frame counts, `frames_compared`, `first_failing_frame`, `failing_frames` and a per-frame list; the top-level code is the first failing frame's code. New codes: `FRAME_COUNT_MISMATCH` (fail; includes an animated source edited into a still and the reverse), `FRAMES_NOT_VERIFIABLE` (unverified: either side over budget or a frame failed to decode) and `OUTPUT_FRAMES_UNAVAILABLE` (unverified: an animated output was passed to `compare_alpha_files()` without its bytes). Single-frame pairs keep the original comparison (`frame_comparison: "single_frame"`).
- `inspect_asset(..., max_frames=, max_total_frame_pixels=)` and CLI `--max-frames` / `--max-total-frame-pixels` on `validate` and `attest`. `attest` also prints `animation_alpha_code` and `first_failing_frame` for animated inputs.
- `safe_image.pillow_guard()`: the fail-closed Pillow globals context, now re-entrant (`RLock`) so a source and an output can be held open together.
- Attestation schema: `animation_alpha` object (codes, budget, per-frame items), new `edit_alpha_diff` codes, and `source_representation.animation.validated_frames` is now an integer or null.
- `tests/test_animation.py`: 52 in-code generated positive/negative tests (293 total). Covers all-good APNG/GIF/WebP, frame 2 losing alpha in APNG/GIF/WebP, the last failing frame, aggregated failure codes, forbidding/layer-specific/allowed profiles, checkerboard in a later frame, checkerboard budget and dedupe, frame-limit and pixel-budget boundaries (inclusive), the default budget derived from `max_pixels`, a declared million-frame `acTL`, a corrupt later `fdAT` with a valid CRC, an overstated `acTL`, composited (not delta) frames, restored Pillow globals, determinism, frame-by-frame alpha diff (pass, lost alpha on frame 2, small delta on one frame, GIF), frame-count mismatch (2/4 frames and an animated source edited into a still), animated dimension mismatch, diff over budget on either side, `OUTPUT_FRAMES_UNAVAILABLE`, schema conformance and the CLI flags.

### Changed
- The "only the first frame's alpha is validated" warning is gone. `source_representation.animation.validated_frames` now records how many frames `inspect_asset` actually validated (null when the parser runs alone, 0 when guarded decode failed), and `animation.note` states the result, e.g. `Animated PNG with 3 frames: all 3 frames validated; first failing frame 1 (FRAME_ALPHA_LOST).` A warning is added only when frames could not all be validated.
- Package version `2.0.0a8`.

### Notes
- An animated input is target-compliant only if every frame passes. Under `repo-generic` (transparency REQUIRED), an animation with a deliberately fully opaque frame now fails `ANIMATION_ALPHA`. Use a `LAYER_SPECIFIC`/`ALLOWED` profile when that is intended.
- Pillow merges identical consecutive APNG frames when saving; the validator checks the frames as stored in the file.

### Still experimental
- EXIF/XMP policy and ICC preservation tests.
- Per-mode/profile calibration of alpha-diff thresholds and of the edge-QA halo heuristic.
- Semantic visual grading and a measured false-acceptance benchmark.

## 2.0.0-alpha.7

### Added
- `transparency_assurance.png_source`: PNG source-representation reporting. `describe_source_representation()` returns a deterministic `source_representation` object: `bit_depth`, `color_type`/`color_type_name`, `channels`, `interlace` (`none`/`adam7`), `has_alpha_channel`, `palette_entries`, `trns` (palette alpha counts or the single transparent colour), `transparency_mechanism`, `color_profile` (`iCCP` name, compressed/decompressed size, ICC colour space and version; `sRGB` rendering intent; `gAMA`; `cHRM`), `animation` (`acTL` frame count and plays, `fcTL` count, whether the default image is the first frame), a chunk summary, `parse_issues` and `notes`.
- `transparency_mechanism` values: `alpha_channel`, `trns_palette`, `trns_single_colour`, `none`; non-PNG fallbacks may also report `palette_transparency` (e.g. GIF index) or `colour_key`.
- `scan_png_chunks()`: a bounded chunk reader that never decodes pixels. It caps the chunk count (`MAX_CHUNKS`), rejects lengths over the PNG 2^31-1 limit, keeps only small metadata payloads, bounds `iCCP` compressed and decompressed size, checks CRCs, and turns truncation or malformed structure into stable `parse_issues` codes (`CHUNK_HEADER_TRUNCATED`, `CHUNK_DATA_TRUNCATED`, `CHUNK_LENGTH_INVALID`, `CHUNK_TYPE_INVALID`, `CHUNK_LIMIT_EXCEEDED`, `CRC_MISMATCH`, `IHDR_*`, `INVALID_BIT_DEPTH`, `PLTE_*`, `TRNS_*`, `ICCP_*`, `SRGB_INVALID`, `GAMA_INVALID`, `CHRM_INVALID`, `ACTL_INVALID`, `FCTL_INVALID`, `FRAME_COUNT_MISMATCH`, `IDAT_MISSING`, `IEND_MISSING`, `DATA_AFTER_IEND`) instead of raising.
- Non-PNG formats fall back to Pillow `mode`/`info` (`parser: "pillow_info"`).
- Reports and attestations now include `source_representation`. It is also reported for PNGs that fail guarded decode, so truncated files show how far the structure got. `TRANSPARENCY_CAPABILITY.metrics.transparency_mechanism` records the mechanism.
- APNG and other multi-frame sources are flagged (`animation.is_animated`, `frame_count`) and add a warning that only the first frame's alpha is validated (`animation.validated_frames` is always 1). Animation-aware alpha is still a separate item.
- Decodable PNGs with structural problems (for example a missing `IEND` or a bad ancillary CRC) add a `PNG structure issues: ...` warning.
- Attestation schema: `source_representation` object with enums for `parser`, `color_type`, `interlace`, `transparency_mechanism` and `srgb_rendering_intent`.
- `tests/test_png_source.py`: 87 in-code generated positive/negative tests (241 total). Covers 8/16-bit RGBA, 16-bit grey+alpha, greyscale bit depths, palette+`tRNS`, greyscale/RGB `tRNS`, `iCCP` (real sRGB profile, corrupt stream, size bounds), `sRGB`/`gAMA`/`cHRM`, APNG via Pillow `save_all` (including `default_image`), `acTL`/`fcTL` mismatch, truncation at 11 points, oversize/invalid chunks, CRC, the chunk limit, non-PNG fallbacks (JPEG, WebP, GIF, animated GIF), determinism and schema conformance.

### Notes
- 16-bit sources are reported as 16-bit, but Pillow quantises them to 8 bits for alpha metrics, so alpha differences below 8 bits are not measured. The report says so in `source_representation.notes`.
- `source_representation` does not change any gate verdict. The existing `source_info` field is kept for compatibility.

### Still experimental
- Animation-aware alpha validation (all APNG/GIF frames, plus a total-frame pixel budget).
- EXIF/XMP policy and ICC preservation tests.
- Per-mode/profile calibration of alpha-diff thresholds.
- Semantic visual grading and a measured false-acceptance benchmark.

## 2.0.0-alpha.6

### Added
- `transparency_assurance.alpha_diff`: `EDIT_PRESERVE_ALPHA` before/after alpha-diff validation. `compare_alpha_images()` / `compare_alpha_files()` diff the edited output's alpha against the pre-edit source and return a deterministic `code`, every triggered `failure_codes` entry, and measured metrics (`max_abs_delta`, `mean_abs_delta`, `changed_pixels`, `changed_fraction`, `opaque_mask_iou`, non-opaque pixel counts, alpha SHA-256s, sizes/modes, alpha-representation flags and the thresholds used).
- Stable codes: `ALPHA_PRESERVED`; failures `DIMENSION_MISMATCH`, `ALPHA_LOST`, `ALPHA_MAX_DELTA_EXCEEDED`, `ALPHA_CHANGED_FRACTION_EXCEEDED`, `ALPHA_MASK_IOU_BELOW_MIN`; capability codes `SOURCE_NOT_PROVIDED`, `SOURCE_NOT_ACCESSIBLE`, `SOURCE_LOAD_FAILED`.
- `AlphaDiffThresholds` (validated): `max_abs_delta=8`, `change_tolerance=2`, `max_changed_fraction=0.001`, `min_mask_iou=0.995`, `mask_threshold=128`.
- `inspect_asset(..., edit_preserve_alpha=, edit_source=, alpha_thresholds=)` adds an `EDIT_PRESERVE_ALPHA` gate (code in `metrics.alpha_diff_code`) and a top-level `edit_alpha_diff` object. The source is decoded with `load_image_guarded` under the same `max_pixels`.
- CLI: `--source`/`--reference`, `--edit-preserve-alpha`, `--alpha-max-delta`, `--alpha-change-tolerance`, `--alpha-max-changed-fraction`, `--alpha-min-iou`, `--alpha-mask-threshold` on `validate` and `attest`; `attest` output now also prints `capability_state` (and `edit_alpha_diff_code` when present); `unavailable --edit-preserve-alpha` adds an UNVERIFIED gate.
- New capability state `EDIT_PRESERVE_ALPHA_UNVERIFIED`: alpha preservation was requested but no usable source was available. Never `target_compliant`; other gate failures take precedence.
- Attestation schema: `EDIT_PRESERVE_ALPHA_UNVERIFIED`, `edit_alpha_diff` and `load_failure_code`.
- `tests/test_edit_preserve_alpha.py`: 44 in-code generated positive/negative tests (154 total).

### Still experimental
- APNG/frame-aware validation (alpha diff compares the first frame only) and richer PNG source-representation reporting.
- EXIF/XMP policy and ICC preservation tests.
- Per-mode/profile calibration of alpha-diff thresholds.
- Semantic visual grading and a measured false-acceptance benchmark.

## 2.0.0-alpha.5

### Added
- `transparency_assurance.safe_image.load_image_guarded()`: a single guarded decode path for untrusted asset bytes. Empty, non-image, corrupt, truncated and oversized inputs raise `ImageLoadError` with a stable `failure_code` (`EMPTY_FILE`, `UNIDENTIFIED_IMAGE`, `TRUNCATED_IMAGE`, `CORRUPT_IMAGE`, `INVALID_DIMENSIONS`, `DECOMPRESSION_BOMB`).
- Configurable decompression-bomb guard: `inspect_asset(..., max_pixels=N)`, `boundary_connected_flat_repair(..., max_pixels=N)` and `--max-pixels` on the `validate`, `attest`, `contact-sheet` and `repair` CLI commands (default 50,000,000). The limit is inclusive, checked against the *declared* header size before pixel data is decoded, and Pillow's `DecompressionBombWarning`/`DecompressionBombError` remain mapped to failures as a second line of defence.
- `tests/test_safe_image.py`: 45 in-code generated positive/negative tests (no binary fixtures) for non-image bytes, PNGs truncated at several points, CRC bit-flips, valid-CRC corrupt or short pixel streams, truncated JPEG, header-declared 10-gigapixel bombs, the Pillow warning-only zone, inclusive limit boundaries, Pillow global restoration, invalid limits, valid PNG/JPEG/GIF/WebP loads, and repair/CLI failure paths.

### Fixed
- Corrupt or truncated pixel data that passed `Image.verify()` (for example a valid-CRC but broken `IDAT` stream, or a truncated JPEG) previously crashed `inspect_asset()` with an uncaught `OSError`; it now fails closed with `FILE_IDENTITY=FAIL` and `FAILED_QA_REGENERATE`.
- A caller setting `ImageFile.LOAD_TRUNCATED_IMAGES = True` or `Image.MAX_IMAGE_PIXELS = None` can no longer turn a truncated or oversized image into a partial-pixel pass; the guard forces both for the duration of the decode and restores them afterwards.
- `repair` and `contact-sheet` no longer decode sources unguarded; on a load failure they write no output, print an `IMAGE_LOAD_FAILED` JSON payload and exit 2.
- `validator_version` in reports now comes from the package version instead of a stale hard-coded `2.0.0a3`.

### Changed
- Failed-decode reports add a top-level `load_failure_code` and `FILE_IDENTITY.metrics` (`failure_code`, `max_pixels`, and declared `width`/`height`/`pixels` when known). Successful reports record `pixels` and `max_pixels` in `FILE_IDENTITY.metrics`.
- The SHA-256, file size and decoded pixels in a report now all come from a single read of the file bytes.
- Package version `2.0.0a5`.

### Still experimental
- `EDIT_PRESERVE_ALPHA` before/after alpha-diff validation.
- APNG/frame-aware validation (the pixel guard applies per frame; there is no total-frame budget yet) and richer PNG source-representation reporting.
- EXIF/XMP policy and ICC preservation tests.
- Semantic visual grading and a measured false-acceptance benchmark.

## 2.0.0-alpha.4

### Added
- Deterministic 34-case synthetic fixture corpus (`tests/fixtures/corpus.py`) with parametrized regression coverage for clean cutouts, known failure modes, legitimate edge structure, and built-in target profiles.
- Pinned dependency lockfiles: `requirements.lock` and `requirements-dev.lock`, compiled with `uv pip compile` for Python 3.12. CI now installs from the dev lockfile.

### Still experimental
- Semantic visual grading.
- APNG/frame-aware validation and richer PNG source-representation reporting.
- A measured false-acceptance benchmark on a held-out/generated challenge suite.
- EXIF/XMP policy and animation-aware alpha (remaining P1).

## 2.0.0-alpha.3

### Added
- Mode-aware `EDGE_QUALITY` gate that distinguishes white/grey matte halos and chroma spill from legitimate contact shadows, glow, hair/fur, and glass/smoke translucency.
- Direct positive and negative regression fixtures for each of those edge modes.
- `report_without_asset_bytes()` and a `transparency unavailable` CLI command for environments where final output bytes cannot be inspected.
- Direct tests for missing files, visual-only previews, corrupt/truncated images, decompression bombs, nearly-empty alpha, and opaque-border contract failures.

### Changed
- `EDGE_QUALITY` is now an active hard gate. A halo or chroma-spill failure makes the asset non-compliant instead of leaving the gate unverified.
- Missing files now report `NATIVE_ALPHA_REQUESTED_FILE_NOT_ACCESSIBLE` rather than `FAILED_QA_REGENERATE`, so the validator never claims a verified or regenerate-after-QA state when bytes were not inspected.
- Package and validator version set to `2.0.0a3`.

### Still experimental
- Semantic visual grading.
- APNG/frame-aware validation.
- Expanded 30–50 fixture corpus and an empirical false-acceptance benchmark.
- PNG source-representation reporting, EXIF/XMP policy, and dependency lockfile (P1).

## 2.0.0-alpha.2

### Added
- Conservative spatial fake-checkerboard detector that ignores RGB hidden beneath fully transparent pixels.
- Direct checkerboard positive/negative regression tests.
- Linear-light sRGB compositing utilities and multi-background QA contact-sheet support.
- CLI `contact-sheet`, `attest`, and `profiles` commands.
- Machine-readable QA attestation JSON schema.
- Target-profile JSON records for Google Play app icons and feature graphics, Android adaptive icon layers, PWA maskable icons, and Apple icon foreground/background layers.

### Changed
- Checkerboard QA is now an active structural gate rather than an unverified placeholder.
- Layer-specific target profiles no longer incorrectly require transparency in every asset.
- Capability states remain conservative when semantic/edge QA is unavailable.

### Still experimental
- Mode-aware halo/chroma-spill grading.
- Semantic visual grading.
- APNG/frame-aware validation.
- Large deterministic fixture corpus and empirical false-acceptance benchmark.

## 2.0.0-alpha.1

Initial Transparency Assurance v2 scaffold.

- Added canonical SKL-0004 v2 workflow.
- Added target-aware asset profiles and transparency policies.
- Added deterministic PNG/alpha validator with machine-readable QA report.
- Added conservative boundary-connected flat-background repair.
- Added CLI entry point.
- Added regression tests and GitHub Actions CI.
- Added security guidance and capability-state model.

This alpha is not yet production-ready.
