#!/usr/bin/env python3
"""Fail-closed publication scanner for the current tree and every Git blob.

Run this in the fresh-history snapshot produced by ``build_public_snapshot.py``.
``--root`` lets a local hook scan an exported Git index rather than the mutable
working tree. ``--report`` is available only for auditing a development
repository; strict mode never turns an unreadable file, missing dependency, or
Git error into a pass.
"""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

ROOT = Path(__file__).resolve().parents[1]
MAX_TEXT_BYTES = 2 * 1024 * 1024
TEXT_SUFFIXES = {
    ".cfg", ".css", ".html", ".ini", ".js", ".json", ".md", ".py",
    ".qasm", ".sh", ".toml", ".txt", ".yaml", ".yml",
}
TRUETYPE_SIGNATURE = b"\x00\x01\x00\x00"
ALLOWED_BINARY_ASSETS = {
    "autocalibration-flow.gif": (b"GIF87a", b"GIF89a"),
    "site/autocalibration-flow.gif": (b"GIF87a", b"GIF89a"),
    "tools/fonts/DejaVuSans.ttf": (TRUETYPE_SIGNATURE,),
    "tools/fonts/DejaVuSans-Bold.ttf": (TRUETYPE_SIGNATURE,),
    "tools/fonts/DejaVuSansMono.ttf": (TRUETYPE_SIGNATURE,),
    "tools/fonts/DejaVuSansMono-Bold.ttf": (TRUETYPE_SIGNATURE,),
}
# Bundled fonts have no metadata sanitizer; they are accepted only as the exact
# public upstream release bytes (DejaVu 2.37). Any other byte string is a finding
# until a reviewer updates the pin together with the file.
PINNED_BINARY_SHA256 = {
    "tools/fonts/DejaVuSans.ttf":
        "7da195a74c55bef988d0d48f9508bd5d849425c1770dba5d7bfc6ce9ed848954",
    "tools/fonts/DejaVuSans-Bold.ttf":
        "e6476c1b80502924294eed40894c5b18e06c181444ca953e5334262df9c27724",
    "tools/fonts/DejaVuSansMono.ttf":
        "b4a6c3e4faab8773f4ff761d56451646409f29abedd68f05d38c2df667d3c582",
    "tools/fonts/DejaVuSansMono-Bold.ttf":
        "bce60f1b4421acd9ea51ba6623d7024ecbe6817a953e3654df62a5e6bdf8f769",
}
SKIP_DIRS = {".git", ".hypothesis", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".venv", "build", "dist", "__pycache__"}
# Split private identifiers so the scanner source is not its own match.
PRIVATE_IDENTIFIERS = tuple(
    re.compile(value, re.IGNORECASE)
    for value in (
        "artiq" + "controller",
        "trappedion" + "fullstacksystem",
        "fox" + "conn",
        "hon" + r"\s*" + "hai",
        "h" + "hri",
        "鴻" + "海",
        "來源" + "系統",
        "legacy_" + "scan_reference",
        "legacy_" + "fullstack_reference",
        "internal-" + "reference",
        "source" + r"[\s_-]*" + "system" + r"[\s_-]*" + "inventory",
    )
)
ABSOLUTE_HOME = re.compile(
    r"(?<![A-Za-z0-9_])(?:/"
    r"Users/[^/\s]+|/"
    r"home/[^/\s]+|[A-Za-z]:\\"
    r"Users\\[^\\\s]+)"
)
PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
ASSIGNED_SECRET = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])['\"]?([A-Za-z_][A-Za-z0-9_-]*)"
    r"['\"]?\s*[=:]\s*(?:['\"]([^'\"\r\n]+)['\"]|"
    r"([A-Za-z0-9][A-Za-z0-9_./:@+\-]{7,})(?=\s*(?:[,}\]]|#.*)?$))"
)
URL_USERINFO = re.compile(
    r"(?i)(?:https?|postgres(?:ql)?|mysql|mariadb|redis|mongodb(?:\+srv)?|amqps?)"
    r"://[^/\s:@]+:([^@\s/]+)@"
)
AUTHORIZATION_CREDENTIAL = re.compile(
    r"(?i)\bauthorization\s*[:=]\s*['\"]?(?:basic|bearer)\s+"
    r"([A-Za-z0-9._~+/=-]{8,})"
)
NETRC_PASSWORD = re.compile(r"(?i)(?:^|\s)password\s+([^\s#]+)")
JWT_CREDENTIAL = re.compile(
    r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b"
)
INTERNAL_HOSTNAME = re.compile(
    r"(?<![A-Za-z0-9-])(?:[a-z0-9-]+\.)+(?:internal|local|lan)\b"
)
INTERNAL_HOSTNAME_CONTEXT = re.compile(
    r"(?i)(?:\b[A-Za-z][A-Za-z0-9+.-]*://(?:[^@\s/]+@)?|"
    r"\b(?:host|hostname|endpoint|server)\s*[:=]\s*['\"]?)"
    r"(?:[A-Za-z0-9-]+\.)+(?:internal|local|lan)\b"
)
# Candidate extraction is intentionally broader than a validating IPv6 regex.
# ``ipaddress`` is the authority; this expression only finds bracketed URL
# hosts and plain colon-delimited tokens without trying to reimplement RFC 4291.
IPV6_CANDIDATE = re.compile(
    r"(?<![A-Za-z0-9])\[?([0-9A-Fa-f:.%]{2,})\]?(?![A-Za-z0-9])"
)
PRIVATE_WORK_ITEM = re.compile(r"(?i)\b(?:PR|pull request|issue)\s*#\d+\b")
KNOWN_TOKEN = re.compile(
    r"\b(?:AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9_]{30,}|github_pat_[A-Za-z0-9_]{20,})\b"
)
SAFE_FIXTURE = re.compile(
    r"(?i)^(?:<[^>]+>|\$\{[^}]+\}|(?:bad|wrong)(?:\s+token)?|(?:test|dummy|example|operator|server|must-not|redacted|not-a-secret)[-_].*)$"
)
PAGES_ARTIFACT_FILES = frozenset({
    ".nojekyll",
    "VERSION",
    "architecture.html",
    "autocalibration-flow.gif",
    "calibration.html",
    "fullstack.html",
    "index.html",
    "portfolio.html",
    "scaleup.html",
    "scope.html",
    "verification.html",
})
PAGES_BOUNDARY_MARKERS = (
    'aria-label="Evidence boundary"',
    "no physical-ion result is claimed here",
)


