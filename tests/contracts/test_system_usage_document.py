"""Keep the human usage/hardware/requirements entry point tied to repo SSOT."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tisl import registry

yaml = pytest.importorskip(
    "yaml",
    reason="pyyaml is a declared dev dependency: pip install -e '.[dev]'",
)

ROOT = Path(__file__).resolve().parents[2]
DOCUMENT = ROOT / "docs" / "SYSTEM_USAGE_AND_REQUIREMENTS.md"


@pytest.fixture(scope="module")
def document() -> str:
    return DOCUMENT.read_text(encoding="utf-8")


def test_document_states_the_current_physical_claim_ceiling(document: str) -> None:
    capabilities = yaml.safe_load((ROOT / "capabilities.yaml").read_text(encoding="utf-8"))

    assert "0 台已接入、0 台 onsite verified" in document
    assert "`physical_ion_verified = 0`" in document
    assert capabilities["meta"]["global_facts"]["physical_ion_verified_count"] == 0


def test_document_names_every_bundled_execution_lane(document: str) -> None:
    bundled = {
        adapter_id
        for adapter_id in registry.backend_ids()
        if registry.plugin_identity(adapter_id)["source"]["type"] == "bundled_module"
    }

    assert bundled
    for adapter_id in bundled:
        assert f"`{adapter_id}`" in document


def test_document_names_every_reference_device(document: str) -> None:
    database = json.loads(
        (ROOT / "src" / "tisl" / "device_db" / "magic-reference.json").read_text(encoding="utf-8")
    )

    for device in database["devices"]:
        assert f"`{device['name']}`" in document


def test_document_reflects_every_quality_attribute_status(document: str) -> None:
    quality = yaml.safe_load((ROOT / "quality_attributes.yaml").read_text(encoding="utf-8"))

    for attribute in quality["quality_attributes"]:
        status = (
            "shipped/current"
            if attribute["implementation_status"] == "shipped"
            and attribute["automated_test_status"] == "current"
            else "planned"
        )
        row = f"| `{attribute['id']}` | {attribute['name']} | `{status}` |"
        assert row in document


def test_document_routes_detailed_requirements_back_to_ssot(document: str) -> None:
    assert "`capabilities.yaml`" in document
    assert "[CAPABILITY_MAP.html](CAPABILITY_MAP.html)" in document
    assert "`quality_attributes.yaml`" in document
    assert "[QUALITY_ATTRIBUTES.md](QUALITY_ATTRIBUTES.md)" in document
