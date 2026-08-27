from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tools import build_public_snapshot, check_publication, verify_portfolio_site


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def _commit(root: Path, message: str) -> None:
    _git(root, "add", "--all")
    _git(
        root,
        "-c", "user.name=Publication Test",
        "-c", "user.email=publication@example.invalid",
        "commit", "-m", message,
    )


def _clean_repository(root: Path) -> None:
    _git(root, "init", "--initial-branch=main")
    (root / "capabilities.yaml").write_text("evidence_items: []\n", encoding="utf-8")
    (root / "README.md").write_text("# Public reference\n", encoding="utf-8")
    _commit(root, "Initial public snapshot")


def _copy_publication_guard(root: Path) -> None:
    project_root = Path(__file__).resolve().parents[2]
    scanner = root / "tools" / "check_publication.py"
    hook = root / "tools" / "git-hooks" / "pre-commit"
    installer = root / "tools" / "install_git_hooks.sh"
    scanner.parent.mkdir(parents=True, exist_ok=True)
    hook.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(project_root / "tools" / "check_publication.py", scanner)
    shutil.copy2(project_root / "tools" / "git-hooks" / "pre-commit", hook)
    shutil.copy2(project_root / "tools" / "install_git_hooks.sh", installer)
    hook.chmod(hook.stat().st_mode | 0o111)
    installer.chmod(installer.stat().st_mode | 0o111)


def test_strict_publication_scan_accepts_clean_single_root_history(tmp_path) -> None:
    _clean_repository(tmp_path)

    assert check_publication.run(tmp_path) == []

    (tmp_path / "README.md").write_text("# Updated public reference\n", encoding="utf-8")
    _commit(tmp_path, "Update public reference")
    assert any(
        finding.check == "fresh-history" for finding in check_publication.run(tmp_path)
    )
    assert check_publication.run(tmp_path, require_fresh_history=False) == []


def _write_pages_artifact(root: Path) -> None:
    _git(root, "init", "--initial-branch=main")
    project_root = Path(__file__).resolve().parents[2]
    for relative in check_publication.PAGES_ARTIFACT_FILES:
        path = root / relative
        if relative.endswith(".html"):
            path.write_text(
                '<main aria-label="Evidence boundary">'
                "physical-ion verified capability count: 0"
                "</main>\n",
                encoding="utf-8",
            )
        elif relative == "VERSION":
            path.write_text("v-test\n", encoding="utf-8")
        elif relative.endswith(".gif"):
            shutil.copy2(project_root / "site" / relative, path)
        else:
            path.touch()
    _git(root, "add", "--all")


def test_tree_scan_accepts_exact_claim_bounded_pages_artifact(tmp_path) -> None:
    _write_pages_artifact(tmp_path)

    assert check_publication.run(tmp_path, include_history=False) == []


@pytest.fixture(scope="session")
def rendered_gif(tmp_path_factory) -> bytes:
    """A real animated GIF from the bundled generator, rendered once per session.

    The sanitizer is still shipped, so it still needs coverage; the site no longer
    commits the artifact, so the fixture renders one instead of reading site/.
    """

    from tools.generate_autocalibration_gif import save_gif

    output = tmp_path_factory.mktemp("gif") / "autocalibration-flow.gif"
    save_gif(output)
    return output.read_bytes()


def _write_gif_repository(root: Path, raw: bytes) -> Path:
    _clean_repository(root)
    target = root / "site" / "autocalibration-flow.gif"
    target.parent.mkdir(parents=True)
    target.write_bytes(raw)
    _git(root, "add", "--all")
    return target


def test_tree_scan_accepts_a_generated_gif(tmp_path, rendered_gif: bytes) -> None:
    _write_gif_repository(tmp_path, rendered_gif)

    assert check_publication.run(tmp_path, include_history=False) == []


def test_tree_scan_rejects_malformed_allowlisted_gif(tmp_path) -> None:
    _write_gif_repository(tmp_path, b"not-a-gif")

    findings = check_publication.run(tmp_path, include_history=False)

    assert any(finding.check == "binary-format" for finding in findings)


def test_tree_scan_rejects_gif_comment_metadata(tmp_path, rendered_gif: bytes) -> None:
    _write_gif_repository(
        tmp_path, rendered_gif[:-1] + b"\x21\xfe\x06secret\x00" + rendered_gif[-1:]
    )

    findings = check_publication.run(tmp_path, include_history=False)

    assert any(finding.check == "gif-metadata" for finding in findings)


def test_bundled_fonts_are_the_pinned_upstream_bytes() -> None:
    project_root = Path(__file__).resolve().parents[2]
    for relative, digest in check_publication.PINNED_BINARY_SHA256.items():
        raw = (project_root / relative).read_bytes()
        assert raw.startswith(check_publication.TRUETYPE_SIGNATURE), relative
        assert hashlib.sha256(raw).hexdigest() == digest, relative


