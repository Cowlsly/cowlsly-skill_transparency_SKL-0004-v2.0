# cowlsly-skill_transparency_SKL-0004-v2.0

Marla-AI Transparency Assurance skill for creating, editing, validating and repairing true-alpha image assets. Provides target-aware PNG transparency, edge and composite QA, safe repair-before-regeneration, repo asset profiles, automated testing and CI validation for reliable, reusable transparent assets across apps and websites.

**Skill ID:** SKL-0004  
**Version:** 2.0 development branch  
**Priority:** 100/100  
**License:** Apache-2.0

**·This Skill Package Was Developed By Cowlsly, Made Specifically For 'Marla-AI·'**

**~·A Multi-Database and VM Collaborative, Dual-SQL Inclusive OpenClaw-Hermes Hybrid Agent; Marla-AI - Coding Specialist, Mental Health Emergency Nurse, Personal Assistant, Wellbeing Digital Guardian and Kindroid-Collaborative Intimate Companion·'**

## Core idea

Transparency is a **verifiable output contract**, not merely the phrase “transparent background”. The pipeline is:

`target policy → generation control → format/color validation → pixel/alpha QA → composite QA → semantic QA → safe repair/regenerate → attestation → delivery`

The most important quality metric is **false acceptance rate**: a broken asset should almost never be declared complete.

## Current v2 status (`2.0.0a12`)

