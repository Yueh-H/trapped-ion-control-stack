"""Small conformance kit for external execution-adapter packages."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Any

from .contracts import (
    PLUGIN_PARAMETERS_KEY,
    PluginDescriptor,
    RunConfig,
    TerminalState,
    sha256_of,
)
from .core import ExecutionAdapter, Pipeline, RetryPolicy

PLUGIN_CONFORMANCE_SCHEMA = "tisl.plugin-conformance/v1"


@dataclass(frozen=True, slots=True)
class PluginConformanceReport:
    plugin_id: str
    descriptor_sha256: str
    catalog_json_safe: bool
    factory_contract_valid: bool
    synthetic_smoke_completed: bool
    completed_points: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": PLUGIN_CONFORMANCE_SCHEMA,
            "plugin_id": self.plugin_id,
            "descriptor_sha256": self.descriptor_sha256,
            "catalog_json_safe": self.catalog_json_safe,
            "factory_contract_valid": self.factory_contract_valid,
            "synthetic_smoke_completed": self.synthetic_smoke_completed,
            "completed_points": self.completed_points,
        }


def inspect_plugin(descriptor: PluginDescriptor) -> dict[str, Any]:
    """Validate one descriptor without constructing its adapter factory."""

    if not isinstance(descriptor, PluginDescriptor):
        raise TypeError("descriptor must be a PluginDescriptor")
    catalog = descriptor.to_catalog_dict()
    encoded = json.dumps(
        catalog,
        allow_nan=False,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    decoded = json.loads(encoded)
    if "make" in decoded:
        raise AssertionError("plugin catalog must never expose its factory")
    return decoded


def exercise_synthetic_plugin(
    descriptor: PluginDescriptor,
    cfg: RunConfig,
) -> PluginConformanceReport:
    """Run a bounded end-to-end smoke check through the real Pipeline.

    This helper intentionally accepts only synthetic, non-approval plugins. A
    physical adapter requires deployment-specific readiness, safety documents,
    independent approval, and hardware acceptance; a generic test kit must not
    pretend to provide those things.
    """

    catalog = inspect_plugin(descriptor)
    if not descriptor.capability.synthetic:
        raise ValueError("generic conformance smoke is synthetic-only")
    if descriptor.capability.requires_human_approval:
        raise ValueError("approval-gated plugins need deployment conformance")
    if cfg.adapter != descriptor.plugin_id:
        raise ValueError("config adapter must match descriptor plugin_id")

    parameters = descriptor.validate_configuration(
        cfg.extras.get(PLUGIN_PARAMETERS_KEY, {})
    )
    extras = dict(cfg.extras)
    if descriptor.config_schema.get("parameters"):
        extras[PLUGIN_PARAMETERS_KEY] = parameters
    canonical = replace(cfg, extras=extras)
    points, total_shots = canonical.total_points, canonical.total_points * canonical.shots
    descriptor.validate_work(
        points=points,
        total_shots=total_shots,
        qubits=len(canonical.qubits),
        dense_result_cells=points * (1 << len(canonical.qubits)),
        photon_histogram_cells=points * len(canonical.qubits) * 64,
    )

    adapter = descriptor.make()
    if not isinstance(adapter, ExecutionAdapter):
        raise TypeError("plugin factory must return an ExecutionAdapter")
    if adapter.name != descriptor.plugin_id or adapter.capability != descriptor.capability:
        raise AssertionError("factory adapter identity/capability differs from descriptor")

    descriptor_sha256 = sha256_of(catalog)
    result = Pipeline(
        adapter,
        now=lambda: "20260808-000000",
        analyzer=lambda _xs, _ys: {"r_squared": 1.0},
        analysis_version="conformance-v1",
        source_commit="plugin-conformance",
        adapter_implementation=descriptor.implementation_version,
        retry=RetryPolicy(max_attempts=1),
        max_count_bins_per_point=1 << len(canonical.qubits),
        max_photon_histogram_bins_per_qubit=64,
    ).run(canonical)
    completed = result.terminal_state is TerminalState.COMPLETED
    if not completed or result.completed_points != canonical.total_points:
        raise AssertionError(
            f"synthetic plugin smoke did not complete all points: "
            f"state={result.terminal_state.value}, "
            f"points={result.completed_points}/{canonical.total_points}"
        )
    return PluginConformanceReport(
        plugin_id=descriptor.plugin_id,
        descriptor_sha256=descriptor_sha256,
        catalog_json_safe=True,
        factory_contract_valid=True,
        synthetic_smoke_completed=True,
        completed_points=result.completed_points,
    )


__all__ = [
    "PLUGIN_CONFORMANCE_SCHEMA",
    "PluginConformanceReport",
    "exercise_synthetic_plugin",
    "inspect_plugin",
]
