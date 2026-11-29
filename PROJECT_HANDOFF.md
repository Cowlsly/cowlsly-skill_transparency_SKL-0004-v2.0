# PROJECT HANDOFF — Marla Transparency Assurance SKL-0004 v2

**Prepared:** 27 August 2026  
**Updated:** 30 November 2026 (Australia/Perth)  
**Project:** `cowlsly-skill_transparency_SKL-0004-v2.0`  
**Status:** Active development, pre-release alpha (`2.0.0a12`)  
**Primary goal:** Turn transparency handling into a target-aware, verifiable, repair-before-regeneration assurance system for Marla-AI and downstream repo workflows.

**30 November 2026, ~2:45 AM AWST (finisher run).** Stacked branch `finisher/review-fixes-2` on `finisher/review-fixes-1` fixes the two automated review findings on #11, both verified and covered by `tests/test_review_fixes_2.py` (15 tests, 487 total). False acceptance: an XMP namespace declaration written with XML character references (`xmlns:exif="http://ns.adobe.com/exif/1.0&#x2f;"`) was matched literally, so GPS passed the default policy; `xmlns` values are now resolved like an XML parser would (numeric and predefined entity references, attribute whitespace), and a declaration that cannot be resolved (DTD entity, invalid code point, stray `&`) keeps the conventional-prefix fallback. Correctness: a raised `--max-input-bytes` was not forwarded to the guarded decode of the asset or of the edit source, so files above 256 MiB were refused even with the override. Package `2.0.0a12`. Merge order: #3 → … → #11 → #12.

**30 November 2026, ~2:00 AM AWST (finisher run).** Stacked branch `finisher/review-fixes-1` on `finisher/p1-release-reproducibility` works through the 15 automated review findings on #3–#10 (chatgpt-codex-connector). Each was checked against the code and reproduced; all 15 were valid and are fixed with regression tests in `tests/test_review_fixes.py` (46 tests, 472 total). False-acceptance fixes: sensitive PNG text keywords past the 64-keyword report cap are now classified; XMP is classified by namespace URI, not prefix; an unrecognised or incomplete `--metadata-source` leaves `preserve` `UNVERIFIED` (`METADATA_SOURCE_UNUSABLE`); multi-pixel equal-alpha chroma-spill rings are compared against the subject, not against themselves; an APNG with a separate default image and one animation frame is reported as animated. Correctness and robustness fixes: same-colour antialiased rings are no longer called halos; `repair` never embeds a CMYK or grey ICC profile in RGB output; unreadable sources give `UNVERIFIED`, not a crash; a `--max-input-bytes` budget (default 256 MiB) applies before buffering; colour types the schema does not allow are normalised to null; the attestation schema accepts reports made without bytes; chunk de-duplication is linear and CRCs are computed without copies; disk dilation expands only boundary pixels (a 2048² soft edge went from 261 s to 2 s); the reproducible build clears stale artefacts out of `dist/`. Package `2.0.0a11`. Merge order: #3 → … → #10 → #11. With no known open false-acceptance finding, `2.0.0b1` can be considered once Shane has reviewed the stack.

**30 November 2026, ~12:40 AM AWST (finisher run).** Stacked branch `finisher/p1-release-reproducibility` on `finisher/p1-exif-xmp-policy` closes the last P1 item, release cleanup and reproducibility. `scripts/reproducible_build.py` builds the sdist and wheel twice from git-tracked files only, with `SOURCE_DATE_EPOCH` = `HEAD` commit time and the pinned backend from the new `requirements-release.lock`, normalises the sdist tarball, fails unless both builds are byte-identical, and writes `dist/SHA256SUMS`. `MANIFEST.in` makes the sdist self-contained (it previously lacked `schemas/` and `tests/fixtures/`, so its tests could not run). PEP 639 licence metadata, classifiers and URLs were added. `RELEASING.md` holds the version scheme, stage definitions and release checklist. `tests/test_release.py` checks version, CHANGELOG, lockfile and profile consistency plus repo hygiene, and runs the reproducible build when the release toolchain is installed. CI now runs on push to `main` and on PRs: locked 3.12 tests, a build job that also runs the sdist's own tests, and an unlocked 3.11 job. 23 new tests, 426 total. Package `2.0.0a10`; it stays alpha (not `b1`) because §14 needs "no known false-acceptance bug in core gates" and automated review findings on #3/#5/#6/#7/#9 are still open. Merge order: #3 → #4 → #5 → #6 → #7 → #8 → #9 → #10.

