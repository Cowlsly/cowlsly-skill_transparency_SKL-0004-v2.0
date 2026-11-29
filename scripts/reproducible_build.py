#!/usr/bin/env python3
"""Build the sdist and wheel reproducibly and verify that two builds are byte-identical.

Usage (from the repository root, inside an environment installed from
``requirements-release.lock``)::

    python scripts/reproducible_build.py            # build twice, compare, write dist/
    python scripts/reproducible_build.py --once     # single normalised build
    python scripts/reproducible_build.py --require-clean   # refuse a dirty worktree

How it stays deterministic:

* Only git-tracked files are copied into a fresh temporary tree, so ignored or
  untracked files (``*.egg-info``, caches, QA output) can never leak into an artefact.
* ``SOURCE_DATE_EPOCH`` defaults to the committer time of ``HEAD`` (override with the
  environment variable or ``--source-date-epoch``). The wheel backend honours it.
* The sdist is re-packed with sorted members, ``mtime = SOURCE_DATE_EPOCH``, uid/gid 0,
  empty owner names, normalised permissions and a fixed gzip header, because
  setuptools' sdist keeps filesystem mtimes and the gzip timestamp.
* Builds run with ``--no-isolation`` so the exact pinned backend from the release lock
  is used instead of whatever version an isolated build would download.

Exit status 0 means both artefacts were reproduced bit-for-bit; ``dist/SHA256SUMS``
lists their digests.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True, text=True).stdout


def source_date_epoch(explicit: str | None = None) -> int:
    value = explicit or os.environ.get("SOURCE_DATE_EPOCH")
    if value:
        return int(value)
    return int(_git("log", "-1", "--format=%ct").strip())


def tracked_files() -> list[str]:
    out = _git("ls-files", "-z")
    return sorted(p for p in out.split("\0") if p)


def is_dirty() -> bool:
    return bool(_git("status", "--porcelain", "--untracked-files=no").strip())


def export_tree(dest: Path) -> None:
    """Copy git-tracked files (working-tree contents) into ``dest``."""
    for rel in tracked_files():
        src = ROOT / rel
        if not src.is_file():  # deleted in the worktree
            continue
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, target)
        os.chmod(target, 0o755 if os.access(src, os.X_OK) else 0o644)


def normalise_sdist(path: Path, epoch: int) -> None:
    """Re-pack an sdist tarball deterministically in place."""
    with tarfile.open(path, "r:gz") as src:
        members = []
        for info in src.getmembers():
            data = src.extractfile(info).read() if info.isfile() else None
            members.append((info, data))
    members.sort(key=lambda item: item[0].name)

    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as dst:
        for info, data in members:
            info.mtime = epoch
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            info.pax_headers = {}
            if info.isdir():
                info.mode = 0o755
            elif info.isfile():
                info.mode = 0o755 if info.mode & 0o111 else 0o644
            dst.addfile(info, io.BytesIO(data) if data is not None else None)

    out = io.BytesIO()
    # filename="" keeps the original name out of the gzip header; mtime fixes the timestamp.
    with gzip.GzipFile(filename="", mode="wb", fileobj=out, mtime=epoch, compresslevel=9) as gz:
        gz.write(raw.getvalue())
    path.write_bytes(out.getvalue())


def build_once(out_dir: Path, epoch: int) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, SOURCE_DATE_EPOCH=str(epoch), PYTHONHASHSEED="0")
    env.pop("FORCE_COLOR", None)
    with tempfile.TemporaryDirectory(prefix="skl0004-build-") as tmp:
        tree = Path(tmp) / "src"
        export_tree(tree)
        proc = subprocess.run(
            [sys.executable, "-m", "build", "--no-isolation", "--sdist", "--wheel", "--outdir", str(out_dir), str(tree)],
            env=env,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            sys.stderr.write(proc.stdout + proc.stderr)
            raise SystemExit(f"error: build failed (exit {proc.returncode})")
    artefacts = sorted(out_dir.iterdir())
    for artefact in artefacts:
        if artefact.name.endswith(".tar.gz"):
            normalise_sdist(artefact, epoch)
    return artefacts


# Release artefact names the output directory may hold; anything matching is replaced on
# every build so dist/* never mixes old, unchecked artefacts with the verified set.
STALE_PATTERNS = ("*.whl", "*.tar.gz", "SHA256SUMS")


def remove_stale_artefacts(outdir: Path) -> list[str]:
    """Delete previous wheels/sdists/SHA256SUMS from ``outdir``; return the removed names."""
    removed = []
    for pattern in STALE_PATTERNS:
        for path in sorted(outdir.glob(pattern)):
            if path.is_file() or path.is_symlink():
                path.unlink()
                removed.append(path.name)
    return sorted(removed)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--outdir", default=str(ROOT / "dist"), help="where to write the verified artefacts (default: dist/); existing *.whl, *.tar.gz and SHA256SUMS there are removed first")
    parser.add_argument("--source-date-epoch", help="override SOURCE_DATE_EPOCH (default: HEAD committer time)")
    parser.add_argument("--once", action="store_true", help="build once without the reproducibility comparison")
    parser.add_argument("--require-clean", action="store_true", help="fail if tracked files have uncommitted changes")
    args = parser.parse_args(argv)

    if args.require_clean and is_dirty():
        print("error: tracked files have uncommitted changes; commit or stash before a release build", file=sys.stderr)
        return 2
    epoch = source_date_epoch(args.source_date_epoch)
    outdir = Path(args.outdir).resolve()

    with tempfile.TemporaryDirectory(prefix="skl0004-repro-") as tmp:
        first = build_once(Path(tmp) / "a", epoch)
        if not args.once:
            second = build_once(Path(tmp) / "b", epoch)
            names_a = [p.name for p in first]
            names_b = [p.name for p in second]
            if names_a != names_b:
                print(f"error: artefact names differ: {names_a} vs {names_b}", file=sys.stderr)
                return 1
            mismatched = [a.name for a, b in zip(first, second) if sha256(a) != sha256(b)]
            if mismatched:
                print(f"error: not reproducible: {', '.join(mismatched)}", file=sys.stderr)
                return 1
        outdir.mkdir(parents=True, exist_ok=True)
        removed = remove_stale_artefacts(outdir)
        for name in removed:
            print(f"removed stale artefact: {name}", file=sys.stderr)
        lines = []
        for artefact in first:
            shutil.copyfile(artefact, outdir / artefact.name)
            lines.append(f"{sha256(artefact)}  {artefact.name}")
        (outdir / "SHA256SUMS").write_text("\n".join(lines) + "\n")

    print(f"SOURCE_DATE_EPOCH={epoch}")
    for line in lines:
        print(line)
    print("reproducible: yes" if not args.once else "reproducible: not checked (--once)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
