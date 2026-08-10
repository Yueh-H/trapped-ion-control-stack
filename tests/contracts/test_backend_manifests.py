from __future__ import annotations

import ipaddress
import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from tisl.contracts import CONTROL_PROGRAM_KINDS


ROOT = Path(__file__).resolve().parents[2]
MANIFESTS = ROOT / "examples" / "backend_manifests"
REQUIRED_TOP_LEVEL = {
    "schema",
    "manifest_id",
    "backend_family",
    "example_only",
    "program_binding",
    "sweep_binding",
    "server_owned_connection",
    "device_map",
    "result_mapping",
    "execution_control",
    "claim_ceiling",
    "verification",
}


def _strict_object(pairs):
    value = {}
    for key, child in pairs:
        if key in value:
            raise ValueError(f"duplicate key {key!r}")
        value[key] = child
    return value


def _load(path: Path) -> dict:
    value = json.loads(
        path.read_text(encoding="utf-8"),
        object_pairs_hook=_strict_object,
        parse_constant=lambda constant: (_ for _ in ()).throw(
            ValueError(f"non-finite constant {constant}")
        ),
    )
    assert type(value) is dict
    return value


@pytest.mark.parametrize("path", sorted(MANIFESTS.glob("*.json")))
def test_backend_manifest_has_complete_safe_onboarding_inventory(path: Path) -> None:
    manifest = _load(path)

    assert set(manifest) == REQUIRED_TOP_LEVEL
    assert manifest["schema"] == "tisl.backend-onboarding-manifest/v1"
    assert manifest["manifest_id"].startswith("synthetic-")
    assert manifest["backend_family"] == path.stem
    assert manifest["example_only"] is True

    program = manifest["program_binding"]
    accepted = program["accepted_control_program_kinds"]
    assert type(accepted) is list and accepted
    assert len(accepted) == len(set(accepted))
    assert set(accepted) <= CONTROL_PROGRAM_KINDS
    assert program["program_allowlist_required"] is True
    assert program["request_supplied_executable_allowed"] is False

    sweep = manifest["sweep_binding"]
    assert type(sweep["minimum_dimensions"]) is int
    assert sweep["minimum_dimensions"] >= 0
    assert sweep["maximum_dimensions"] is None or (
        type(sweep["maximum_dimensions"]) is int
        and sweep["maximum_dimensions"] >= sweep["minimum_dimensions"]
    )
    assert type(sweep["supports_explicit_axes"]) is bool
    assert sweep["unknown_address_policy"] == "reject_before_first_point"
    assert sweep["bindings"]
    assert all(
        {"tisl_address", "backend_parameter_reference", "unit", "minimum", "maximum"}
        <= set(binding)
        for binding in sweep["bindings"]
    )

    connection = manifest["server_owned_connection"]
    assert connection["ownership"] == "server_or_gateway_operator"
    assert connection["endpoint_source"] == "server_configuration"
    assert connection["credential_source"] == "server_secret_store"
    assert connection["credential_value"] is None
    assert connection["request_override_allowed"] is False
    endpoint = urlsplit(connection["endpoint_example"])
    assert endpoint.scheme == "http"
    assert endpoint.hostname is not None
    assert ipaddress.ip_address(endpoint.hostname).is_loopback

    assert manifest["device_map"]["request_override_allowed"] is False
    assert manifest["device_map"]["resources"]
    assert manifest["result_mapping"]["normalized_stream_schema"] == "tisl.control-event/v1"
    assert manifest["result_mapping"]["mappings"]
    assert manifest["execution_control"]["timeout_owner"] == "server"
    assert manifest["execution_control"]["cancel"]["required"] is True
    assert manifest["execution_control"]["safe_state"]["required_for_physical_use"] is True

    claims = manifest["claim_ceiling"]
    assert claims["vendor_runtime"] == "planned_only"
    assert claims["physical_device"] == "planned_only"
    assert manifest["verification"]["repository_verified"]
    assert manifest["verification"]["requires_vendor_runtime_verification"]


def test_manifest_set_covers_every_documented_backend_family() -> None:
    assert {path.stem for path in MANIFESTS.glob("*.json")} == {
        "artiq",
        "awg",
        "custom",
        "qblox",
        "qm",
    }