**29 November 2026, ~11:40 PM AWST (finisher run).** Stacked branch `finisher/p1-exif-xmp-policy` on `finisher/p1-animation-aware-alpha` adds `transparency_assurance/metadata_policy.py` and a `METADATA_POLICY` gate with a top-level `metadata` object. A bounded walk of PNG chunks (`eXIf`, `tEXt`/`zTXt`/`iTXt` incl. `XML:com.adobe.xmp` and legacy `Raw profile type *`, `iCCP`), WebP RIFF chunks (`EXIF`, `XMP `, `ICCP`) and JPEG markers (APP1 Exif/XMP/extended XMP, APP2 ICC, APP13 IPTC, COM) inventories EXIF (bounded IFD walk: tag names, GPS, orientation), XMP, IPTC, text keywords and ICC (size + SHA-256), with no metadata values in the output. Policies: `report` (default), `strip`, `preserve` (needs a source; otherwise `METADATA_POLICY_UNVERIFIED`). GPS/location/device-serial fail by default under every policy (`--allow-sensitive-metadata` to allow); owner identity, timestamps, generation parameters, edit history and maker notes are warnings. `ORIENTATION_LOST` when a rotating orientation is dropped from un-rotated pixels. ICC preservation: `preserve` fails `ICC_LOST`/`ICC_CHANGED`; `report`/`strip` warn when a source ICC is dropped; `repair` now keeps the ICC profile. Schemas updated. 110 generated tests, 403 total. Package `2.0.0a9`. Merge order: #3 → #4 → #5 → #6 → #7 → #8 → #9.

**29 November 2026, ~10:40 PM AWST (finisher run).** Stacked branch `finisher/p1-animation-aware-alpha` on `finisher/p1-png-source-representation` adds `transparency_assurance/animation.py`. Every composited frame of an APNG, animated GIF or animated WebP is validated (`ANIMATION_ALPHA` gate, `animation_alpha` report with a per-frame summary and `first_failing_frame`): `FRAME_ALPHA_LOST`, `FRAME_TRANSPARENCY_FORBIDDEN` and `FRAME_FAKE_CHECKERBOARD`, and any failing frame fails the gate. Decoding is bounded by `max_frames` (1000) and `max_total_frame_pixels` (frames x w x h, default 4 x `max_pixels`); exceeding either, or a frame decode failure, fails closed (`FAILED_QA_REGENERATE`). `EDIT_PRESERVE_ALPHA` now diffs animations frame by frame (`FRAME_COUNT_MISMATCH` fails). The first-frame-only warning is replaced by an accurate `validated_frames`/note. Schema updated. 52 generated tests, 293 total. Package `2.0.0a8`. Merge order: #3 → #4 → #5 → #6 → #7 → #8.

**29 November 2026, ~9:45 PM AWST (finisher run).** Stacked branch `finisher/p1-png-source-representation` on `finisher/p1-edit-preserve-alpha-diff` adds `transparency_assurance/png_source.py`. A bounded PNG chunk reader reports bit depth, colour type, interlace, palette/`tRNS` transparency, `iCCP`/`sRGB`/`gAMA`/`cHRM` and APNG `acTL`/`fcTL` frames as a deterministic `source_representation` object (schema updated), with `transparency_mechanism` = `alpha_channel` / `trns_palette` / `trns_single_colour` / `none`. Truncated or malformed PNGs give stable `parse_issues` codes instead of crashing. Non-PNG formats fall back to Pillow info. APNG/multi-frame sources are flagged with a warning that only the first frame's alpha is validated. 87 generated tests, 241 total. Package `2.0.0a7`. Merge order: #3 → #4 → #5 → #6 → #7.

**29 November 2026, ~8:40 PM AWST (finisher run).** Stacked branch `finisher/p1-edit-preserve-alpha-diff` on `finisher/p1-corrupt-and-bomb-guards` adds `transparency_assurance/alpha_diff.py` and an `EDIT_PRESERVE_ALPHA` gate: the edited output's alpha is diffed against the pre-edit source (`--source`/`--reference`, decoded with the guarded loader). Dimension mismatch, lost alpha, and max-delta / changed-fraction / opaque-mask-IoU breaches fail with stable codes; a request with no usable source yields `EDIT_PRESERVE_ALPHA_UNVERIFIED` (never compliant). 44 generated tests, 154 total. Package `2.0.0a6`. Merge order: #3 → #4 → #5 → #6.

**29 November 2026 (finisher run, AWST).** Stacked branch `finisher/p1-corrupt-and-bomb-guards` on `finisher/p1-fixture-corpus-and-lockfile` adds `transparency_assurance/safe_image.py`, a guarded loader used by the validator, repair and contact-sheet paths, plus 45 generated corrupt/truncated/decompression-bomb tests. Package `2.0.0a5`. Fixes uncaught `OSError` crashes on valid-CRC corrupt PNGs and truncated JPEGs.

