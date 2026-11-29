# Security Policy

Transparency Assurance may inspect untrusted image uploads. Treat image decoding as part of the security boundary.

## Rules

- Allowlist supported formats in automated pipelines.
- Enforce maximum pixel/dimension limits.
- Treat decompression-bomb warnings as failures.
- Decode untrusted bytes only through `transparency_assurance.safe_image.load_image_guarded()`, which enforces an inclusive `max_pixels` limit on declared dimensions before decoding, refuses truncated/corrupt pixel data, and reports a stable `failure_code`. Paths are read through `read_input_bounded()`, which refuses files above `max_input_bytes` (default 256 MiB) before buffering them (`INPUT_TOO_LARGE`).
- Verify image structure before deeper processing where possible.
- Keep Pillow, NumPy and decoder dependencies current and pinned for releases.
- Strip EXIF/XMP from public repo derivatives by default unless preservation is required. Enforce this with `--metadata-policy strip`; GPS, location and device-serial metadata fail the `METADATA_POLICY` gate under every policy unless explicitly allowed, and reports never copy metadata values.
- Preserve or normalize ICC profiles deliberately rather than accidentally.
- Use private temporary paths and clean them after QA.
- Never include secrets, access tokens or private metadata in QA attestations.
- Preserve untouched originals when transparency edits are applied to evidence or source material.

Please report security issues privately to the repository owner rather than publishing exploit details in a public issue.