def test_every_non_gif_binary_on_the_allowlist_is_pinned() -> None:
    unpinned = {
        path for path in check_publication.ALLOWED_BINARY_ASSETS
        if not path.endswith(".gif") and path not in check_publication.PINNED_BINARY_SHA256
    }
    assert unpinned == set()


def _write_bundled_font(root: Path) -> Path:
    _clean_repository(root)
    project_root = Path(__file__).resolve().parents[2]
    relative = "tools/fonts/DejaVuSansMono.ttf"
    target = root / relative
    target.parent.mkdir(parents=True)
    shutil.copy2(project_root / relative, target)
    _git(root, "add", "--all")
    return target


def test_tree_scan_accepts_a_pinned_bundled_font(tmp_path) -> None:
    _write_bundled_font(tmp_path)

    assert check_publication.run(tmp_path, include_history=False) == []


def test_tree_scan_rejects_font_bytes_that_drift_from_the_pin(tmp_path) -> None:
    target = _write_bundled_font(tmp_path)
    raw = target.read_bytes()
    target.write_bytes(raw + b"\x00")

    findings = check_publication.run(tmp_path, include_history=False)

    assert any(finding.check == "binary-pin" for finding in findings)


def test_tree_scan_rejects_a_font_that_is_not_truetype(tmp_path) -> None:
    target = _write_bundled_font(tmp_path)
    target.write_bytes(b"OTTO" + b"\x00" * 64)

    findings = check_publication.run(tmp_path, include_history=False)

    assert any(finding.check == "binary-format" for finding in findings)


def test_pages_scanner_and_site_verifier_share_the_same_allowlist() -> None:
    assert check_publication.PAGES_ARTIFACT_FILES == verify_portfolio_site.EXPECTED_FILES


