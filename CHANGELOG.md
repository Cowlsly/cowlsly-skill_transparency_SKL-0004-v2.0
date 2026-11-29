# Changelog

## 2.0.0-alpha.12

Fixes for the two automated review (chatgpt-codex-connector) findings on PR #11. Both were reproduced against `2.0.0a11` and have regression tests in `tests/test_review_fixes_2.py` (15 tests).

### Fixed (false acceptance)
- Metadata (#11): XMP `xmlns` declarations are resolved like an XML parser would before namespace matching (numeric character references, the five predefined entities, attribute-value whitespace). `xmlns:exif="http://ns.adobe.com/exif/1.0&#x2f;"` with `exif:GPSLatitude` previously passed the default policy; it now fails `GPS_PRESENT`. A declaration that cannot be resolved safely (DTD-defined entity, out-of-range code point, stray `&`) no longer suppresses the conventional-prefix fallback, so it fails closed.

### Fixed (correctness)
- Input budget (#11): a raised `--max-input-bytes` is now forwarded to the guarded decode of the asset (`inspect_asset`) and of the edit source (`compare_alpha_files`). Previously the bounded read honoured the override but the decode re-applied the 256 MiB default and refused the file.

### Changed
- Package version `2.0.0a12`.

## 2.0.0-alpha.11

Fixes for the automated review (chatgpt-codex-connector) findings on PRs #3–#10. Each finding was reproduced against the code before it was fixed and has a regression test in `tests/test_review_fixes.py` (46 tests).

### Fixed (false acceptance)
- Metadata (#9): sensitive PNG text keywords past the 64-keyword report cap (`GPSLatitude`, `Location`, `SerialNumber`, ...) are now classified, so they fail the gate. The report itself stays bounded.
- Metadata (#9): XMP properties are classified by resolved namespace URI and local name, not by serialisation prefix. Any prefix and the default namespace are handled, e.g. `xmlns:e="http://ns.adobe.com/exif/1.0/"` with `e:GPSLatitude`. Conventional prefixes without a declaration still fail closed.
- Metadata (#9): `preserve` with a `--metadata-source` that is not a recognised image, or whose inventory is incomplete (truncated or malformed), is now `UNVERIFIED` with the new code `METADATA_SOURCE_UNUSABLE` instead of `PASS`.
- Edge QA (#3): inward colour sampling skips fringe pixels whose alpha equals or is below the pixel's own. It prefers the first core pixel within 12 steps, otherwise the highest-alpha pixel above its own, and falls back to the global core colour. A multi-pixel equal-alpha green ring around a blue subject now fails `chroma_spill` (it previously passed as `glow`).
- PNG source (#7): an APNG with a separate default image and `acTL.num_frames == 1` is reported as `is_animated: true`, with a note saying the default image is not part of the animation.

### Fixed (false rejection / correctness)
- Edge QA (#3): composite-on-black brightness alone no longer forces a halo. The ring must also be brighter than its inward subject sample (`ring_inward_luma_gap` >= 20, new metric). A white or grey subject with ordinary antialiasing now passes; white matte rings on coloured or dark subjects still fail.
- Repair (#9): the source ICC profile is carried over only when it is an RGB profile on an RGB-family image. GRAY and CMYK profiles are colour-managed into sRGB, with the sRGB profile embedded (fixed header date, so output is reproducible). Incompatible or unusable profiles are dropped rather than mislabelling the RGB output. New `icc_action` field: `preserved` / `converted_to_srgb` / `dropped_incompatible` / `none`. `icc_profile_preserved` is true only for `preserved`.
- Schema (#3): `qa-attestation.schema.json` accepts reports made without bytes (`VISUAL_ONLY_NOT_FILE_VERIFIED`, `NATIVE_ALPHA_REQUESTED_FILE_NOT_ACCESSIBLE`). In those reports `sha256`/`file_size_bytes` are absent, `source_path` may be null and `target_compliant` must be false. Every other report still requires the byte fields and a string `source_path`.
- Schema (#7): an unsupported IHDR colour type (e.g. 5) is reported as `color_type: null` alongside `IHDR_INVALID`, so failure attestations validate.

### Fixed (robustness / resource bounds)
- Input budget (#5): new `max_input_bytes` (`--max-input-bytes`, default 256 MiB) on `inspect_asset`, `load_image_guarded`, `compare_alpha_files`, `evaluate_metadata_policy` and `repair`. Oversized files are refused before buffering (new load failure code `INPUT_TOO_LARGE`, `FAILED_QA_REGENERATE`) and hashed in constant memory for the report. Oversized edit and metadata sources are `UNVERIFIED`.
- Source read errors (#6, also #9): `PermissionError`, a file removed between the check and the read, and other `OSError`s on the edit source give `EDIT_PRESERVE_ALPHA` `UNVERIFIED` (`SOURCE_NOT_ACCESSIBLE`), and on the metadata source `METADATA_SOURCE_NOT_ACCESSIBLE`, instead of crashing `validate`/`attest`. An unreadable asset reports `NATIVE_ALPHA_REQUESTED_FILE_NOT_ACCESSIBLE`.
- PNG chunks (#7): chunk-type de-duplication is linear (`dict.fromkeys`). CRCs are computed incrementally over a `memoryview`, without copying payloads. The metadata walk slices only metadata chunks (never `IDAT`).
- Edge QA (#3): disk dilation and erosion expand only boundary pixels. The result is exact (checked against brute force) at O(perimeter x disk) cost; a 2048x2048 subject with a 20 px soft surround went from about 261 s to about 2 s.
- Release (#10): `scripts/reproducible_build.py` removes stale `*.whl`, `*.tar.gz` and `SHA256SUMS` from the output directory before copying the verified artefacts, so `dist/*` always matches `SHA256SUMS`.

### Changed
- Package version `2.0.0a11`.

## 2.0.0-alpha.10

### Added
- Reproducible release build: `scripts/reproducible_build.py` copies only git-tracked files into a temporary tree, builds the sdist and wheel twice with `SOURCE_DATE_EPOCH` (default: `HEAD` commit time) and the pinned backend (`--no-isolation`), re-packs the sdist deterministically (sorted members, fixed mtimes, uid/gid 0, empty owner names, fixed gzip header), fails unless both builds are byte-identical, and writes `dist/SHA256SUMS`. `--require-clean` refuses a dirty worktree; `--once` skips the comparison.
- `requirements-release.in` / `requirements-release.lock`: pinned build toolchain (`build` 1.6.1, `setuptools` 80.10.2, `wheel` 0.48.0).
- `MANIFEST.in`: the sdist now ships `schemas/`, `profiles/`, `tests/fixtures/`, `tests/__init__.py`, the lockfiles, `scripts/` and the docs, so its own test suite runs (previously the sdist lacked `schemas/` and `tests/fixtures/`, so the tests could not run from it).
- `RELEASING.md`: version scheme, stage definitions (alpha/beta/rc/final), lockfile refresh commands, reproducible-build procedure and a release checklist.
- `tests/test_release.py` (23 tests): version consistency across `pyproject.toml`, `__version__`, the top `CHANGELOG.md` heading, README and handoff status, and the trove `Development Status`; complete packaging metadata; every lockfile fully pinned, runtime lock equal to declared dependencies, dev lock a consistent superset, release lock covering the build backend, locked versions inside declared ranges; schemas are valid JSON; `profiles/*.json` agree with the built-in `PROFILES`; no stray/generated files, secrets or conflict markers tracked; CI workflow shape; and, when the release toolchain is installed, a double build that must be byte-identical with a normalised, self-contained sdist and a wheel holding only the package and its metadata.

### Changed
- CI (`.github/workflows/ci.yml`) now runs on `push` to `main` and on pull requests (previously `workflow_dispatch` only): locked Python 3.12 tests; a reproducible-build job that builds twice, installs the wheel and runs the extracted sdist's own test suite, and uploads `dist/`; and an unlocked Python 3.11 test job for the declared `requires-python`. Free GitHub-hosted runners only; no secrets.
- Packaging metadata: SPDX `license = "Apache-2.0"` with `license-files` (PEP 639; removes the setuptools deprecation warning), keywords, classifiers (`Development Status :: 3 - Alpha`), project URLs, `include-package-data = false`. Build backend bounded to `setuptools>=77,<81`, `wheel>=0.45,<1`.
- Package version `2.0.0a10`.

### Notes
- Stays alpha rather than `2.0.0b1`: with this entry every P1 roadmap item is ticked, but `PROJECT_HANDOFF.md` §14 requires "no known false-acceptance bug in core gates" before merge readiness, and automated review on the stacked PRs still lists open false-acceptance findings (e.g. sensitive PNG text keywords beyond the 64-keyword report cap, XMP GPS properties under a non-`exif` namespace prefix, an unusable `--metadata-source` passing `preserve`, edge-QA halo/spill heuristics). Those should be fixed before a beta.
- The wheel is byte-for-byte reproducible from the same commit and locks; the sdist is reproducible after the script's normalisation (plain `python -m build` sdists are not, because setuptools keeps filesystem mtimes and the gzip timestamp).
- The locked NumPy 2.5.x needs Python ≥ 3.12; Python 3.11 users resolve an older NumPy from the declared ranges.

## 2.0.0-alpha.9

### Added
- `transparency_assurance.metadata_policy`: deterministic EXIF/XMP/IPTC/text metadata inventory and policy. `describe_metadata()` walks container structure only (no pixel decode): PNG chunks (`eXIf`, `tEXt`/`zTXt`/`iTXt`, `XML:com.adobe.xmp`, legacy `Raw profile type exif|app1|xmp|iptc|8bim`, `iCCP`), WebP RIFF chunks (`EXIF`, `XMP `, `ICCP`) and JPEG markers up to SOS (APP1 Exif, APP1 XMP and extended XMP, APP2 `ICC_PROFILE` reassembled across segments, APP13 Photoshop/IPTC, COM). Other formats (e.g. GIF) fall back to Pillow `info`.
- Bounded EXIF IFD walk (`parse_exif()`): IFD0/IFD1, Exif, GPS and Interop IFDs, little/big endian, at most 16 IFDs and 1024 entries each, loop-safe. Reports tag names (`ifd0:Make`, `exif:BodySerialNumber`, `gps:0x0002`), GPS tag count and the orientation number. Malformed EXIF gives `EXIF_MALFORMED` / `EXIF_IFD_LIMIT_EXCEEDED` and never raises.
- Inventory per kind: `exif`, `xmp` (packets, bytes, GPS), `iptc`, `text` (count, bytes, keywords, at most 64, control characters replaced), `icc` (size and SHA-256 of the decompressed profile, so PNG/WebP/JPEG copies of the same profile compare equal), `sensitive_categories` (`gps`, `location`, `device_serial`, `owner_identity`, `timestamps`, `generation_parameters` e.g. Stable Diffusion `parameters`/ComfyUI `workflow`, `edit_history`, `maker_note`, `free_text`) and `parse_issues` (`TEXT_CHUNK_MALFORMED`, `TEXT_INFLATE_FAILED` with a 4 MiB inflate cap, `TEXT_KEYWORD_LIMIT_EXCEEDED`, `XMP_SCAN_TRUNCATED`, `JPEG_STRUCTURE_INVALID`, `JPEG_SEGMENT_TRUNCATED`, `JPEG_SEGMENT_LIMIT_EXCEEDED`, `RIFF_CHUNK_TRUNCATED`, `RIFF_CHUNK_LIMIT_EXCEEDED`, `PNG_SCAN_INCOMPLETE`). Metadata values (GPS coordinates, serials, names, prompts, comments) are never copied into reports or attestations.
- `METADATA_POLICY` gate and a top-level `metadata` report object (`policy`, `status`, `code`, `failure_codes`, `reason`, `allow_sensitive`, `source_path`, `output`, `source`, `warnings`) via `evaluate_metadata_policy()`:
  - `report` (default): inventory only.
  - `strip`: `EXIF_PRESENT` / `XMP_PRESENT` / `IPTC_PRESENT` / `TEXT_PRESENT` fail (`METADATA_NOT_STRIPPED`). ICC profiles are colour data and are allowed.
  - `preserve`: every kind present in the source must be in the output (`EXIF_LOST` / `XMP_LOST` / `IPTC_LOST` / `TEXT_LOST`, code `METADATA_LOST`) and the ICC profile must be byte-identical (`ICC_LOST`, `ICC_CHANGED`). Without a usable source the gate is `UNVERIFIED` (`METADATA_SOURCE_NOT_PROVIDED` / `METADATA_SOURCE_NOT_ACCESSIBLE`), `target_compliant` is False and the state is the new `METADATA_POLICY_UNVERIFIED`.
  - Under every policy, GPS, location or device-serial metadata in the output fails (`GPS_PRESENT`, `LOCATION_PRESENT`, `DEVICE_SERIAL_PRESENT`, code `SENSITIVE_METADATA_PRESENT`) unless `allow_sensitive_metadata=True`. Other categories add a warning only.
  - With a source: a rotating EXIF orientation (5-8) dropped from a non-square output whose dimensions were not swapped fails `ORIENTATION_LOST`; other dropped orientations warn. Under `report`/`strip`, a source ICC profile missing from the output adds an `ICC_LOST` warning.
- `inspect_asset(..., metadata_policy=, metadata_source=, allow_sensitive_metadata=)`; `metadata_source` defaults to `edit_source`. CLI `--metadata-policy {report,strip,preserve}`, `--metadata-source` (does not enable `EDIT_PRESERVE_ALPHA`) and `--allow-sensitive-metadata` on `validate` and `attest`; `attest` prints `metadata_code`.
- `transparency unavailable` reports `METADATA_POLICY` as `UNVERIFIED`.
- Attestation schema: `metadata` object with enums for policy, codes, failure codes, parser and categories; `METADATA_POLICY_UNVERIFIED` capability state. Asset-contract schema: `metadata_policy` is now `report` / `strip` / `preserve` / null.
- `tests/test_metadata_policy.py`: 110 in-code generated positive/negative tests (403 total). Covers clean PNG/WebP/JPEG, EXIF with GPS/serial/orientation in all three containers, `Exif\0\0`-prefixed and big-endian EXIF, malformed and looping IFDs, XMP in PNG iTXt (compressed and plain)/WebP/JPEG/extended XMP, text keyword categories, zTXt/iTXt, malformed text chunks, an inflate bomb, legacy raw profiles, keyword limits and sanitising, JPEG COM/IPTC, the GIF fallback, truncated PNG/WebP/JPEG, the JPEG segment limit, determinism, no value leakage, all three policies, `allow_sensitive`, orientation loss vs. baked rotation, ICC detection/hash across containers, multi-segment JPEG ICC, ICC lost/changed, `repair` ICC preservation, schema conformance and the CLI flags.

### Changed
- `repair` (`boundary_connected_flat_repair`) now carries the source ICC profile into its output and reports `icc_profile_preserved` and `metadata_stripped: true`. It still writes no EXIF/XMP/text metadata.
- Package version `2.0.0a9`.

### Notes
- Default behaviour change: an output carrying GPS, location or device-serial metadata now fails `METADATA_POLICY` (and so is not target-compliant) even under the default `report` policy. Use `--allow-sensitive-metadata` when that metadata is intended.
- Sensitive-category detection is name-based (EXIF tag ids, XMP property names, PNG text keywords); it does not read values, so a GPS IFD or XMP GPS property counts even if empty. IPTC blocks are not parsed and are always treated as `owner_identity`.

### Still experimental
- ICC normalisation (deliberate conversion to sRGB) is not implemented; only presence/identity is checked.
- Per-mode/profile calibration of alpha-diff thresholds and of the edge-QA halo heuristic.
- Semantic visual grading and a measured false-acceptance benchmark.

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
