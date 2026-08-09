"""Release metadata must describe one coherent core/plugin contract."""

from __future__ import annotations

import importlib
import re
import subprocess
import sys
import tomllib
import zipfile
from email.parser import Parser
from pathlib import Path

import tisl


ROOT = Path(__file__).resolve().parents[2]
ACTION_SHA = re.compile(r"uses:\s+actions/[a-z-]+@([0-9a-f]{40})(?:\s|$)")
REPOSITORY_URL = "https://github.com/Yueh-H/trapped-ion-systems-engineering"


def _project(path: Path) -> dict[str, object]:
    return tomllib.loads(path.read_text(encoding="utf-8"))["project"]


def _build_system(path: Path) -> dict[str, object]:
    return tomllib.loads(path.read_text(encoding="utf-8"))["build-system"]


def test_core_distribution_and_runtime_versions_match() -> None:
    project = _project(ROOT / "pyproject.toml")
    assert _build_system(ROOT / "pyproject.toml")["requires"] == ["setuptools==84.0.0"]
    assert project["version"] == tisl.__version__ == "0.3.0"
    assert project["dependencies"] == []
    assert project["license"] == {"text": "Apache-2.0"}
    assert project["authors"] == [{"name": "Jen-Yueh Hsiao"}]
    assert project["urls"] == {
        "Repository": REPOSITORY_URL,
        "Documentation": f"{REPOSITORY_URL}#readme",
    }
    assert "dependencies" not in project["urls"]


def test_core_release_metadata_builds_as_a_real_wheel(tmp_path) -> None:
    build = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-build-isolation",
            "--no-deps",
            "--wheel-dir",
            str(tmp_path),
            str(ROOT),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert build.returncode == 0, build.stdout + build.stderr
    wheel, = tmp_path.glob("tisl-0.3.0-*.whl")
    with zipfile.ZipFile(wheel) as archive:
        metadata_name, = (
            name for name in archive.namelist() if name.endswith(".dist-info/METADATA")
        )
        metadata = archive.read(metadata_name).decode("utf-8")

    assert "Name: tisl\n" in metadata
    assert "Version: 0.3.0\n" in metadata
    assert "Requires-Python: <3.15,>=3.11\n" in metadata
    requirements = Parser().parsestr(metadata).get_all("Requires-Dist", [])
    assert requirements
    assert all("extra ==" in requirement for requirement in requirements)


def test_external_plugin_versions_and_core_constraints_match() -> None:
    for directory, package in (
        ("tisl-script-example", "tisl_script_example"),
        ("tisl-artiq-bridge", "tisl_artiq_bridge"),
    ):
        root = ROOT / "plugins" / directory
        project = _project(root / "pyproject.toml")
        assert _build_system(root / "pyproject.toml")["requires"] == ["setuptools==84.0.0"]
        sys.path.insert(0, str(root / "src"))
        try:
            module = importlib.import_module(package)
        finally:
            sys.path.remove(str(root / "src"))

        assert project["version"] == module.__version__ == "0.3.0"
        assert module.DESCRIPTOR.implementation_version == module.__version__
        assert project["dependencies"] == ["tisl>=0.3,<0.4"]
        assert project["readme"] == "README.md"
        assert project["license"] == {"text": "Apache-2.0"}
        assert project["authors"] == [{"name": "Jen-Yueh Hsiao"}]
        assert project["urls"] == {
            "Repository": REPOSITORY_URL,
            "Documentation": f"{REPOSITORY_URL}#readme",
        }
        assert (root / "LICENSE").is_file()
        assert (root / "NOTICE").is_file()
        assert (root / "LICENSE").read_bytes() == (ROOT / "LICENSE").read_bytes()
        assert (root / "NOTICE").read_bytes() == (ROOT / "NOTICE").read_bytes()


def test_release_workflow_pins_actions_and_rebuilds_artifacts() -> None:
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    action_lines = [line for line in workflow.splitlines() if "uses: actions/" in line]

    assert len(action_lines) == 7
    assert all(ACTION_SHA.search(line) for line in action_lines)
    assert 'replay_root="$RUNNER_TEMP/tisl-public-replay"' in workflow
    assert 'replay_dist="$RUNNER_TEMP/release-dist-replay"' in workflow
    assert 'cmp "$wheel" "$replay_dist/$(basename "$wheel")"' in workflow
    assert "tisl-0.3.0-source-replay.tar.gz" in workflow


def test_v030_release_identity_and_publication_decision_are_explicit() -> None:
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    policy = (ROOT / "docs" / "PUBLICATION_BOUNDARY.md").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    assert "## [0.3.0] — 2026-08-09" in changelog
    assert "v0.3.0 — Synthetic Reference Release" in changelog
    assert "## v0.3.0 publication decision" in policy
    assert "### v0.3.0 human release sign-off" in policy
    assert f"git clone {REPOSITORY_URL} && cd trapped-ion-systems-engineering" in readme
    assert "trapped-ion-control-studio" not in readme
