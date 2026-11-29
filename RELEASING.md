# Releasing marla-transparency-assurance (SKL-0004 v2)

This is the release checklist and reproducible-build procedure. It does **not**
authorise a release: merging and tagging stay with the repository owner, and v2 is
not production-ready until the gates in `PROJECT_HANDOFF.md` §14 are met
(expanded corpus, measured false-acceptance rate, generated challenge suite,
semantic QA path).

## Version scheme

- PEP 440 in `pyproject.toml` and `transparency_assurance/__init__.py`
  (`2.0.0a10`, `2.0.0b1`, `2.0.0rc1`, `2.0.0`).
- `CHANGELOG.md` headings use the matching SemVer-style form
  (`## 2.0.0-alpha.10`, `## 2.0.0-beta.1`, `## 2.0.0-rc.1`, `## 2.0.0`); the newest entry is first.
- The `Development Status` classifier follows the stage: alpha → `3 - Alpha`,
  beta/rc → `4 - Beta`, final → `5 - Production/Stable`.
- `README.md` ("Current v2 status") and `PROJECT_HANDOFF.md` (**Status**) name the current version.
- `tests/test_release.py` enforces all of the above.

Stage meaning for this project:

| Stage | Meaning |
|-------|---------|
| alpha (`aN`) | Gates are still being added or have known false-acceptance findings. |
| beta (`bN`) | Feature-complete for P0+P1, no open known false-acceptance bug in a core gate, CI green on a real runner. |
| rc (`rcN`) | Beta plus the P2 benchmark evidence required for production promotion. |
| final | Owner sign-off per `PROJECT_HANDOFF.md` §14. |

## Pinned toolchains

| File | Purpose |
|------|---------|
| `requirements.lock` | Runtime pins (Pillow, NumPy), Python 3.12. |
| `requirements-dev.lock` | Runtime + pytest, Python 3.12. |
| `requirements-release.in` / `requirements-release.lock` | Build toolchain (`build`, `setuptools`, `wheel`). |

`pyproject.toml` keeps compatible ranges for installers; the locks are what CI and
release builds use. Refresh with uv:

```bash
uv pip compile pyproject.toml --python-version 3.12 -o requirements.lock
uv pip compile pyproject.toml --extra dev --python-version 3.12 -o requirements-dev.lock
uv pip compile requirements-release.in --python-version 3.12 -o requirements-release.lock
```

Note: the locked NumPy (2.5.x) needs Python ≥ 3.12. On 3.11 the declared ranges
resolve to an older NumPy; CI runs a separate unlocked 3.11 job for that.

## Reproducible build

```bash
python -m pip install -r requirements-dev.lock -r requirements-release.lock
python scripts/reproducible_build.py --require-clean      # writes dist/ + dist/SHA256SUMS
```

The output directory is release-only: any existing `*.whl`, `*.tar.gz` and `SHA256SUMS` in it are deleted before the verified artefacts are copied in, so `dist/*` always matches `SHA256SUMS`.

The script copies only git-tracked files into a temporary tree, sets
`SOURCE_DATE_EPOCH` to the `HEAD` commit time (override with the env var or
`--source-date-epoch`), builds the sdist and wheel twice with `--no-isolation`
against the pinned backend, re-packs the sdist deterministically (sorted members,
fixed mtimes, uid/gid 0, fixed gzip header) and fails unless both builds are
byte-identical. Anyone with the same commit and lockfile can recompute the same
SHA-256 digests.

## Checklist

1. Start from a clean checkout of the commit to release (`git status` clean, stacked PRs merged in order).
2. Bump the version in `pyproject.toml` and `transparency_assurance/__init__.py`; update the classifier if the stage changed.
3. Add the `CHANGELOG.md` entry at the top; update `README.md` status and `PROJECT_HANDOFF.md` status/roadmap.
4. If dependencies changed, refresh all three lockfiles (above) and review the diff.
5. `python -m pip install -r requirements-dev.lock -r requirements-release.lock && python -m pip install -e . --no-deps --no-build-isolation`
6. `pytest` — every test passes, including `tests/test_release.py` (with the release toolchain installed its build tests run rather than skip).
7. `python scripts/reproducible_build.py --require-clean` — prints `reproducible: yes`.
8. Smoke-test the wheel in a fresh venv: `pip install dist/*.whl && transparency profiles`.
9. Confirm CI (`transparency-assurance-ci`) is green on the PR, including the build job, which also runs the sdist's own test suite.
10. Review `SECURITY.md`; make sure no secrets, private metadata or real user images are in the tree.
11. Owner merges and tags (`v<version>`); attach `dist/*` and `SHA256SUMS` to the GitHub release if publishing.
    No package index upload is configured.
