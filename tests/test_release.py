"""Release hygiene and reproducibility checks (P1 "release cleanup and reproducibility").

Fast checks always run. The build checks need the pinned release toolchain
(``requirements-release.lock``: build/setuptools/wheel) and a git checkout; they are
skipped, not failed, when either is missing so a bare sdist test run still works.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path

import pytest

import transparency_assurance
from transparency_assurance.profiles import PROFILES

ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())
VERSION = PYPROJECT["project"]["version"]

# PEP 440 version -> the "2.0.0-alpha.N" heading style used in CHANGELOG.md.
_PRE = {"a": "alpha", "b": "beta", "rc": "rc"}


def changelog_heading(version: str) -> str:
    m = re.fullmatch(r"(\d+\.\d+\.\d+)(?:(a|b|rc)(\d+))?", version)
    assert m, f"unsupported version format {version!r}"
    base, pre, num = m.groups()
    return base if pre is None else f"{base}-{_PRE[pre]}.{num}"


def _parse_lock(path: Path) -> dict[str, str]:
    pins: dict[str, str] = {}
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        assert "==" in line, f"{path.name}: unpinned requirement {line!r}"
        name, ver = line.split("==", 1)
        pins[re.sub(r"[-_.]+", "-", name).lower()] = ver.strip()
    return pins


def _req_name(req: str) -> str:
    return re.sub(r"[-_.]+", "-", re.split(r"[<>=!~;\[ ]", req, maxsplit=1)[0]).lower()


def _in_git_checkout() -> bool:
    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=ROOT, capture_output=True, text=True)
    except FileNotFoundError:
        return False
    return out.returncode == 0 and Path(out.stdout.strip()).resolve() == ROOT


# --------------------------------------------------------------------------- version


def test_version_is_pep440_prerelease_or_final():
    assert re.fullmatch(r"\d+\.\d+\.\d+((a|b|rc)\d+)?", VERSION)


def test_package_version_matches_pyproject():
    assert transparency_assurance.__version__ == VERSION


def test_changelog_top_entry_is_current_version():
    headings = re.findall(r"^## (\S+)", (ROOT / "CHANGELOG.md").read_text(), flags=re.M)
    assert headings, "CHANGELOG.md has no version headings"
    assert headings[0] == changelog_heading(VERSION)
    assert len(headings) == len(set(headings)), "duplicate CHANGELOG headings"


def test_readme_and_handoff_report_current_version():
    assert f"Current v2 status (`{VERSION}`)" in (ROOT / "README.md").read_text()
    assert f"(`{VERSION}`)" in (ROOT / "PROJECT_HANDOFF.md").read_text().split("\n**Primary goal", 1)[0]


def test_trove_status_matches_prerelease_stage():
    classifiers = PYPROJECT["project"]["classifiers"]
    status = [c for c in classifiers if c.startswith("Development Status")]
    assert len(status) == 1
    expected = {"a": "3 - Alpha", "b": "4 - Beta", "rc": "4 - Beta"}
    pre = re.search(r"(a|b|rc)\d+$", VERSION)
    assert status[0].endswith(expected[pre.group(1)] if pre else "5 - Production/Stable")


# --------------------------------------------------------------------------- packaging metadata


def test_packaging_metadata_is_complete():
    project = PYPROJECT["project"]
    assert project["license"] == "Apache-2.0"
    assert set(project["license-files"]) == {"LICENSE", "NOTICE"}
    assert project["requires-python"] == ">=3.11"
    assert project["scripts"] == {"transparency": "transparency_assurance.cli:main"}
    for key in ("Homepage", "Source", "Changelog", "Issues"):
        assert project["urls"][key].startswith("https://github.com/Cowlsly/cowlsly-skill_transparency_SKL-0004-v2.0")
    for name in ("LICENSE", "NOTICE", "README.md", "MANIFEST.in", "RELEASING.md", "SECURITY.md"):
        assert (ROOT / name).is_file(), name


def test_build_backend_requirements_are_bounded():
    for req in PYPROJECT["build-system"]["requires"]:
        assert "<" in req and ">=" in req, f"unbounded build requirement {req!r}"


# --------------------------------------------------------------------------- lockfiles


@pytest.mark.parametrize("lock", ["requirements.lock", "requirements-dev.lock", "requirements-release.lock"])
def test_lockfiles_pin_every_requirement(lock):
    assert _parse_lock(ROOT / lock)


def test_runtime_lock_covers_runtime_dependencies_exactly():
    deps = {_req_name(r) for r in PYPROJECT["project"]["dependencies"]}
    assert set(_parse_lock(ROOT / "requirements.lock")) == deps


def test_dev_lock_is_superset_and_agrees_with_runtime_lock():
    runtime = _parse_lock(ROOT / "requirements.lock")
    dev = _parse_lock(ROOT / "requirements-dev.lock")
    for name in PYPROJECT["project"]["optional-dependencies"]["dev"]:
        assert _req_name(name) in dev
    for name, ver in runtime.items():
        assert dev.get(name) == ver, f"{name}: runtime {ver} != dev {dev.get(name)}"


def test_release_lock_covers_release_inputs_and_build_backend():
    release = _parse_lock(ROOT / "requirements-release.lock")
    inputs = [l.strip() for l in (ROOT / "requirements-release.in").read_text().splitlines() if l.strip() and not l.startswith("#")]
    for req in inputs:
        assert _req_name(req) in release
    for req in PYPROJECT["build-system"]["requires"]:
        assert _req_name(req) in release


def test_locked_versions_satisfy_declared_ranges():
    from packaging.requirements import Requirement

    pins = {**_parse_lock(ROOT / "requirements-dev.lock"), **_parse_lock(ROOT / "requirements-release.lock")}
    declared = (
        PYPROJECT["project"]["dependencies"]
        + PYPROJECT["project"]["optional-dependencies"]["dev"]
        + PYPROJECT["build-system"]["requires"]
    )
    for raw in declared:
        req = Requirement(raw)
        assert req.specifier.contains(pins[_req_name(raw)], prereleases=True), f"{raw} vs {pins[_req_name(raw)]}"


# --------------------------------------------------------------------------- data files


@pytest.mark.parametrize("path", sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "schemas").glob("*.json")))
def test_schemas_are_valid_json_with_draft(path):
    data = json.loads((ROOT / path).read_text())
    assert data.get("$schema", "").startswith("https://json-schema.org/")


def test_profile_files_match_builtin_profiles():
    files = {}
    for f in sorted((ROOT / "profiles").glob("*.json")):
        data = json.loads(f.read_text())
        assert f.stem == data["name"]
        files[data["name"]] = data
    assert set(files) == set(PROFILES)
    for name, data in files.items():
        prof = PROFILES[name]
        assert (data.get("transparency") or data.get("transparency_policy")) == prof.transparency.value, name
        for key in ("width", "height", "max_bytes"):
            assert data.get(key) == getattr(prof, key), f"{name}.{key}"
        if prof.border_transparency_required is not None:
            assert data.get("border_transparency_required") == prof.border_transparency_required, name


# --------------------------------------------------------------------------- repository hygiene

_STRAY = re.compile(
    r"(^|/)(__pycache__|\.pytest_cache|\.ruff_cache|\.mypy_cache|build|dist|qa-output|[^/]*\.egg-info)(/|$)"
    r"|\.py[cod]$|\.DS_Store$|\.qa-roundtrip\.png$|(^|/)\.env(\.[^/]*)?$|\.(orig|rej|swp|bak)$|~$"
)


@pytest.mark.skipif(not _in_git_checkout(), reason="not a git checkout")
def test_no_stray_or_generated_files_are_tracked():
    tracked = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split("\n")
    stray = [p for p in tracked if p and _STRAY.search(p) and not p.endswith(".env.example")]
    assert stray == []


@pytest.mark.skipif(not _in_git_checkout(), reason="not a git checkout")
def test_tracked_text_files_have_no_secrets_or_conflict_markers():
    tracked = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split("\n")
    secret = re.compile(r"(ghp_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----|sk_live_[A-Za-z0-9]{16,})")
    conflict = re.compile(r"^(<<<<<<< |>>>>>>> )", re.M)
    for rel in filter(None, tracked):
        path = ROOT / rel
        if not path.is_file() or path.suffix not in {".py", ".md", ".toml", ".json", ".yml", ".yaml", ".lock", ".in", ".txt", ""}:
            continue
        text = path.read_text(errors="replace")
        assert not secret.search(text), f"possible secret in {rel}"
        assert not conflict.search(text), f"merge conflict marker in {rel}"


@pytest.mark.skipif(not (ROOT / ".github").is_dir(), reason="CI config is not shipped in the sdist")
def test_ci_workflow_runs_tests_and_reproducible_build():
    wf = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    for needle in ("pull_request", "push", "requirements-dev.lock", "requirements-release.lock", "scripts/reproducible_build.py", "pytest"):
        assert needle in wf, needle
    assert "secrets." not in wf


# --------------------------------------------------------------------------- build (needs release toolchain)

_HAVE_BUILD = all(importlib.util.find_spec(m) for m in ("build", "setuptools", "wheel"))
needs_build = pytest.mark.skipif(
    not (_HAVE_BUILD and _in_git_checkout()),
    reason="release toolchain (requirements-release.lock) or git checkout not available",
)


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    out = tmp_path_factory.mktemp("dist")
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "reproducible_build.py"), "--outdir", str(out)],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "reproducible: yes" in proc.stdout
    return out


@needs_build
def test_reproducible_build_produces_identical_artefacts_and_checksums(built):
    names = sorted(p.name for p in built.iterdir())
    assert names == sorted(
        [
            "SHA256SUMS",
            f"marla_transparency_assurance-{VERSION}-py3-none-any.whl",
            f"marla_transparency_assurance-{VERSION}.tar.gz",
        ]
    )
    import hashlib

    for line in (built / "SHA256SUMS").read_text().splitlines():
        digest, name = line.split("  ")
        assert hashlib.sha256((built / name).read_bytes()).hexdigest() == digest


@needs_build
def test_sdist_is_normalised_and_self_contained(built):
    sdist = built / f"marla_transparency_assurance-{VERSION}.tar.gz"
    raw = sdist.read_bytes()
    assert raw[:2] == b"\x1f\x8b"
    epoch = int(subprocess.run(["git", "log", "-1", "--format=%ct"], cwd=ROOT, capture_output=True, text=True, check=True).stdout)
    assert int.from_bytes(raw[4:8], "little") == epoch  # gzip header mtime
    prefix = f"marla_transparency_assurance-{VERSION}/"
    with tarfile.open(sdist) as tar:
        members = tar.getmembers()
        names = [m.name for m in members]
        assert names == sorted(names)
        for m in members:
            assert m.mtime == epoch and m.uid == 0 and m.gid == 0 and m.uname == "" and m.gname == ""
        rel = {n[len(prefix):] for n in names if n.startswith(prefix)}
    for required in (
        "pyproject.toml", "MANIFEST.in", "LICENSE", "NOTICE", "README.md", "CHANGELOG.md", "RELEASING.md",
        "requirements.lock", "requirements-dev.lock", "requirements-release.lock",
        "schemas/qa-attestation.schema.json", "schemas/asset-contract.schema.json",
        "profiles/repo-generic.json", "tests/__init__.py", "tests/fixtures/corpus.py",
        "tests/test_release.py", "scripts/reproducible_build.py", "transparency_assurance/cli.py",
    ):
        assert required in rel, required
    # setuptools always adds its own <name>.egg-info/ metadata to an sdist; anything else is stray.
    assert [p for p in rel if p and ".egg-info" not in p and _STRAY.search(p)] == []
    assert not any(p.startswith((".github/", ".devcontainer/")) for p in rel)


@needs_build
def test_wheel_contains_only_package_and_metadata(built):
    wheel = built / f"marla_transparency_assurance-{VERSION}-py3-none-any.whl"
    with zipfile.ZipFile(wheel) as zf:
        names = zf.namelist()
        dist_info = f"marla_transparency_assurance-{VERSION}.dist-info/"
        assert all(n.startswith(("transparency_assurance/", dist_info)) for n in names)
        assert not any("__pycache__" in n or n.endswith(".pyc") for n in names)
        assert f"{dist_info}licenses/LICENSE" in names and f"{dist_info}licenses/NOTICE" in names
        meta = zf.read(f"{dist_info}METADATA").decode()
        entry = zf.read(f"{dist_info}entry_points.txt").decode()
    assert f"Version: {VERSION}\n" in meta
    assert "License-Expression: Apache-2.0" in meta
    assert "Requires-Python: >=3.11" in meta
    assert "transparency = transparency_assurance.cli:main" in entry
    src = {p.relative_to(ROOT).as_posix() for p in (ROOT / "transparency_assurance").glob("*.py")}
    assert src <= set(names)