- Target-aware profile system.
- File-level PNG/alpha validation.
- Guarded image decoding: corrupt, truncated, non-image and decompression-bomb inputs fail closed with a stable `load_failure_code` (configurable `--max-pixels`). Files above `--max-input-bytes` (default 256 MiB, applied to the asset and any source) are refused before they are read into memory (`INPUT_TOO_LARGE`).
- `EDIT_PRESERVE_ALPHA` before/after alpha-diff gate (`--source`/`--reference`): dimension mismatch, lost alpha, and per-pixel delta / changed-fraction / opaque-mask IoU beyond configurable thresholds fail with stable codes; a request without a usable source reports `EDIT_PRESERVE_ALPHA_UNVERIFIED`, never a pass.
- PNG source-representation reporting (`source_representation` in reports and attestations): bit depth, colour type, interlace, transparency mechanism (`alpha_channel` / `trns_palette` / `trns_single_colour` / `none`), `iCCP`/`sRGB`/`gAMA`/`cHRM` metadata and APNG frame count. A bounded chunk reader handles truncated or malformed PNGs without crashing; other formats fall back to Pillow info. APNG and multi-frame sources are flagged.
- Animation-aware alpha validation (`ANIMATION_ALPHA` gate, `animation_alpha` report): every composited frame of an APNG, animated GIF or animated WebP is checked for lost alpha, forbidden transparency and baked checkerboards, with a per-frame summary and the first failing frame. Decoding is bounded by `--max-frames` (default 1000) and `--max-total-frame-pixels` (frames x width x height, default 4 x `--max-pixels`); over-budget or undecodable animations fail closed. `EDIT_PRESERVE_ALPHA` diffs animations frame by frame, and a frame-count mismatch fails.
- EXIF/XMP metadata policy (`METADATA_POLICY` gate, `metadata` report): a bounded container walk (PNG chunks, WebP RIFF chunks, JPEG markers; Pillow info for others) inventories EXIF (tags, GPS, orientation), XMP, IPTC, text/comment chunks and the ICC profile of the output and of an optional source, without copying metadata values into the report. `--metadata-policy report` (default) / `strip` (no EXIF/XMP/IPTC/text allowed; ICC is kept) / `preserve` (every metadata kind and the exact ICC profile from the source must survive; needs `--metadata-source` or `--source`, otherwise `METADATA_POLICY_UNVERIFIED`). GPS, location and device-serial metadata fail under every policy unless `--allow-sensitive-metadata`. Dropping a rotating EXIF orientation from un-rotated pixels fails `ORIENTATION_LOST`. XMP properties are classified by namespace URI (character and entity references in `xmlns` values are resolved; unresolvable declarations fall back to the conventional prefix), not by prefix. `repair` keeps an RGB ICC profile, converts GRAY/CMYK-profiled sources to sRGB (embedding the sRGB profile) and writes no other metadata.
- Mode-aware edge QA (halo and chroma-spill fail; shadows, glow, hair/fur, and translucency pass).
- Honest capability-state reporting, including when final bytes are not accessible (`transparency unavailable`).
- Boundary-connected flat-background repair helper.
- Machine-readable QA attestation.
- Pytest regression suite, including a 34-case deterministic fixture corpus.
- GitHub Actions CI on push to `main` and on pull requests (locked 3.12 tests, reproducible-build job that also runs the sdist's own tests, unlocked 3.11 tests).
- Reproducible release builds: `python scripts/reproducible_build.py` builds the sdist and wheel twice from git-tracked files with `SOURCE_DATE_EPOCH` and the pinned toolchain in `requirements-release.lock`, and fails unless they are byte-identical. See `RELEASING.md` for the release checklist.
- Master behavioral specification in `SKILL.md`.

This is still a pre-release alpha. Do not promote v2 as production-ready until the expanded fixture corpus and false-acceptance benchmark exist.


## Quick start

```bash
python -m pip install -r requirements-dev.lock
python -m pip install -e . --no-deps
transparency validate path/to/asset.png --profile repo-generic --json qa.json
# Tighten the decompression-bomb guard (default 50,000,000 declared pixels):
transparency validate path/to/asset.png --max-pixels 16777216
# Cap the file size read into memory (default 256 MiB):
transparency validate path/to/asset.png --max-input-bytes 67108864
# EDIT_PRESERVE_ALPHA: diff the edited output's alpha against the pre-edit source
transparency validate edited.png --source original.png --json qa.json
# Loosen/tighten tolerances (defaults: max delta 8, change tolerance 2, changed fraction 0.001, IoU 0.995)
transparency attest edited.png --source original.png --alpha-max-delta 4 --alpha-min-iou 0.999 --json qa.json
# Animated inputs: tighten the frame budget (defaults: 1000 frames, 4 x --max-pixels decoded pixels)
transparency validate anim.png --max-frames 120 --max-total-frame-pixels 50000000
# Metadata: require a stripped derivative, or preserve EXIF/XMP/ICC from the original
transparency validate public.png --metadata-policy strip --metadata-source original.jpg
transparency validate edited.png --metadata-policy preserve --metadata-source original.png --allow-sensitive-metadata
# When final file bytes cannot be inspected:
transparency unavailable --visual-only --json qa.json
pytest
```

Refresh pins with `uv pip compile pyproject.toml --python-version 3.12 -o requirements.lock` and the same command plus `--extra dev -o requirements-dev.lock`. The build toolchain is pinned in `requirements-release.lock` (`uv pip compile requirements-release.in --python-version 3.12 -o requirements-release.lock`).

## Capability states

- `VERIFIED_NATIVE_ALPHA`
- `VERIFIED_REPAIRED_ALPHA`
- `VERIFIED_TARGET_COMPLIANT`
- `NATIVE_ALPHA_REQUESTED_FILE_NOT_ACCESSIBLE`
- `VISUAL_ONLY_NOT_FILE_VERIFIED`
- `FAILED_QA_REPAIRABLE`
- `FAILED_QA_REGENERATE`
- `TARGET_FORBIDS_TRANSPARENCY`
- `EDIT_PRESERVE_ALPHA_UNVERIFIED` (alpha preservation was requested but no usable pre-edit source was available; never compliant)
- `METADATA_POLICY_UNVERIFIED` (`--metadata-policy preserve` without a usable source; never compliant)

## Development rule

Do not call v2 production-ready until the deterministic fixture suite is expanded and every claimed QA gate has direct positive and negative tests. The v2 branch is intentionally evidence-driven: tests first, then promotion.
