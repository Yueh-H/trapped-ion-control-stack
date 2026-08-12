#!/usr/bin/env python3
"""Validate the allowlisted, recruiter-facing GitHub Pages artifact."""

from __future__ import annotations

import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "site"
EXPECTED_FILES = {
    ".nojekyll",
    "VERSION",
    "architecture.html",
    "fullstack.html",
    "index.html",
    "portfolio.html",
    "scaleup.html",
    "scope.html",
    "verification.html",
}
EXPECTED_PAGES = {
    "portfolio.html",
    "scope.html",
    "architecture.html",
    "verification.html",
    "fullstack.html",
    "scaleup.html",
}
PRIVATE_REPO_NAME = "trapped-ion-" + "systems-engineering"
LOCAL_FILE_SCHEME = "file" + "://"
PRIVATE_ADDRESS_PREFIX = "10" + ".42."
ABSOLUTE_HOME = re.compile(r"/" + r"(?:Users|home)/[^/\s]+/")
COMMIT_LINK = re.compile(r"/blob/[0-9a-f]{40}/", re.IGNORECASE)


class DocumentAudit(HTMLParser):
    """Collect document structure and navigable references."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: dict[str, int] = {}
        self.references: list[tuple[str, str]] = []

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        self.tags[tag] = self.tags.get(tag, 0) + 1
        values = dict(attrs)
        for attribute in ("href", "src"):
            value = values.get(attribute)
            if value:
                self.references.append((attribute, value))


def fail(message: str) -> None:
    raise AssertionError(message)


def resolve_local_reference(page: Path, reference: str) -> None:
    parsed = urlsplit(reference)
    if parsed.scheme in {"https", "mailto"}:
        return
    if parsed.scheme or parsed.netloc:
        fail(f"{page.name}: unsupported URL scheme in {reference!r}")
    if not parsed.path:
        return
    relative = Path(unquote(parsed.path))
    if relative.is_absolute():
        fail(f"{page.name}: absolute local reference {reference!r}")
    target = (page.parent / relative).resolve()
    try:
        target.relative_to(SITE.resolve())
    except ValueError:
        fail(f"{page.name}: reference escapes site root: {reference!r}")
    if not target.is_file():
        fail(f"{page.name}: missing local target {reference!r}")


def audit_page(page: Path) -> None:
    text = page.read_text(encoding="utf-8")
    lowered = text.lower()
    forbidden = {
        PRIVATE_REPO_NAME: "private repository name",
        LOCAL_FILE_SCHEME: "local file URL",
        PRIVATE_ADDRESS_PREFIX: "private infrastructure address",
        "companies/": "local-only company selector",
        "company_profiles": "local-only company registry",
        "research_notes": "local research notes",
    }
    for needle, label in forbidden.items():
        if needle.lower() in lowered:
            fail(f"{page.name}: contains {label}")
    if ABSOLUTE_HOME.search(text):
        fail(f"{page.name}: contains a machine-specific absolute path")
    if COMMIT_LINK.search(text):
        fail(f"{page.name}: contains a private commit deep link")
    if "<img" in lowered or "og:image" in lowered:
        fail(f"{page.name}: contains a non-allowlisted image reference")

    parser = DocumentAudit()
    parser.feed(text)
    parser.close()
    for required in ("title", "header", "nav", "main", "footer"):
        if parser.tags.get(required, 0) < 1:
            fail(f"{page.name}: missing <{required}>")
    for _attribute, reference in parser.references:
        resolve_local_reference(page, reference)

    linked_pages = {
        unquote(urlsplit(reference).path)
        for attribute, reference in parser.references
        if attribute == "href" and unquote(urlsplit(reference).path).endswith(".html")
    }
    missing_navigation = EXPECTED_PAGES - linked_pages - {page.name}
    if missing_navigation:
        fail(f"{page.name}: navigation misses {sorted(missing_navigation)}")


def main() -> int:
    actual_files = {
        path.relative_to(SITE).as_posix()
        for path in SITE.rglob("*")
        if path.is_file()
    }
    if actual_files != EXPECTED_FILES:
        fail(
            "site allowlist mismatch: "
            f"missing={sorted(EXPECTED_FILES - actual_files)}, "
            f"unexpected={sorted(actual_files - EXPECTED_FILES)}"
        )
    if (SITE / "VERSION").read_text(encoding="utf-8").strip() != "v3.1.1":
        fail("site/VERSION is not v3.1.1")
    if (SITE / "index.html").read_bytes() != (SITE / "portfolio.html").read_bytes():
        fail("index.html must be the byte-identical public portfolio entry")

    scaleup = (SITE / "scaleup.html").read_text(encoding="utf-8")
    required_scaleup_contracts = {
        "Scale-up is a coordination problem before it is a qubit-count problem.",
        "Single control region",
        "Multi-zone processor",
        "Multiple controllers",
        "Photonic modules",
        "Global intent, local determinism",
        "Topology &amp; ownership",
        "Scheduling &amp; contention",
        "Timing &amp; synchronization",
        "Calibration coupling",
        "Failure &amp; observability",
        "One shuttle request, two defensible terminal states.",
        "TERMINAL · READY_IN_ZONE_B · NEXT_GATE_ADMITTED",
        "TERMINAL · HANDOFF_REJECTED · DOWNSTREAM_BLOCKED",
        "this is a software coordination contract for a future transport backend.",
        "The complexity bars are a qualitative design model, not a performance benchmark.",
    }
    missing_scaleup_contracts = required_scaleup_contracts - {item for item in required_scaleup_contracts if item in scaleup}
    if missing_scaleup_contracts:
        fail(f"scaleup.html misses coordination contracts: {sorted(missing_scaleup_contracts)}")
    if "Thousands of registered qubits—through sharded control, not one giant shot." in scaleup:
        fail("scaleup.html still leads with the retired qubit-count narrative")

    for page in sorted(SITE.glob("*.html")):
        audit_page(page)
    print(f"portfolio site checks passed: {len(list(SITE.glob('*.html')))} HTML pages")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as exc:
        print(f"portfolio site check failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