def _write_manifest_backed_public_snapshot(root: Path) -> None:
    files = {
        "README.md": b"# Public reference\n",
        "tools/verify_portfolio_site.py": b"# verifier fixture\n",
    }
    entries = []
    for relative, raw in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        entries.append(
            {
                "path": relative,
                "bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
        )
    (root / "PUBLIC_SNAPSHOT_MANIFEST.json").write_text(
        json.dumps(
            {
                "schema": "tisl.public-snapshot/v1",
                "source_history_included": False,
                "files": entries,
            }
        )
        + "\n",
        encoding="utf-8",
    )


def test_site_verifier_accepts_manifest_backed_public_snapshot(tmp_path) -> None:
    _write_manifest_backed_public_snapshot(tmp_path)

    verify_portfolio_site.audit_public_snapshot_without_site(tmp_path)


def test_site_verifier_rejects_public_snapshot_file_drift(tmp_path) -> None:
    _write_manifest_backed_public_snapshot(tmp_path)
    (tmp_path / "README.md").write_text("# Drifted public reference\n", encoding="utf-8")

    with pytest.raises(AssertionError, match="does not match its manifest"):
        verify_portfolio_site.audit_public_snapshot_without_site(tmp_path)


def test_pages_artifact_shape_and_boundaries_fail_closed(tmp_path) -> None:
    _write_pages_artifact(tmp_path)
    (tmp_path / "scope.html").write_text("<main>unbounded claim</main>\n", encoding="utf-8")

    try:
        check_publication.run(tmp_path, include_history=False)
    except RuntimeError as exc:
        assert "exact claim-bounded GitHub Pages artifact" in str(exc)
    else:
        raise AssertionError("an unbounded Pages artifact must not pass publication scan")


def test_local_hook_scans_staged_index_even_if_worktree_is_cleaned(tmp_path) -> None:
    _clean_repository(tmp_path)
    _copy_publication_guard(tmp_path)
    _commit(tmp_path, "Install publication guard")

    subprocess.run(
        ["sh", "tools/install_git_hooks.sh"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHON": sys.executable},
    )
    assert subprocess.run(
        ["git", "config", "--local", "--get", "core.hooksPath"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip() == "tools/git-hooks"

    fixture_value = "actual-" + "production-secret"
    staged = tmp_path / "staged.txt"
    staged.write_text('password = "' + fixture_value + '"\n', encoding="utf-8")
    _git(tmp_path, "add", "staged.txt")
    staged.write_text("synthetic placeholder\n", encoding="utf-8")
    failed = subprocess.run(
        [
            "git",
            "-c", "user.name=Publication Test",
            "-c", "user.email=publication@example.invalid",
            "commit", "-m", "Guard staged content",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHON": sys.executable},
    )

    assert failed.returncode != 0
    assert "credential" in (failed.stdout + failed.stderr).casefold()


def test_local_hook_isolates_git_environment_in_linked_worktree(tmp_path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    _clean_repository(source)
    _copy_publication_guard(source)
    _commit(source, "Install publication guard")
    subprocess.run(
        ["sh", "tools/install_git_hooks.sh"],
        cwd=source,
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHON": sys.executable},
    )

    linked = tmp_path / "linked"
    _git(source, "worktree", "add", "-b", "linked-test", str(linked))
    (linked / "README.md").write_text("# Linked worktree update\n", encoding="utf-8")
    _git(linked, "add", "README.md")
    completed = subprocess.run(
        [
            "git",
            "-c", "user.name=Publication Test",
            "-c", "user.email=publication@example.invalid",
            "commit", "-m", "Commit from linked worktree",
        ],
        cwd=linked,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHON": sys.executable},
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert subprocess.run(
        ["git", "config", "--bool", "core.bare"],
        cwd=source,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip() == "false"
    for worktree in (source, linked):
        assert subprocess.run(
            ["git", "status", "--short"],
            cwd=worktree,
            check=False,
            capture_output=True,
            text=True,
        ).returncode == 0


def test_strict_publication_scan_checks_tree_and_every_history_blob(tmp_path) -> None:
    _clean_repository(tmp_path)
    sensitive = "\n".join(
        (
            "endpoint = http://" + "10.42." + "19.233",
            "path = /" + "Users/private-user/lab",
            "source = artiq" + "controller",
            "api_key = \"" + "gh" + "p_" + "A" * 35 + "\"",
        )
    )
    (tmp_path / "private.txt").write_text(sensitive, encoding="utf-8")
    private_message = "Update " + "source-" + "system-" + "inventory"
    _commit(tmp_path, private_message)
    (tmp_path / "private.txt").unlink()

    checks = {finding.check for finding in check_publication.run(tmp_path)}

    assert {"fresh-history", "network-address", "absolute-home", "private-provenance", "credential"} <= checks
    assert any(
        finding.check == "private-provenance"
        and finding.location.startswith("git-message:")
        for finding in check_publication.run(tmp_path)
    )


def test_strict_publication_scan_checks_extensionless_history_blobs(tmp_path) -> None:
    _clean_repository(tmp_path)
    (tmp_path / "PRIVATE_SOURCE").write_text(
        "path = /" + "Users/private-user/lab\n",
        encoding="utf-8",
    )
    _commit(tmp_path, "Add extensionless private source")
    (tmp_path / "PRIVATE_SOURCE").unlink()

    findings = check_publication.run(tmp_path)

    assert any(
        finding.check == "absolute-home" and "PRIVATE_SOURCE" in finding.location
        for finding in findings
    )


def test_secret_scan_cannot_be_bypassed_by_json_yaml_or_binary_markers() -> None:
    fixture_value = "actual-" + "production-secret"
    basic_value = "dXNl" + "cjpwYXNzd29yZA=="
    jwt_value = "eyJ" + "hbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0" + "." + "c2lnbmF0dXJl"
    netrc_key = "pass" + "word"
    samples = {
        "docs/capture.bin": b"\0password = \"" + fixture_value.encode() + b"\"",
        "config.json": ('{"password": "' + fixture_value + '"}').encode(),
        "config.yaml": ("password: " + fixture_value).encode(),
        "tools/check_publication.py": ("password = \"" + fixture_value + "\"").encode(),
        "multiline.json": ('{"password":\n"' + fixture_value + '"}').encode(),
        "generic-token.txt": ("token = \"" + fixture_value + "\"").encode(),
        "generic-secret.txt": ("secret = \"" + fixture_value + "\"").encode(),
        "short-password.txt": b'password = "' + b"real" + b'123"',
        "prefixed-env.txt": ("TISL_REMOTE_BRIDGE_TOKEN=\"" + fixture_value + "\"").encode(),
        "sdk-key.txt": ("AWS_SECRET_ACCESS_KEY=\"" + fixture_value + "\"").encode(),
        "auth-header.txt": ("authorization=\"Bearer " + fixture_value + "\"").encode(),
        "url-userinfo.txt": ("https://admin:" + fixture_value + "@example.invalid").encode(),
        "basic-auth.txt": ("Authorization: Basic " + basic_value).encode(),
        ".netrc": (
            "machine example.invalid login operator " + netrc_key + " " + fixture_value
        ).encode(),
        "database-url.txt": (
            "postgresql://operator:" + fixture_value + "@database.example.invalid/app"
        ).encode(),
        "standalone-jwt.txt": jwt_value.encode(),
    }

    for location, raw in samples.items():
        findings = check_publication._content_findings(location, raw)
        assert any(finding.check == "credential" for finding in findings), location


def test_strict_scan_rejects_opaque_assets_without_a_sanitizer() -> None:
    findings = check_publication._content_findings("docs/capture.png", b"\x89PNG\0opaque")

    assert any(finding.check == "unsupported-binary" for finding in findings)


def test_strict_scan_rejects_private_work_item_references() -> None:
    reference = "P" + "R #42"

    findings = check_publication._content_findings("CHANGELOG.md", reference.encode())

    assert any(finding.check == "private-provenance" for finding in findings)


def test_network_scan_covers_ipv4_ipv6_and_bracketed_url_hosts() -> None:
    ipv4 = "198" + ".51.100.17"
    ipv6 = "2001" + ":" + "db8" + "::" + "17"
    samples = (
        f"endpoint = http://{ipv4}:8420",
        f"endpoint = https://[{ipv6}]:8443",
        f"bind = {ipv6}",
    )

    for text in samples:
        findings = check_publication._content_findings("config.txt", text.encode())
        assert any(finding.check == "network-address" for finding in findings), text


def test_network_scan_rejects_internal_hostnames() -> None:
    internal_hostname = "control" + ".lab" + ".internal"
    mixed_case_hostname = "Control" + ".Lab" + ".Internal"

    for text in (
        f"endpoint=https://{internal_hostname}/api",
        f"https://{mixed_case_hostname}/api",
    ):
        findings = check_publication._content_findings("config.txt", text.encode())

        assert any(finding.check == "network-address" for finding in findings), text


def test_network_scan_allows_numeric_loopback_and_unspecified_bind_hosts() -> None:
    loopback_v6 = ":" + ":1"
    mapped_loopback = ":" + ":ffff:" + "127.0.0.1"
    unspecified_v6 = ":" + ":"
    text = "\n".join((
        "http://127.0.0.1:8420",
        f"http://[{loopback_v6}]:8420",
        f"http://[{mapped_loopback}]:8420",
        f"bind={unspecified_v6}",
        "bind=0.0.0.0",
    ))

    findings = check_publication._content_findings("config.txt", text.encode())

    assert not any(finding.check == "network-address" for finding in findings)


def test_public_snapshot_allowlist_rejects_internal_and_generated_paths() -> None:
    lower_inventory = "docs/source_" + "system_" + "inventory.md"
    assert build_public_snapshot._allowed("src/tisl/contracts/run.py")
    assert build_public_snapshot._allowed("docs/SUPPORT_MATRIX.md")
    assert build_public_snapshot._allowed("AGENTS.md")
    assert build_public_snapshot._allowed("README.zh-TW.md")
    assert not build_public_snapshot._allowed("CLAUDE.md")
    assert not build_public_snapshot._allowed("docs/private_INVENTORY.md")
    assert not build_public_snapshot._allowed(lower_inventory)
    assert not build_public_snapshot._allowed("docs/Review-Summary.md")
    assert not build_public_snapshot._allowed("docs/.netrc")
    assert not build_public_snapshot._allowed("src/tisl/__pycache__/run.pyc")
    assert not build_public_snapshot._allowed("../outside.txt")


def test_forbidden_paths_are_case_insensitive_and_cover_secret_configs(tmp_path) -> None:
    _clean_repository(tmp_path)
    forbidden = (
        "docs/source_" + "system_" + "inventory.md",
        "docs/Review-Summary.md",
        "docs/.NeTrC",
    )
    for relative in forbidden:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("redacted fixture\n", encoding="utf-8")

    locations = {
        finding.location for finding in check_publication.check_forbidden_paths(tmp_path)
    }

    assert set(forbidden) <= locations


def test_snapshot_force_tracks_source_files_ignored_by_exported_gitignore(tmp_path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    _git(source, "init", "--initial-branch=main")
    (source / ".gitignore").write_text("docs/hidden.txt\n", encoding="utf-8")
    hidden = source / "docs" / "hidden.txt"
    hidden.parent.mkdir()
    hidden.write_text("public fixture\n", encoding="utf-8")
    _git(source, "add", ".gitignore")
    _git(source, "add", "--force", "docs/hidden.txt")
    _commit(source, "Tracked ignored fixture")

    output = tmp_path / "public"
    build_public_snapshot.build(output, verify=False, source_root=source)

    indexed = subprocess.run(
        ["git", "ls-files"], cwd=output, check=True, capture_output=True, text=True,
    ).stdout.splitlines()
    manifest = (output / "PUBLIC_SNAPSHOT_MANIFEST.json").read_text(encoding="utf-8")
    assert "docs/hidden.txt" in indexed
    assert '"path": "docs/hidden.txt"' in manifest
    assert subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=output, check=True, capture_output=True, text=True,
    ).stdout == ""