@dataclass(frozen=True)
class Finding:
    check: str
    location: str
    message: str

    def render(self) -> str:
        return f"{self.location}: {self.message} [{self.check}]"


def _run_git(root: Path, *args: str) -> bytes:
    process = subprocess.run(
        ["git", *args], cwd=root, capture_output=True, check=False,
    )
    if process.returncode:
        detail = process.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"git {' '.join(args)} failed: {detail}")
    return process.stdout


def _is_declared_text_path(path: str) -> bool:
    """Return whether a path is expected to contain UTF-8-ish source text.

    Every tree file and Git blob is still read by the scanner.  This predicate is
    only used to turn NUL bytes into an error for files that claim to be text;
    opaque binary assets are inspected and then excluded from regex matching.
    """

    candidate = Path(path.rsplit(":", 1)[-1])
    return (
        candidate.suffix.lower() in TEXT_SUFFIXES
        or not candidate.suffix
        or candidate.name.startswith(".")
    )


def _candidate_paths(root: Path) -> list[Path]:
    raw = _run_git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
    return [root / value.decode("utf-8") for value in raw.split(b"\0") if value]


def _tree_files(root: Path) -> Iterable[tuple[str, bytes]]:
    for path in sorted(_candidate_paths(root)):
        if not path.is_file() or path.is_symlink():
            continue
        relative = path.relative_to(root)
        if SKIP_DIRS.intersection(relative.parts):
            continue
        yield relative.as_posix(), path.read_bytes()


