# Changelog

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
