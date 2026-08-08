import json

import pytest

from tisl.contracts import AdapterCapability, ClaimLevel
from tisl.contracts.plugin import (
    MAX_PLUGIN_SUMMARY_CHARS,
    MAX_PLUGIN_PARAMETERS,
    PLUGIN_DESCRIPTOR_SCHEMA,
    PluginContractError,
    PluginDescriptor,
)


def _descriptor(**overrides):
    values = {
        "plugin_id": "typed_demo",
        "capability": AdapterCapability(
            adapter="typed_demo",
            max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
            synthetic=True,
        ),
        "make": lambda: object(),
        "implementation_version": "1.4.0",
        "config_schema": {
            "parameters": [
                {
                    "name": "shots_per_batch",
                    "kind": "int",
                    "required": True,
                    "minimum": 1,
                    "maximum": 10_000,
                },
                {
                    "name": "endpoint",
                    "kind": "string",
                    "required": False,
                    "default": "local",
                    "max_length": 32,
                },
            ],
            "additional_properties": False,
        },
        "limits": {"max_concurrent_runs": 2},
    }
    values.update(overrides)
    return PluginDescriptor(**values)


def test_plugin_descriptor_catalog_is_versioned_json_data_without_factory():
    descriptor = _descriptor()

    payload = descriptor.to_catalog_dict()

    assert payload["schema_version"] == PLUGIN_DESCRIPTOR_SCHEMA
    assert payload["contract_version"] == "v1"
    assert payload["config_schema"]["parameters"][0]["name"] == "shots_per_batch"
    assert payload["capabilities"]["synthetic"] is True
    assert payload["limits"] == {"max_concurrent_runs": 2}
    assert "make" not in payload
    json.dumps(payload, allow_nan=False)


def test_plugin_descriptor_bounds_catalog_summary_size():
    with pytest.raises(PluginContractError, match="at most"):
        _descriptor(summary="x" * (MAX_PLUGIN_SUMMARY_CHARS + 1))


@pytest.mark.parametrize("plugin_id", ["插件", "x" * 129, "-leading"])
def test_catalog_rejects_plugin_ids_the_runtime_cannot_execute(plugin_id):
    with pytest.raises(PluginContractError, match="1-128 ASCII"):
        _descriptor(
            plugin_id=plugin_id,
            capability=AdapterCapability(
                adapter="typed_demo",
                max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
            ),
        )


def test_plugin_configuration_validation_is_pure_typed_and_applies_defaults():
    descriptor = _descriptor()

    supplied = {"shots_per_batch": 250}
    validated = descriptor.validate_configuration(supplied)

    assert validated == {"shots_per_batch": 250, "endpoint": "local"}
    assert supplied == {"shots_per_batch": 250}


@pytest.mark.parametrize("values, message", [
    ({}, "missing required field"),
    ({"shots_per_batch": 0}, "must be >= 1"),
    ({"shots_per_batch": 10, "surprise": True}, "unknown fields"),
    ({"shots_per_batch": True}, "must be int"),
])
def test_plugin_configuration_rejects_malformed_values(values, message):
    with pytest.raises(PluginContractError, match=message):
        _descriptor().validate_configuration(values)


def test_plugin_descriptor_rejects_unbounded_or_non_json_metadata():
    too_many = [
        {"name": f"parameter_{index}", "kind": "int", "required": False}
        for index in range(MAX_PLUGIN_PARAMETERS + 1)
    ]
    with pytest.raises(PluginContractError, match="exceeds"):
        _descriptor(config_schema={"parameters": too_many})
    with pytest.raises(PluginContractError, match="non-JSON"):
        _descriptor(limits={"unsafe": object()})
    with pytest.raises(PluginContractError, match="unknown fields"):
        _descriptor(limits={"documented_but_not_enforced": 10})
    with pytest.raises(PluginContractError, match="positive integer"):
        _descriptor(limits={"max_points_per_run": 0})
    with pytest.raises(PluginContractError, match="default must align to step"):
        _descriptor(config_schema={
            "parameters": [{
                "name": "batch", "kind": "int", "default": 3,
                "minimum": 0, "step": 2,
            }],
            "additional_properties": False,
        })


def test_every_published_per_run_limit_is_enforced():
    descriptor = _descriptor(limits={
        "max_points_per_run": 10,
        "max_total_shots_per_run": 100,
        "max_qubits": 2,
        "max_dense_result_cells_per_run": 40,
        "max_photon_histogram_cells_per_run": 1_000,
    })

    descriptor.validate_work(
        points=10,
        total_shots=100,
        qubits=2,
        dense_result_cells=40,
        photon_histogram_cells=1_000,
    )
    with pytest.raises(PluginContractError, match="max_qubits exceeded"):
        descriptor.validate_work(
            points=10,
            total_shots=100,
            qubits=3,
            dense_result_cells=40,
            photon_histogram_cells=1_000,
        )