def _history_blobs(root: Path) -> Iterable[tuple[str, bytes]]:
    commits = _run_git(root, "rev-list", "--all").decode().splitlines()
    if not commits:
        raise RuntimeError("repository has no commit history")

    objects: dict[str, str] = {}
    for commit in commits:
        entries = _run_git(root, "ls-tree", "-r", "-z", "--full-tree", commit)
        for entry in entries.split(b"\0"):
            if not entry:
                continue
            metadata, raw_path = entry.split(b"\t", 1)
            mode, kind, sha = metadata.decode().split()
            path = raw_path.decode("utf-8", "replace")
            if kind == "blob":
                objects.setdefault(sha, path)

    process = subprocess.Popen(
        ["git", "cat-file", "--batch"],
        cwd=root,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert process.stdin is not None and process.stdout is not None
    stderr_output = b""
    try:
        for sha, path in objects.items():
            process.stdin.write(f"{sha}\n".encode())
            process.stdin.flush()
            header = process.stdout.readline().decode("ascii", "replace").strip()
            parts = header.split()
            if len(parts) != 3 or parts[1] != "blob":
                raise RuntimeError(f"cannot read Git blob {sha}: {header}")
            size = int(parts[2])
            data = process.stdout.read(size)
            if process.stdout.read(1) != b"\n":
                raise RuntimeError(f"truncated Git blob {sha}")
            yield f"git:{sha[:12]}:{path}", data
    finally:
        process.stdin.close()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
            raise
        finally:
            process.stdout.close()
            if process.stderr is not None:
                stderr_output = process.stderr.read()
                process.stderr.close()
    if process.returncode:
        detail = stderr_output.decode("utf-8", "replace")
        raise RuntimeError(f"git cat-file failed: {detail.strip()}")


def _history_messages(root: Path) -> Iterable[tuple[str, bytes]]:
    commits = _run_git(root, "rev-list", "--all").decode().splitlines()
    if not commits:
        raise RuntimeError("repository has no commit history")
    for commit in commits:
        message = _run_git(root, "show", "-s", "--format=%B", commit)
        yield f"git-message:{commit[:12]}", message

    tags = _run_git(root, "for-each-ref", "--format=%(refname)", "refs/tags").decode().splitlines()
    for tag in tags:
        message = _run_git(root, "for-each-ref", "--format=%(contents)", tag)
        if message.strip():
            yield f"git-tag-message:{tag.removeprefix('refs/tags/')}.txt", message


def _skip_gif_sub_blocks(raw: bytes, offset: int) -> int | None:
    while offset < len(raw):
        size = raw[offset]
        offset += 1
        if size == 0:
            return offset
        offset += size
        if offset > len(raw):
            return None
    return None


def _gif_findings(location: str, raw: bytes) -> list[Finding]:
    """Validate an animated GIF without accepting opaque metadata blocks."""

    findings: list[Finding] = []
    if not raw.startswith((b"GIF87a", b"GIF89a")):
        return [Finding("binary-format", location, "allowlisted GIF has an invalid signature")]
    if len(raw) > MAX_TEXT_BYTES:
        return [Finding("bounded-binary", location, f"GIF exceeds {MAX_TEXT_BYTES} bytes")]
    if len(raw) < 14:
        return [Finding("binary-format", location, "allowlisted GIF is truncated")]

    offset = 13
    packed = raw[10]
    if packed & 0x80:
        offset += 3 * (2 ** ((packed & 0x07) + 1))

    frame_count = 0
    has_loop_extension = False
    has_trailer = False
    while offset < len(raw):
        marker = raw[offset]
        offset += 1
        if marker == 0x3B:
            has_trailer = True
            if offset != len(raw):
                findings.append(Finding("gif-metadata", location, "GIF has trailing data after its trailer"))
            break
        if marker == 0x2C:
            if offset + 9 > len(raw):
                findings.append(Finding("binary-format", location, "GIF image descriptor is truncated"))
                break
            local_packed = raw[offset + 8]
            offset += 9
            if local_packed & 0x80:
                offset += 3 * (2 ** ((local_packed & 0x07) + 1))
            if offset >= len(raw):
                findings.append(Finding("binary-format", location, "GIF image data is truncated"))
                break
            offset += 1  # LZW minimum code size.
            next_offset = _skip_gif_sub_blocks(raw, offset)
            if next_offset is None:
                findings.append(Finding("binary-format", location, "GIF image blocks are truncated"))
                break
            offset = next_offset
            frame_count += 1
            continue
        if marker == 0x21:
            if offset >= len(raw):
                findings.append(Finding("binary-format", location, "GIF extension is truncated"))
                break
            label = raw[offset]
            offset += 1
            if label == 0xFF:
                if offset >= len(raw):
                    findings.append(Finding("binary-format", location, "GIF application extension is truncated"))
                    break
                block_size = raw[offset]
                application = raw[offset + 1:offset + 1 + block_size]
                if block_size != 11 or application != b"NETSCAPE2.0":
                    findings.append(Finding("gif-metadata", location, "GIF contains a non-loop application extension"))
                else:
                    has_loop_extension = True
            elif label != 0xF9:
                findings.append(Finding("gif-metadata", location, "GIF contains comment, text, or unknown metadata"))
            next_offset = _skip_gif_sub_blocks(raw, offset)
            if next_offset is None:
                findings.append(Finding("binary-format", location, "GIF extension blocks are truncated"))
                break
            offset = next_offset
            continue
        findings.append(Finding("binary-format", location, f"GIF contains unknown block marker 0x{marker:02x}"))
        break

    if not has_trailer:
        findings.append(Finding("binary-format", location, "GIF trailer is missing"))
    if frame_count < 2:
        findings.append(Finding("binary-format", location, "GIF is not animated"))
    if not has_loop_extension:
        findings.append(Finding("binary-format", location, "GIF loop extension is missing"))
    return findings


def _pinned_binary_findings(location: str, candidate: str, raw: bytes) -> list[Finding]:
    """Accept an allowlisted opaque asset only as its pinned public bytes."""

    signatures = ALLOWED_BINARY_ASSETS[candidate]
    if not raw.startswith(signatures):
        return [Finding("binary-format", location, "allowlisted binary has an invalid signature")]
    if len(raw) > MAX_TEXT_BYTES:
        return [Finding("bounded-binary", location, f"binary exceeds {MAX_TEXT_BYTES} bytes")]
    expected = PINNED_BINARY_SHA256.get(candidate)
    if expected is None:
        return [Finding("binary-pin", location, "allowlisted binary has no pinned digest")]
    if hashlib.sha256(raw).hexdigest() != expected:
        return [Finding("binary-pin", location, "allowlisted binary does not match its pinned digest")]
    return []


def _content_findings(location: str, raw: bytes) -> list[Finding]:
    findings: list[Finding] = []
    if not _is_declared_text_path(location):
        candidate = location.rsplit(":", 1)[-1]
        signatures = ALLOWED_BINARY_ASSETS.get(candidate)
        if signatures is None:
            findings.append(Finding(
                "unsupported-binary",
                location,
                "opaque file type has no publication sanitizer",
            ))
        elif candidate.endswith(".gif"):
            return _gif_findings(location, raw)
        else:
            return _pinned_binary_findings(location, candidate, raw)
    if b"\0" in raw:
        if _is_declared_text_path(location):
            findings.append(Finding("text-format", location, "declared text file contains NUL bytes"))
        # Binary markers must not disable credential scanning.  Decode the
        # bounded byte sequence below as a conservative publication gate.
    if len(raw) > MAX_TEXT_BYTES:
        findings.append(Finding("bounded-text", location, f"file exceeds {MAX_TEXT_BYTES} bytes"))
        return findings
    text = raw.decode("utf-8", "replace")

    for number, line in enumerate(text.splitlines(), 1):
        where = f"{location}:{number}"
        numeric_addresses: set[ipaddress.IPv4Address | ipaddress.IPv6Address] = set()
        for hit in re.findall(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d.])", line):
            try:
                address = ipaddress.ip_address(hit)
            except ValueError:
                continue
            numeric_addresses.add(address)
        for match in IPV6_CANDIDATE.finditer(line):
            hit = match.group(1)
            if ":" not in hit:
                continue
            # Zone identifiers are local interface metadata and are never
            # publishable. Strip them only so ipaddress can validate the host.
            candidate = hit.split("%", 1)[0]
            try:
                address = ipaddress.ip_address(candidate)
            except ValueError:
                continue
            if isinstance(address, ipaddress.IPv6Address):
                numeric_addresses.add(address)
        for address in numeric_addresses:
            mapped_loopback = (
                isinstance(address, ipaddress.IPv6Address)
                and address.ipv4_mapped is not None
                and address.ipv4_mapped.is_loopback
            )
            if not (address.is_loopback or address.is_unspecified or mapped_loopback):
                findings.append(Finding(
                    "network-address",
                    where,
                    "contains a non-loopback numeric IP address",
                ))
        if ABSOLUTE_HOME.search(line):
            findings.append(Finding("absolute-home", where, "contains a user-specific absolute home path"))
        if any(pattern.search(line) for pattern in PRIVATE_IDENTIFIERS):
            findings.append(Finding("private-provenance", where, "contains a private provenance identifier"))
        if PRIVATE_WORK_ITEM.search(line):
            findings.append(Finding("private-provenance", where, "contains a private issue or pull-request identifier"))
        if PRIVATE_KEY.search(line) or KNOWN_TOKEN.search(line):
            findings.append(Finding("credential", where, "contains a credential-shaped value"))
        if INTERNAL_HOSTNAME.search(line) or INTERNAL_HOSTNAME_CONTEXT.search(line):
            findings.append(Finding(
                "network-address",
                where,
                "contains an internal hostname",
            ))
    # Scan the complete bounded text rather than individual lines so formatted
    # JSON/YAML cannot hide a value by placing it after a newline.
    for match in ASSIGNED_SECRET.finditer(text):
        key = match.group(1)
        value = match.group(2) or match.group(3)
        normalized_key = key.casefold().replace("-", "_")
        sensitive_key = (
            any(marker in normalized_key for marker in ("password", "token", "secret", "api_key", "apikey"))
        )
        if normalized_key in {"authorization", "bearer", "basic"}:
            parts = value.split(None, 1)
            if len(parts) != 2 or parts[0].casefold() not in {"basic", "bearer"}:
                continue
            value = parts[1]
            sensitive_key = True
        if not sensitive_key:
            continue
        same_as_key = value.casefold().replace("-", "_") == key.casefold().replace("-", "_")
        if not same_as_key and not SAFE_FIXTURE.fullmatch(value):
            number = text.count("\n", 0, match.start()) + 1
            findings.append(Finding(
                "credential",
                f"{location}:{number}",
                "contains an assigned secret-shaped value",
            ))
    for match in URL_USERINFO.finditer(text):
        value = match.group(1)
        if not SAFE_FIXTURE.fullmatch(value):
            number = text.count("\n", 0, match.start()) + 1
            findings.append(Finding(
                "credential",
                f"{location}:{number}",
                "contains credential-shaped URL userinfo",
            ))
    for pattern, message in (
        (AUTHORIZATION_CREDENTIAL, "contains an HTTP authorization credential"),
        (NETRC_PASSWORD, "contains a netrc password"),
    ):
        for match in pattern.finditer(text):
            value = match.group(1)
            if SAFE_FIXTURE.fullmatch(value):
                continue
            number = text.count("\n", 0, match.start()) + 1
            findings.append(Finding("credential", f"{location}:{number}", message))
    for match in JWT_CREDENTIAL.finditer(text):
        number = text.count("\n", 0, match.start()) + 1
        findings.append(Finding(
            "credential",
            f"{location}:{number}",
            "contains a standalone JWT-shaped credential",
        ))
    return findings