**25 November 2026, 11:11 AM AWST (manual finisher run).** Stacked branch `finisher/p1-fixture-corpus-and-lockfile` on PR #3 adds a 34-case deterministic fixture corpus and pinned `requirements*.lock` files. This does not complete the 30–50 *held-out* challenge suite or the false-acceptance benchmark; it locks current gate behaviour so later calibration cannot silently regress. Independent of, and stacked on, `finisher/p0-edge-qa-and-capability-tests`.

**25 November 2026 update.** The GitHub repository is now `Cowlsly/cowlsly-skill_transparency_SKL-0004-v2.0` (https://github.com/Cowlsly/cowlsly-skill_transparency_SKL-0004-v2.0). The v2 foundation from PR #1 is on `main`. P0 edge QA, unavailable-bytes capability states, and direct failure-mode regression tests landed on branch `finisher/p0-edge-qa-and-capability-tests`. Semantic visual QA, the 30–50 fixture corpus, and the empirical false-acceptance benchmark remain open. Do not merge to `main` without review, and do not promote v2 as production-ready yet.

---

## 1. Primary GitHub Repository

**Repository:** `Cowlsly/cowlsly-skill_transparency_SKL-0004-v2.0`  
**GitHub URL:** https://github.com/Cowlsly/cowlsly-skill_transparency_SKL-0004-v2.0  
**Default branch:** `main`  
**Working branch:** `build/transparency-assurance-v2`

### Active Pull Request
**PR #1:** `Build Transparency Assurance v2 foundation`  
https://github.com/Cowlsly/marla-skill_transparency_SKL-0004-v2.0/pull/1

Current policy:
- Keep PR as **draft**.
- Do not merge to `main` until CI actually runs successfully and P0 correctness has a trustworthy baseline.
- Primary quality metric is false acceptance rate.

### Roadmap Issue
**Issue #2:** `Transparency Assurance v2 completion roadmap`  
https://github.com/Cowlsly/marla-skill_transparency_SKL-0004-v2.0/issues/2

Use Issue #2 as the authoritative implementation checklist.

---

## 2. Current Repository State

Latest observed development state at handoff:

- PR remains open and draft.
- Main branch remains untouched by the v2 development work.
- Current v2 foundation includes:
  - canonical `SKILL.md`
  - target-aware asset profiles
  - deterministic PNG/alpha validator
  - SHA-256 and machine-readable QA evidence
  - conservative boundary-connected background repair
  - spatial fake-checkerboard detector
  - linear-light sRGB compositing utilities
  - multi-background contact-sheet support
  - CLI
  - pytest tests
  - GitHub Actions CI
  - asset-contract and QA-attestation JSON schemas
  - profile definitions for generic repo assets, Google Play, Android adaptive layers, PWA maskable icons, and Apple layered icons
  - `SECURITY.md`
  - `CHANGELOG.md`
  - `NOTICE`
  - Apache-2.0 license
  - README with Cowlsly / Marla-AI attribution

---

## 3. Important Repository Paths

### Core skill / documentation
- `SKILL.md`
- `README.md`
- `CHANGELOG.md`
- `SECURITY.md`
- `NOTICE`
- `LICENSE`
- `pyproject.toml`

### Python package
- `transparency_assurance/__init__.py`
- `transparency_assurance/validator.py`
- `transparency_assurance/repair.py`
- `transparency_assurance/safe_image.py`
- `transparency_assurance/checkerboard.py`
- `transparency_assurance/composite.py`
- `transparency_assurance/profiles.py`
- `transparency_assurance/cli.py`

### Schemas
- `schemas/asset-contract.schema.json`
- `schemas/qa-attestation.schema.json`

### Target profiles
- `profiles/repo-generic.json`
- `profiles/google-play-app-icon.json`
- `profiles/google-play-feature-graphic.json`
- `profiles/android-adaptive-foreground.json`
- `profiles/android-adaptive-background.json`
- `profiles/pwa-maskable.json`
- `profiles/apple-icon-foreground.json`
- `profiles/apple-icon-background.json`

### Tests
- `tests/test_validator.py`
- `tests/test_checkerboard.py`
- `tests/test_composite.py`
- `tests/test_target_profiles.py`

### CI
- `.github/workflows/ci.yml`

---

## 4. Current CI Blocker

GitHub Actions currently creates the `test` job but the observed workflow runs terminate before any workflow steps begin.

Observed behavior:
- workflow created
- job created
- job conclusion = failure
- zero workflow steps reported
- no usable job log payload returned

Treat this as a **CI execution/platform/configuration blocker**, not as a pytest failure.

Do not claim the code tests failed until a runner actually starts and executes steps.

Next CI investigation:
1. inspect repository Actions availability/settings manually if needed;
2. verify GitHub Actions is enabled for the repository;
3. verify public-repo runner availability / account restrictions;
4. rerun after any platform/configuration correction;
5. only then debug Python/test failures if steps actually execute.

---

## 5. P0 Roadmap Status

Completed:
- [x] Spatial fake-checkerboard detector with direct positive/negative tests
- [x] Color-managed / linear-light multi-background contact-sheet generation
- [x] Target profiles for Google Play, Android adaptive, PWA maskable and Apple layered icons
- [x] Formal QA attestation schema and CLI support

Completed in `2.0.0a3`:
- [x] Mode-aware edge QA that distinguishes white/grey halos, chroma spill, legitimate shadows, glow, hair/fur, glass/smoke/translucency
- [x] Expand regression coverage so every deterministic failure mode is directly asserted
- [x] Add capability-state tests for environments where final output bytes are unavailable

Still required before production promotion: semantic visual QA, expanded fixture corpus, and a measured false-acceptance benchmark.

Do not promote to production-ready v2 until these are solid.

---

## 6. P1 Roadmap

- [x] Expand deterministic fixture corpus to ~30–50 cases (34 synthetic cases in `tests/fixtures/corpus.py`; not yet a held-out/generated challenge suite)
- [x] PNG source representation reporting: bit depth, explicit alpha, palette transparency, `tRNS`, color profile/gamma metadata, APNG frames (`transparency_assurance/png_source.py`, `source_representation`, `2.0.0a7`)
- [x] Animation-aware alpha validation (`transparency_assurance/animation.py`, `ANIMATION_ALPHA` gate, frame/pixel budget, frame-by-frame alpha diff, `2.0.0a8`)
- [x] EXIF/XMP sanitization policy (`transparency_assurance/metadata_policy.py`, `METADATA_POLICY` gate, report/strip/preserve, sensitive-category gate, `2.0.0a9`)
- [x] ICC preservation tests (detection/hash across PNG/WebP/JPEG incl. multi-segment JPEG, `preserve` ICC_LOST/ICC_CHANGED, drop warnings, `repair` keeps ICC; `2.0.0a9`; ICC *normalisation*/conversion to sRGB still not implemented)
- [x] corrupt/truncated image tests (`tests/test_safe_image.py`, `2.0.0a5`)
- [x] decompression-bomb guard tests (configurable inclusive `max_pixels`, `2.0.0a5`)
- [x] `EDIT_PRESERVE_ALPHA` before/after alpha-diff validation (`transparency_assurance/alpha_diff.py`, `--source`, `2.0.0a6`; thresholds not yet calibrated per mode/profile; frame-by-frame for animations since `2.0.0a8`)
- [x] dependency pinning / lockfile (`requirements.lock`, `requirements-dev.lock`)
- [x] release cleanup and reproducibility (`scripts/reproducible_build.py`, `requirements-release.lock`, `MANIFEST.in`, `RELEASING.md`, `tests/test_release.py`, CI on push/PR with a build job; `2.0.0a10`)
- [x] automated review findings on #3–#10 verified and fixed (`tests/test_review_fixes.py`, `2.0.0a11`)
- [x] automated review findings on #11 verified and fixed (`tests/test_review_fixes_2.py`, `2.0.0a12`)

---

## 7. P2 Roadmap

- WebP / AVIF / vector asset profiles
- perceptual edge metrics
- semantic visual contact-sheet grader
- generated challenge benchmark
- threshold calibration by asset mode/profile
- empirical measurement of first-generation success, repair salvage rate, regeneration rate, false rejection, false acceptance, platform compliance, and average generations per accepted asset

Primary benchmark priority: **minimize false acceptance**.

---

## 8. Core Execution Architecture

The intended final skill workflow is:

`TARGET POLICY`
→ `GENERATION CONTROL`
→ `FORMAT/COLOR VALIDATION`
→ `PIXEL/ALPHA VALIDATION`
→ `MULTI-BACKGROUND COMPOSITE QA`
→ `SEMANTIC VISUAL QA`
→ `SAFE REPAIR OR REGENERATE`
→ `HASHED ATTESTATION`
→ `DELIVERY`

Core principle:

> Transparency is a verifiable output contract, not a style phrase.

Never claim transparency is technically verified when final bytes were not inspected.

---

## 9. Capability States

The skill should use truthful terminal states such as:

- `VERIFIED_NATIVE_ALPHA`
- `VERIFIED_REPAIRED_ALPHA`
- `VERIFIED_TARGET_COMPLIANT`
- `NATIVE_ALPHA_REQUESTED_FILE_NOT_ACCESSIBLE`
- `VISUAL_ONLY_NOT_FILE_VERIFIED`
- `FAILED_QA_REPAIRABLE`
- `FAILED_QA_REGENERATE`
- `TARGET_FORBIDS_TRANSPARENCY`

Do not elevate a weaker state into a stronger one without evidence.

---

## 10. Important Design Decisions Already Made

### Repair-before-regeneration
Do not waste a good generation if its transparency can be repaired safely.

### Boundary-connected repair
Do not globally delete every pixel matching a corner color. Background removal should normally operate on boundary-connected candidate regions.

### Target-aware transparency
Transparency may be REQUIRED, ALLOWED, LAYER-SPECIFIC, or FORBIDDEN depending on target platform / asset type.

### Checkerboard rule
A visible checkerboard is not automatically proof of transparency. Checkerboard pixels baked into RGB are a failure.

### Color-managed compositing
Composite QA should use linear-light / properly managed color math rather than naïve gamma-encoded blending where practical.

### Repo asset QA
Repo-ready assets should support machine-readable attestation including SHA-256, validator version, dimensions, format, alpha metrics, target profile, gate statuses, repair history, capability state, and compliance result.

---

## 11. Source Investigation Artifacts

### Original Transparency investigation
- `/mnt/data/transparent_assets_full_investigative_report.pdf`
- `/mnt/data/investigation-report_transparency_skill_planning_2026-08-26.txt`

### Deep maximum-quality audit
- `/mnt/data/alpha_assurance_full_investigative_report.pdf`
- `/mnt/data/investigation-report_transparency_skill_maximum_quality_2026-08-27.txt`

### Master prompt and workflow
- `/mnt/data/transparency_skill_v2_master_prompt_and_workflow.md`

### Original packaged v1.0 skill
- `/mnt/data/marla-skill_transparency_SKL-0004_v1.0.zip`
- `/mnt/data/marla-skill_transparency_SKL-0004_v1.0/`

These container paths may not persist forever. The GitHub repository should become the durable source of truth.

---

## 12. Related Skill Dependency

The transparency project was researched using the Investigate methodology:

**Skill:** `marla-skill_investigate_SKL-0003`  
**Version used:** v4.0

No GitHub repository matching `marla-skill_investigate_SKL-0003` was found under the Cowlsly account at handoff time.

Therefore:
- do not invent a GitHub URL for Investigate;
- treat the Investigate skill package / conversation artifacts as the current source;
- if/when a dedicated Investigate repo is created, add it here as an upstream methodology dependency.

---

## 13. Recommended Next Work Session

1. Open PR #1 and Issue #2.
2. Confirm the current head branch is `build/transparency-assurance-v2`.
3. Check whether GitHub Actions can actually start a runner.
4. If CI is still platform-blocked, continue deterministic development without pretending CI passed.
5. Implement mode-aware edge QA.
6. Add direct tests for each edge condition.
7. Add capability-state tests.
8. Begin expanding the fixture corpus.
9. Keep PR draft.
10. Update this handoff after any major architecture change.

---

## 14. Merge / Release Rule

Do **not** merge PR #1 merely because the code looks complete.

Minimum merge readiness:
- CI actually runs steps
- P0 tests pass
- no known false-acceptance bug in core gates
- target profile tests pass
- validator reports truthful capability states
- checkerboard detector has direct tests
- edge QA no longer treats legitimate shadows as generic corruption
- roadmap updated

Production v2.0 promotion should wait until:
- expanded deterministic corpus exists
- false acceptance has been measured
- generated challenge suite exists
- semantic QA path is defined

---

## 15. Repository License

**Apache License 2.0**

Use SPDX: `Apache-2.0`

Third-party fixtures/assets must retain compatible provenance/licensing.
Prefer synthetic/Cowlsly-created regression fixtures.

---

## 16. Handoff Summary

The project is healthy but intentionally unfinished.

The central architecture is sound. The repo now has real deterministic tooling, target profiles, checkerboard detection, linear-light composite support, schemas, CLI, tests and CI configuration.

The main technical frontier is no longer "how do we make a transparent PNG?"

It is:

> How do we prove that the alpha is semantically correct, target-compliant, visually clean, reproducible, and safe to accept without unnecessary regeneration?

That is the definition of Transparency Assurance v2.
