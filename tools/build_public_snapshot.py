#!/usr/bin/env python3
"""Export a sanitized TISL tree and create a deterministic fresh Git history."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
ROOT_FILES = {
    ".gitignore", "AGENTS.md", "CHANGELOG.md", "DECISIONS.md", "LICENSE", "NOTICE", "README.md",
    "README.zh-TW.md",
    "capabilities.yaml", "demos.yaml", "pyproject.toml", "quality_attributes.yaml",
    "start_pyqt.sh",
}
ROOT_DIRS = {
    ".github", "benchmarks", "demos", "devices", "docs", "evidence", "examples",
    "plugins", "profiles", "src", "tests", "tools",
}
EXCLUDED_PARTS = {
    ".git", ".hypothesis", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".venv",
    "__pycache__", "build", "dist",
}
EXCLUDED_NAMES = {"CLAUDE.md"}
EXCLUDED_SUFFIXES = {".bak", ".pyc"}
SECRET_CONFIG_NAMES = {".env", ".netrc", ".npmrc", ".pypirc"}


def _git_files(root: Path = ROOT) -> list[str]:
    process = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=root, capture_output=True, check=True,
    )
    return sorted(item.decode("utf-8") for item in process.stdout.split(b"\0") if item)


def _allowed(relative: str) -> bool:
    path = PurePosixPath(relative)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        return False
    if EXCLUDED_PARTS.intersection(path.parts) or path.name in EXCLUDED_NAMES:
        return False
    folded_parts = tuple(part.casefold() for part in path.parts)
    normalized_parts = tuple(re.sub(r"[^a-z0-9]+", "_", part) for part in folded_parts)
    if any(
        "inventory" in part
        or "review_summary" in normalized
        or part in SECRET_CONFIG_NAMES
        or part.startswith(".env.")
        for part, normalized in zip(folded_parts, normalized_parts)
    ):
        return False
    if path.suffix.casefold() in EXCLUDED_SUFFIXES:
        return False
    return relative in ROOT_FILES or path.parts[0] in ROOT_DIRS


def _run(args: list[str], *, cwd: Path, env: dict[str, str] | None = None) -> str:
    process = subprocess.run(args, cwd=cwd, env=env, text=True, capture_output=True)
    if process.returncode:
        raise RuntimeError(f"{' '.join(args)} failed:\n{process.stdout}{process.stderr}")
    return process.stdout


def build(output: Path, *, verify: bool = True, source_root: Path = ROOT) -> Path:
    source_root = source_root.resolve()
    output = output.resolve()
    if output == source_root or source_root in output.parents:
        raise ValueError("output must be outside the source repository")
    if output.exists():
        raise FileExistsError(f"output already exists: {output}")

    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{output.name}.", dir=output.parent))
    try:
        copied: list[dict[str, str | int]] = []
        for relative in _git_files(source_root):
            if not _allowed(relative):
                continue
            source = source_root / relative
            if source.is_symlink():
                raise ValueError(f"refusing to export symlink: {relative}")
            if not source.is_file():
                continue
            destination = staging / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
            raw = destination.read_bytes()
            copied.append({"path": relative, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})

        manifest = {
            "schema": "tisl.public-snapshot/v1",
            "source_history_included": False,
            "files": copied,
        }
        (staging / "PUBLIC_SNAPSHOT_MANIFEST.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8",
        )

        _run(["git", "init", "--initial-branch=main"], cwd=staging)
        _run(["git", "config", "user.name", "TISL Publication Builder"], cwd=staging)
        _run(["git", "config", "user.email", "publication@example.invalid"], cwd=staging)
        # Force-add the exact exported set. A source file can be tracked while
        # matching .gitignore; plain `git add --all` would silently omit it from
        # fresh history while leaving it in a tarred staging tree.
        _run(["git", "add", "--force", "--all"], cwd=staging)
        expected_paths = sorted([str(item["path"]) for item in copied] + ["PUBLIC_SNAPSHOT_MANIFEST.json"])
        indexed_paths = sorted(_run(["git", "ls-files"], cwd=staging).splitlines())
        if indexed_paths != expected_paths:
            missing = sorted(set(expected_paths) - set(indexed_paths))
            extra = sorted(set(indexed_paths) - set(expected_paths))
            raise RuntimeError(f"snapshot index mismatch: missing={missing}, extra={extra}")
        epoch = os.environ.get("SOURCE_DATE_EPOCH", "946684800")
        commit_env = dict(os.environ)
        commit_env.update({"GIT_AUTHOR_DATE": f"@{epoch} +0000", "GIT_COMMITTER_DATE": f"@{epoch} +0000"})
        _run(["git", "commit", "-m", "Initial public snapshot"], cwd=staging, env=commit_env)
        if _run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=staging):
            raise RuntimeError("snapshot contains uncommitted or untracked files")

        if verify:
            _run([sys.executable, "tools/check_publication.py"], cwd=staging)
        staging.replace(output)
        return output
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--no-verify", action="store_true", help="build without the strict publication scan")
    args = parser.parse_args()
    try:
        output = build(args.output, verify=not args.no_verify)
    except Exception as exc:
        print(f"public snapshot failed: {exc}", file=sys.stderr)
        return 1
    print(f"public snapshot created: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