def check_forbidden_paths(root: Path) -> list[Finding]:
    findings: list[Finding] = []
    candidates = _candidate_paths(root)
    for path in candidates:
        if not path.exists() and not path.is_symlink():
            continue
        relative = path.relative_to(root)
        folded_parts = tuple(part.casefold() for part in relative.parts)
        normalized_parts = tuple(
            re.sub(r"[^a-z0-9]+", "_", part) for part in folded_parts
        )
        forbidden = any(
            "inventory" in part
            or "review_summary" in normalized
            or part.endswith(".bak")
            or part in {".env", ".netrc", ".npmrc", ".pypirc"}
            or part.startswith(".env.")
            for part, normalized in zip(folded_parts, normalized_parts)
        )
        if forbidden:
            findings.append(Finding("forbidden-path", relative.as_posix(), "publication-forbidden path"))
        if path.is_symlink():
            findings.append(Finding("symlink", relative.as_posix(), "symlinks are not exported"))
    return findings


def check_fresh_history(root: Path) -> list[Finding]:
    count = int(_run_git(root, "rev-list", "--count", "--all").decode().strip() or "0")
    roots = _run_git(root, "rev-list", "--max-parents=0", "--all").decode().splitlines()
    if count == 1 and len(roots) == 1:
        return []
    return [Finding("fresh-history", ".git", f"public snapshot must contain exactly one root commit; found {count} commits and {len(roots)} roots")]


