#!/usr/bin/env python3
"""Helpers for the GitHub release workflow."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = ROOT / "pyproject.toml"
CHANGELOG = ROOT / "CHANGELOG.md"
SEMVER_PATTERN = re.compile(r"^\d+\.\d+\.\d+$")
REQUIRED_CI_JOBS = ("lint", "test (3.12)", "plugin-test", "windows", "macos-managed", "build")


def _github_json(path: str, *, runner: Callable[..., Any] | None = None) -> dict[str, Any]:
    run = runner or subprocess.run
    try:
        result = run(["gh", "api", "--method", "GET", path], check=False,
                     capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("Unable to read GitHub release prerequisites") from exc
    if result.returncode:
        raise ValueError("Unable to read GitHub release prerequisites")
    try:
        data = json.loads(result.stdout)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid GitHub release prerequisite response") from exc
    if not isinstance(data, dict):
        raise ValueError("Invalid GitHub release prerequisite response")
    return data


def _release_repository_prefix(repository: str, commit: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ValueError("Invalid release repository")
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("Release commit must be a full lowercase SHA")
    return f"repos/{repository}"


def verify_release_tag(
    repository: str, version: str, commit: str, *, api: Callable[[str], dict[str, Any]] | None = None,
) -> str:
    """Resolve the remote tag without checking out its mutable ref."""
    prefix = _release_repository_prefix(repository, commit)
    _validate_semver(version)
    fetch = api or _github_json
    target = fetch(f"{prefix}/git/ref/tags/v{version}").get("object")
    visited = set()
    for _ in range(8):
        if not isinstance(target, dict) or not isinstance(target.get("sha"), str):
            break
        sha = target["sha"]
        if not re.fullmatch(r"[0-9a-f]{40}", sha) or sha in visited:
            break
        if target.get("type") == "commit":
            if sha != commit:
                raise ValueError("Remote release tag does not match the checked commit")
            return sha
        if target.get("type") != "tag":
            break
        visited.add(sha)
        target = fetch(f"{prefix}/git/tags/{sha}").get("object")
    raise ValueError("Invalid release tag target")


def verify_release_readiness(
    repository: str, ref: str, commit: str, *, api: Callable[[str], dict[str, Any]] | None = None,
    root: Path | None = None,
) -> int:
    """Require the native coverage policy and default branch's complete push CI."""
    prefix = _release_repository_prefix(repository, commit)
    fetch = api or _github_json
    branch = fetch(prefix).get("default_branch")
    if not isinstance(branch, str) or not branch or ref != f"refs/heads/{branch}":
        raise ValueError("Releases must run from the repository default branch")
    branch_path = f"{prefix}/git/ref/heads/{quote(branch, safe='')}"

    def require_current_head() -> None:
        target = fetch(branch_path).get("object")
        if not isinstance(target, dict) or target.get("sha") != commit:
            raise ValueError("Release commit is not the current default branch head")

    require_current_head()
    _verify_native_validation(ROOT if root is None else root)
    query = urlencode({"head_sha": commit, "event": "push", "branch": branch, "per_page": 100})
    response = fetch(f"{prefix}/actions/workflows/ci.yml/runs?{query}")
    runs = response.get("workflow_runs")
    if not isinstance(runs, list):
        raise ValueError("Invalid CI workflow response")
    matching = [run for run in runs if isinstance(run, dict)
                and run.get("head_sha") == commit and run.get("head_branch") == branch
                and run.get("event") == "push" and type(run.get("id")) is int]
    if not matching:
        raise ValueError("No CI push run exists for the release commit on the default branch")
    latest = max(matching, key=lambda run: run["id"])
    if latest.get("status") != "completed" or latest.get("conclusion") != "success":
        raise ValueError("Latest CI run for the release commit has not succeeded")
    run_id = latest["id"]
    response = fetch(f"{prefix}/actions/runs/{run_id}/jobs?filter=latest&per_page=100")
    jobs = response.get("jobs")
    if not isinstance(jobs, list) or response.get("total_count") != len(jobs):
        raise ValueError("Incomplete CI job response")
    for name in REQUIRED_CI_JOBS:
        found = [job for job in jobs if isinstance(job, dict) and job.get("name") == name]
        if len(found) != 1 or found[0].get("status") != "completed" or found[0].get("conclusion") != "success":
            raise ValueError(f"Required CI job {name} has not succeeded")
    require_current_head()
    return run_id


def _native_runtime_fingerprint(root: Path) -> str:
    """Hash native runtime paths and LF-normalized source without Git history."""
    package = root / "otel_hooks"
    files = {root / name for name in (
        "otel_hook.py", "enrichment_connectors.py", "otel_hooks/__init__.py", "plugin/opencode.ts",
    )}
    try:
        if any(path.is_symlink() for path in (*files, package, root / "plugin", *package.rglob("*"))):
            raise ValueError("Native runtime source must not contain symbolic links")
        files.update(package.rglob("*.py"))
        digest = hashlib.sha256(b"otel-hooks-native-runtime-v1\0")
        for path in sorted(files, key=lambda item: item.relative_to(root).as_posix()):
            digest.update(path.relative_to(root).as_posix().encode("utf-8") + b"\0")
            digest.update(hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).digest())
    except OSError as exc:
        raise ValueError("Unable to read native runtime source") from exc
    return digest.hexdigest()


