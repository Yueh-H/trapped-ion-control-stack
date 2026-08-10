from __future__ import annotations

from dataclasses import dataclass

import pytest

from tisl import registry
from tisl.registry import AdapterDescriptor, RegistryError
from tisl.contracts import (
    AdapterCapability,
    ClaimLevel,
    LivePoint,
    PLUGIN_PARAMETERS_KEY,
    PluginContractError,
    PluginDescriptor,
    RunConfig,
    RunId,
    ScanAxis,
)
from tisl.service.runs import RunCapacityError, RunManager


class _DemoAdapter:
    name = "typed_runtime"
    capability = AdapterCapability(
        adapter=name,
        max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
        synthetic=True,
    )

    def execute(self, cfg: RunConfig, run_id: RunId, sink) -> None:
        for index, x in enumerate(cfg.axes[0].values()):
            if not sink(LivePoint(
                run_id=run_id,
                index=index,
                x=x,
                y=0.5,
                shots=cfg.shots,
            )):
                return


@dataclass
class _Distribution:
    name: str = "typed-runtime-package"
    version: str = "2.1.0"


class _EntryPoint:
    name = "typed_runtime"
    value = "typed_runtime_plugin:DESCRIPTOR"
    dist = _Distribution()

    def __init__(self, descriptor: object = None, error: Exception | None = None):
        self._descriptor = descriptor
        self._error = error

    def load(self):
        if self._error is not None:
            raise self._error
        return self._descriptor


def _descriptor() -> PluginDescriptor:
    return PluginDescriptor(
        plugin_id="typed_runtime",
        capability=_DemoAdapter.capability,
        make=_DemoAdapter,
        implementation_version="2.1.0",
        config_schema={
            "parameters": [{
                "name": "batch_size",
                "kind": "int",
                "default": 4,
                "minimum": 2,
                "maximum": 10,
                "step": 2,
            }],
            "additional_properties": False,
        },
        limits={
            "max_points_per_run": 2,
            "max_concurrent_runs": 1,
        },
    )


@pytest.fixture()
def installed_plugin(monkeypatch):
    monkeypatch.setattr(
        registry, "_external_entry_points", lambda: (_EntryPoint(_descriptor()),)
    )
    registry.all_descriptors(refresh=True)
    yield
    monkeypatch.undo()
    registry.all_descriptors(refresh=True)


def _config(*, points: int = 2, plugin_parameters: object = None) -> RunConfig:
    extras = {}
    if plugin_parameters is not None:
        extras[PLUGIN_PARAMETERS_KEY] = plugin_parameters
    return RunConfig(
        profile_id="reference",
        adapter="typed_runtime",
        axes=(ScanAxis("rabi", "duration", 0.0, float(points - 1), points),),
        shots=5,
        qubits=(0,),
        analysis="linear",
        extras=extras,
    )


def test_wrapper_resolver_still_gets_typed_defaults_and_stable_identity(installed_plugin):
    manager = RunManager(adapter_resolver=lambda plugin_id: registry.get(plugin_id))

    canonical, _analyzer = manager.prepare_run_config(_config())

    assert canonical.extras[PLUGIN_PARAMETERS_KEY] == {"batch_size": 4}
    identity = manager.plugin_identity("typed_runtime")
    assert identity is not None
    assert identity["descriptor"]["implementation_version"] == "2.1.0"
    assert len(identity["sha256"]) == 64


def test_injected_descriptor_identity_does_not_claim_registered_source(installed_plugin):
    injected = _descriptor()
    manager = RunManager(plugin_descriptor_resolver=lambda _plugin_id: injected)

    identity = manager.plugin_identity("typed_runtime")

    assert identity is not None
    assert identity["source"] == {"type": "injected_descriptor"}


def test_runtime_evidence_binds_installed_plugin_version_and_source_identity(
    installed_plugin,
):
    manager = RunManager(source_commit="plugin-runtime-test")
    identity = manager.plugin_identity("typed_runtime")

    handle = manager.submit(
        _config(), now="20260808-000001", blocking=True,
    )

    assert identity is not None
    assert handle.result is not None
    assert handle.result.evidence.lane.implementation_version == "2.1.0"
    assert handle.result.evidence.lane.identity_sha256 == identity["sha256"]


def test_legacy_descriptor_summary_is_bounded_too():
    with pytest.raises(RegistryError, match="at most"):
        AdapterDescriptor(
            backend_id="legacy_bounded",
            capability=AdapterCapability(
                adapter="legacy_bounded",
                max_claim_level=ClaimLevel.UNIT_TESTED,
                synthetic=True,
            ),
            make=lambda: object(),
            summary="x" * 2_049,
        )


def test_server_enforces_plugin_types_steps_work_and_concurrency(installed_plugin):
    manager = RunManager(adapter_resolver=lambda plugin_id: registry.get(plugin_id))
    with pytest.raises(PluginContractError, match="align to step"):
        manager.prepare_run_config(_config(plugin_parameters={"batch_size": 3}))
    with pytest.raises(RunCapacityError, match="max_points_per_run exceeded"):
        manager.prepare_run_config(_config(points=3))

    canonical, _analyzer = manager.prepare_run_config(_config())
    first = manager._reserve_admission(canonical)
    try:
        with pytest.raises(RunCapacityError, match="concurrent-run capacity"):
            manager._reserve_admission(canonical)
    finally:
        manager._release_admission(first)


def test_zero_parameter_lane_rejects_undeclared_plugin_parameters():
    cfg = RunConfig(
        profile_id="reference",
        adapter="sim",
        axes=(ScanAxis("rabi", "duration", 0.0, 0.0, 1),),
        extras={PLUGIN_PARAMETERS_KEY: {"legacy": 1}},
    )
    with pytest.raises(PluginContractError, match="unknown fields"):
        registry.canonicalize_run_config(cfg)


def test_registry_discovery_failure_is_not_swallowed_by_wrapper_resolver(monkeypatch):
    monkeypatch.setattr(
        registry,
        "_external_entry_points",
        lambda: (_EntryPoint(error=ImportError("broken plugin")),),
    )
    try:
        registry._SNAPSHOT = None
        manager = RunManager(adapter_resolver=lambda plugin_id: registry.get(plugin_id))
        with pytest.raises(registry.RegistryError, match="failed to load"):
            manager.prepare_run_config(_config())
    finally:
        monkeypatch.undo()
        registry.all_descriptors(refresh=True)