def _is_claim_bounded_pages_artifact(root: Path) -> bool:
    """Recognize the exact, allowlisted static Pages publication shape."""

    files = {
        path.relative_to(root).as_posix()
        for path in _candidate_paths(root)
        if path.is_file() and not path.is_symlink()
    }
    if files != PAGES_ARTIFACT_FILES:
        return False
    for relative in sorted(PAGES_ARTIFACT_FILES):
        if not relative.endswith(".html"):
            continue
        text = (root / relative).read_text(encoding="utf-8")
        if any(marker not in text for marker in PAGES_BOUNDARY_MARKERS):
            return False
    return True


def check_claim_boundaries(root: Path) -> list[Finding]:
    path = root / "capabilities.yaml"
    if not path.is_file():
        if _is_claim_bounded_pages_artifact(root):
            return []
        raise RuntimeError(
            "capabilities.yaml is required unless the tree is the exact "
            "claim-bounded GitHub Pages artifact"
        )
    try:
        import yaml
    except ModuleNotFoundError as exc:
        raise RuntimeError("PyYAML is required for claim-boundary validation") from exc
    payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    findings = []
    for item in payload.get("evidence_items", []):
        if not item.get("does_not_prove"):
            findings.append(Finding("claim-boundary", "capabilities.yaml", f"evidence item {item.get('id', '<missing>')} has empty does_not_prove"))
    return findings