def _verify_native_validation(root: Path) -> None:
    version = read_project_version(root / "pyproject.toml")
    path = root / "docs" / f"release-{version}-validation.json"
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        raise ValueError(f"Native validation record for {version} is missing or invalid") from exc
    if not isinstance(record, dict) or record.get("candidate_version") != version:
        raise ValueError(f"Native validation record does not match candidate {version}")
    native = record.get("native_canaries")
    if not isinstance(native, dict) or (
        native.get("native_matrix_complete") is not True and not _allows_cursor_advisory(version, native)
    ):
        raise ValueError(f"Native validation for {version} is incomplete")
    expected = native.get("runtime_source_sha256")
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("Native runtime fingerprint is missing or invalid")
    if expected != _native_runtime_fingerprint(root):
        raise ValueError("Native runtime fingerprint does not match the validated source")


def _allows_cursor_advisory(version: str, native: dict[str, Any]) -> bool:
    """Allow only 0.16.0's explicit, incomplete Cursor coverage record."""
    if (version != "0.16.0" or native.get("native_matrix_complete") is not False
            or native.get("advisory_adapters") != ["cursor"]):
        return False
    adapters = native.get("adapters")
    if not isinstance(adapters, list):
        return False
    expected = {name: "passed" for name in (
        "claude", "codex", "copilot", "gemini", "opencode", "antigravity",
    )}
    expected.update(cursor="native_validation_incomplete", windsurf="outside_native_validation_scope")
    seen = set()
    for row in adapters:
        if not isinstance(row, dict):
            return False
        adapter = row.get("adapter")
        if (not isinstance(adapter, str) or adapter in seen or adapter not in expected
                or row.get("status") != expected[adapter]):
            return False
        seen.add(adapter)
    return set(expected) - {"windsurf"} <= seen


def _validate_semver(version: str) -> str:
    if not SEMVER_PATTERN.fullmatch(version):
        raise ValueError(
            f"version must be in semver format (MAJOR.MINOR.PATCH, e.g. 0.3.0), got: {version}"
        )
    return version


def read_project_version(pyproject_path: Path = PYPROJECT) -> str:
    try:
        text = pyproject_path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ValueError(f"{pyproject_path.name} not found") from exc

    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{pyproject_path.name} is not valid TOML") from exc

    try:
        version = data["project"]["version"]
    except KeyError as exc:
        raise ValueError(f"{pyproject_path.name} missing [project].version") from exc

    return _validate_semver(str(version))


def version_tag_exists(version: str, root: Path = ROOT) -> bool:
    result = subprocess.run(
        ["git", "show-ref", "--tags", "--verify", "--quiet", f"refs/tags/v{version}"],
        cwd=root,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return result.returncode == 0


def parse_semantic_release_output(output: str) -> str | None:
    if "No release will be made" in output:
        return None

    versions = [
        line.strip()
        for line in output.splitlines()
        if SEMVER_PATTERN.fullmatch(line.strip())
    ]
    return versions[-1] if versions else None


def determine_version(
    *,
    manual_version: str | None = None,
    force: str | None = None,
    root: Path = ROOT,
    runner: Callable[..., Any] | None = None,
) -> str | None:
    if manual_version:
        requested = _validate_semver(manual_version)
        if version_tag_exists(requested, root):
            return None
        return requested

    project_version = read_project_version(root / "pyproject.toml")
    if not version_tag_exists(project_version, root):
        return project_version

    run_cmd = runner or subprocess.run
    command = ["semantic-release", "version", "--print"]
    if force:
        command.append(f"--{force}")
    result = run_cmd(
        command,
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )
    output = "\n".join(part for part in (result.stdout, result.stderr) if part)
    return parse_semantic_release_output(output)


def extract_release_notes(version: str, changelog_path: Path = CHANGELOG) -> str:
    _validate_semver(version)
    try:
        text = changelog_path.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError) as exc:
        raise ValueError(f"{changelog_path.name} not found") from exc
    heading = re.compile(
        rf"^## {re.escape(version)}(?: \([^)]+\))?\s*$",
        flags=re.MULTILINE,
    )
    match = heading.search(text)
    if not match:
        raise ValueError(f"no changelog section found for {version}")

    next_heading = re.search(r"^##\s+", text[match.end() :], flags=re.MULTILINE)
    section_end = match.end() + next_heading.start() if next_heading else None
    section = text[match.end() : section_end].strip()
    if not section:
        raise ValueError(f"changelog section for {version} is empty")
    return f"{section}\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)

    determine = subparsers.add_parser("determine-version")
    determine.add_argument("--version")
    determine.add_argument("--force", choices=["patch", "minor", "major"])

    readiness = subparsers.add_parser("verify-readiness")
    readiness.add_argument("--repository", required=True)
    readiness.add_argument("--ref", required=True)
    readiness.add_argument("--commit", required=True)

    subparsers.add_parser("native-fingerprint")

    tag = subparsers.add_parser("verify-tag")
    tag.add_argument("--repository", required=True)
    tag.add_argument("--version", required=True)
    tag.add_argument("--commit", required=True)

    notes = subparsers.add_parser("release-notes")
    notes.add_argument("version")

    args = parser.parse_args(argv)

    try:
        if args.command == "determine-version":
            version = determine_version(manual_version=args.version, force=args.force)
            if version:
                print(version)
            return 0

        if args.command == "verify-readiness":
            run_id = verify_release_readiness(args.repository, args.ref, args.commit)
            print(f"Release prerequisites verified against CI run {run_id}")
            return 0

        if args.command == "native-fingerprint":
            print(_native_runtime_fingerprint(ROOT))
            return 0

        if args.command == "verify-tag":
            verify_release_tag(args.repository, args.version, args.commit)
            print("Remote release tag matches the checked source")
            return 0

        print(extract_release_notes(args.version), end="")
        return 0
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