def run(
    root: Path = ROOT,
    *,
    include_history: bool = True,
    require_fresh_history: bool = True,
) -> list[Finding]:
    findings = check_forbidden_paths(root)
    for location, raw in _tree_files(root):
        findings.extend(_content_findings(location, raw))
    if include_history:
        if require_fresh_history:
            findings.extend(check_fresh_history(root))
        for location, raw in _history_blobs(root):
            findings.extend(_content_findings(location, raw))
        for location, raw in _history_messages(root):
            findings.extend(_content_findings(location, raw))
    findings.extend(check_claim_boundaries(root))
    unique = {(item.check, item.location, item.message): item for item in findings}
    return sorted(unique.values(), key=lambda item: (item.check, item.location, item.message))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=ROOT,
        help="repository tree to scan (defaults to the repository containing this script)",
    )
    parser.add_argument("--report", action="store_true", help="report findings without a non-zero exit (private workspace audit only)")
    parser.add_argument("--tree-only", action="store_true", help="scan the current tree without asserting fresh Git history")
    parser.add_argument(
        "--allow-rewritten-history",
        action="store_true",
        help="scan all reachable history without requiring a single fresh root commit",
    )
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    args = parser.parse_args()

    try:
        findings = run(
            args.root.resolve(),
            include_history=not args.tree_only,
            require_fresh_history=not args.allow_rewritten_history,
        )
    except Exception as exc:
        findings = [Finding("scanner-error", "tools/check_publication.py", str(exc))]

    if args.json:
        print(json.dumps([item.__dict__ for item in findings], indent=2, sort_keys=True))
    else:
        if findings:
            print(f"publication scan found {len(findings)} problem(s):")
            for item in findings:
                print(f"  - {item.render()}")
        else:
            if args.tree_only:
                scope = "current tree and claim boundaries"
            elif args.allow_rewritten_history:
                scope = "tree, claim boundaries, and rewritten Git history"
            else:
                scope = "tree, claim boundaries, and fresh Git history"
            print(f"publication scan passed ({scope})")
    return 0 if not findings or args.report else 1


if __name__ == "__main__":
    raise SystemExit(main())
