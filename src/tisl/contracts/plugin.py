"""Versioned, JSON-safe contract for externally distributed execution adapters.

The factory is deliberately kept out of :meth:`PluginDescriptor.to_catalog_dict`.
Clients can therefore build configuration forms from the catalog without importing
or constructing plugin code.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any, Callable

from .capability import AdapterCapability, valid_adapter_id
from .device_api import (
    DeviceContractError,
    DeviceParameterSpec,
    JsonValue,
    ValueKind,
    json_safe,
)
from .http import API_PREFIX


PLUGIN_CONTRACT_VERSION = "v1"
PLUGIN_DESCRIPTOR_SCHEMA = "tisl.plugin-descriptor/v1"
PLUGIN_CATALOG_SCHEMA = "tisl.plugin-catalog/v1"
EXECUTION_ADAPTER_PLUGIN_KIND = "execution_adapter"
EXECUTION_ADAPTER_ENTRY_POINT_GROUP = "tisl.execution_adapters"
PLUGIN_CATALOG_RESOURCE = "/plugins"
PLUGIN_CATALOG_PATH = f"{API_PREFIX}{PLUGIN_CATALOG_RESOURCE}"

MAX_PLUGIN_PARAMETERS = 128
MAX_PLUGIN_CONFIG_BYTES = 65_536
MAX_PLUGIN_SUMMARY_CHARS = 2_048
PLUGIN_PARAMETERS_KEY = "plugin_parameters"

# These names are intentionally closed.  Publishing arbitrary ``limits`` metadata
# would look useful in the catalog while allowing the runtime and the UI to drift
# away from claims that are never enforced.
PLUGIN_LIMIT_FIELDS = frozenset({
    "max_points_per_run",
    "max_total_shots_per_run",
    "max_qubits",
    "max_dense_result_cells_per_run",
    "max_photon_histogram_cells_per_run",
    "max_concurrent_runs",
})


class PluginContractError(ValueError):
    """A plugin declaration or submitted configuration is malformed."""


def _safe_object(value: Any, *, path: str) -> dict[str, JsonValue]:
    try:
        safe = json_safe(value, path=path)
    except DeviceContractError as exc:
        raise PluginContractError(str(exc)) from exc
    if not isinstance(safe, dict):
        raise PluginContractError(f"{path} must be a JSON object")
    encoded = json.dumps(safe, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_PLUGIN_CONFIG_BYTES:
        raise PluginContractError(f"{path} exceeds {MAX_PLUGIN_CONFIG_BYTES} encoded bytes")
    return safe


def _validate_step_alignment(
    raw: dict[str, JsonValue], value: JsonValue, *, path: str
) -> None:
    step = raw.get("step")
    if step is None:
        return
    assert isinstance(step, (int, float)) and not isinstance(step, bool)
    assert isinstance(value, (int, float)) and not isinstance(value, bool)
    origin = raw.get("minimum", 0)
    assert isinstance(origin, (int, float)) and not isinstance(origin, bool)
    steps = (float(value) - float(origin)) / float(step)
    if not math.isclose(steps, round(steps), rel_tol=1e-9, abs_tol=1e-9):
        raise PluginContractError(
            f"{path} must align to step {step} from {origin}"
        )


def _parameter_specs(
    config_schema: dict[str, JsonValue],
) -> tuple[tuple[dict[str, JsonValue], DeviceParameterSpec], ...]:
    unknown_schema_fields = sorted(set(config_schema) - {"parameters", "additional_properties"})
    if unknown_schema_fields:
        raise PluginContractError(
            f"config_schema has unknown fields {unknown_schema_fields}"
        )
    parameters = config_schema.get("parameters", [])
    if not isinstance(parameters, list):
        raise PluginContractError("config_schema.parameters must be a JSON array")
    if len(parameters) > MAX_PLUGIN_PARAMETERS:
        raise PluginContractError(
            f"config_schema.parameters exceeds {MAX_PLUGIN_PARAMETERS} entries"
        )
    additional = config_schema.get("additional_properties", False)
    if type(additional) is not bool:
        raise PluginContractError("config_schema.additional_properties must be bool")
    if additional:
        raise PluginContractError(
            "config_schema.additional_properties must be false; every runtime "
            "input requires an explicit typed declaration"
        )

    allowed_fields = {
        "name", "kind", "required", "default", "label", "description", "unit",
        "minimum", "maximum", "step", "schema", "max_length",
    }
    found: list[tuple[dict[str, JsonValue], DeviceParameterSpec]] = []
    names: set[str] = set()
    for index, raw in enumerate(parameters):
        path = f"config_schema.parameters[{index}]"
        if not isinstance(raw, dict):
            raise PluginContractError(f"{path} must be a JSON object")
        unknown = sorted(set(raw) - allowed_fields)
        if unknown:
            raise PluginContractError(f"{path} has unknown fields {unknown}")
        name = raw.get("name")
        if not isinstance(name, str) or not name.isidentifier():
            raise PluginContractError(f"{path}.name must be a valid identifier")
        if name in names:
            raise PluginContractError(f"config_schema has duplicate parameter {name!r}")
        names.add(name)
        kind_value = raw.get("kind")
        try:
            kind = ValueKind(kind_value)
        except (TypeError, ValueError) as exc:
            raise PluginContractError(
                f"{path}.kind must be one of {[item.value for item in ValueKind]}"
            ) from exc
        required = raw.get("required", False)
        if type(required) is not bool:
            raise PluginContractError(f"{path}.required must be bool")
        for text_field in ("label", "description", "unit"):
            if text_field in raw and not isinstance(raw[text_field], str):
                raise PluginContractError(f"{path}.{text_field} must be a string")
        step = raw.get("step")
        if step is not None:
            if kind not in (ValueKind.INT, ValueKind.FLOAT):
                raise PluginContractError(f"{path}.step requires numeric kind")
            if isinstance(step, bool) or not isinstance(step, (int, float)):
                raise PluginContractError(f"{path}.step must be a positive finite number")
            if not math.isfinite(float(step)) or float(step) <= 0:
                raise PluginContractError(f"{path}.step must be a positive finite number")
            if kind is ValueKind.INT and type(step) is not int:
                raise PluginContractError(f"{path}.step must be an integer for int kind")
        max_length = raw.get("max_length")
        if max_length is not None and (
            kind is not ValueKind.STRING
            or type(max_length) is not int
            or max_length < 0
        ):
            raise PluginContractError(
                f"{path}.max_length must be a non-negative integer for string kind"
            )
        for bound_name in ("minimum", "maximum"):
            bound = raw.get(bound_name)
            if bound is not None and (
                isinstance(bound, bool)
                or not isinstance(bound, (int, float))
                or not math.isfinite(float(bound))
            ):
                raise PluginContractError(
                    f"{path}.{bound_name} must be a finite number"
                )
        try:
            spec = DeviceParameterSpec(
                name=name,
                kind=kind,
                required=required,
                unit=str(raw.get("unit", "")),
                minimum=raw.get("minimum"),  # type: ignore[arg-type]
                maximum=raw.get("maximum"),  # type: ignore[arg-type]
                schema=raw.get("schema"),  # type: ignore[arg-type]
            )
            if "default" in raw:
                default = spec.validate(raw["default"], path=f"{path}.default")
                _validate_step_alignment(raw, default, path=f"{path}.default")
                if max_length is not None and len(str(default)) > max_length:
                    raise PluginContractError(
                        f"{path}.default exceeds max_length {max_length}"
                    )
        except DeviceContractError as exc:
            raise PluginContractError(str(exc)) from exc
        found.append((raw, spec))
    return tuple(found)


def _validated_limits(value: Any) -> dict[str, JsonValue]:
    limits = _safe_object(value, path="limits")
    unknown = sorted(set(limits) - PLUGIN_LIMIT_FIELDS)
    if unknown:
        raise PluginContractError(f"limits has unknown fields {unknown}")
    for name, raw in limits.items():
        if type(raw) is not int or raw <= 0:
            raise PluginContractError(f"limits.{name} must be a positive integer")
    return limits


@dataclass(frozen=True, slots=True)
class PluginDescriptor:
    """One execution-adapter plugin contract.

    ``config_schema.parameters`` is directly consumable by the desktop
    ``SchemaParameterForm``.  The same declarations drive host-side validation,
    so form metadata and admission cannot silently drift apart.
    """

    plugin_id: str
    capability: AdapterCapability
    make: Callable[..., Any]
    implementation_version: str
    summary: str = ""
    config_schema: dict[str, JsonValue] = field(
        default_factory=lambda: {"parameters": [], "additional_properties": False}
    )
    limits: dict[str, JsonValue] = field(default_factory=dict)
    plugin_kind: str = EXECUTION_ADAPTER_PLUGIN_KIND
    schema_version: str = PLUGIN_DESCRIPTOR_SCHEMA

    def __post_init__(self) -> None:
        if self.schema_version != PLUGIN_DESCRIPTOR_SCHEMA:
            raise PluginContractError(
                f"unsupported plugin descriptor schema {self.schema_version!r}"
            )
        if self.plugin_kind != EXECUTION_ADAPTER_PLUGIN_KIND:
            raise PluginContractError(f"unsupported plugin kind {self.plugin_kind!r}")
        if not valid_adapter_id(self.plugin_id):
            raise PluginContractError(
                f"plugin id {self.plugin_id!r} must be 1-128 ASCII letters, digits, "
                "'.', '_', or '-', and start with a letter or digit"
            )
        if not isinstance(self.capability, AdapterCapability):
            raise PluginContractError("capability must be an AdapterCapability")
        if self.capability.adapter != self.plugin_id:
            raise PluginContractError(
                f"plugin {self.plugin_id!r} declares capability for "
                f"{self.capability.adapter!r}"
            )
        if not callable(self.make):
            raise PluginContractError("make must be callable")
        if (
            not isinstance(self.implementation_version, str)
            or not self.implementation_version.strip()
            or len(self.implementation_version) > 128
        ):
            raise PluginContractError(
                "implementation_version must be a non-empty string of at most 128 characters"
            )
        if not isinstance(self.summary, str) or len(self.summary) > MAX_PLUGIN_SUMMARY_CHARS:
            raise PluginContractError(
                f"summary must be a string of at most {MAX_PLUGIN_SUMMARY_CHARS} characters"
            )
        safe_schema = _safe_object(self.config_schema, path="config_schema")
        safe_schema.setdefault("parameters", [])
        safe_schema.setdefault("additional_properties", False)
        _parameter_specs(safe_schema)
        safe_limits = _validated_limits(self.limits)
        object.__setattr__(self, "config_schema", safe_schema)
        object.__setattr__(self, "limits", safe_limits)

    def validate_configuration(self, values: Any) -> dict[str, JsonValue]:
        """Validate and detach one plugin configuration without constructing it."""

        safe = _safe_object(values, path="configuration")
        specs = _parameter_specs(self.config_schema)
        declared = {spec.name for _, spec in specs}
        unknown = sorted(set(safe) - declared)
        if unknown and not self.config_schema["additional_properties"]:
            raise PluginContractError(f"configuration has unknown fields {unknown}")

        validated: dict[str, JsonValue] = {}
        for raw, spec in specs:
            if spec.name in safe:
                value = safe[spec.name]
            elif "default" in raw:
                value = raw["default"]
            elif spec.required:
                raise PluginContractError(
                    f"configuration is missing required field {spec.name!r}"
                )
            else:
                continue
            try:
                resolved = spec.validate(value, path=f"configuration.{spec.name}")
            except DeviceContractError as exc:
                raise PluginContractError(str(exc)) from exc
            max_length = raw.get("max_length")
            if max_length is not None:
                assert isinstance(max_length, int) and not isinstance(max_length, bool)
                if len(str(resolved)) > max_length:
                    raise PluginContractError(
                        f"configuration.{spec.name} exceeds max_length {max_length}"
                    )
            _validate_step_alignment(
                raw, resolved, path=f"configuration.{spec.name}"
            )
            validated[spec.name] = resolved
        return validated

    def to_catalog_dict(self) -> dict[str, JsonValue]:
        """Return public metadata only; the factory is intentionally absent."""

        return {
            "schema_version": self.schema_version,
            "contract_version": PLUGIN_CONTRACT_VERSION,
            "plugin_id": self.plugin_id,
            "plugin_kind": self.plugin_kind,
            "implementation_version": self.implementation_version,
            "summary": self.summary,
            "config_schema": json_safe(self.config_schema),
            "capabilities": {
                "max_claim_level": self.capability.max_claim_level.value,
                "synthetic": self.capability.synthetic,
                "requires_human_approval": self.capability.requires_human_approval,
                "extra_limits": list(self.capability.extra_limits),
                "accepted_program_kinds": list(
                    self.capability.accepted_program_kinds
                ),
                "min_dimensions": self.capability.min_dimensions,
                "max_dimensions": self.capability.max_dimensions,
                "supports_explicit_axes": self.capability.supports_explicit_axes,
            },
            "limits": json_safe(self.limits),
        }

    def validate_work(
        self,
        *,
        points: int,
        total_shots: int,
        qubits: int,
        dense_result_cells: int,
        photon_histogram_cells: int,
    ) -> None:
        """Enforce every declared per-run limit against measured run work."""

        requested = {
            "max_points_per_run": points,
            "max_total_shots_per_run": total_shots,
            "max_qubits": qubits,
            "max_dense_result_cells_per_run": dense_result_cells,
            "max_photon_histogram_cells_per_run": photon_histogram_cells,
        }
        for limit_name, amount in requested.items():
            ceiling = self.limits.get(limit_name)
            if ceiling is not None:
                assert isinstance(ceiling, int) and not isinstance(ceiling, bool)
                if amount > ceiling:
                    raise PluginContractError(
                        f"plugin {self.plugin_id!r} {limit_name} exceeded: "
                        f"requested {amount}, limit {ceiling}"
                    )


__all__ = [
    "EXECUTION_ADAPTER_ENTRY_POINT_GROUP",
    "EXECUTION_ADAPTER_PLUGIN_KIND",
    "MAX_PLUGIN_CONFIG_BYTES",
    "MAX_PLUGIN_PARAMETERS",
    "MAX_PLUGIN_SUMMARY_CHARS",
    "PLUGIN_LIMIT_FIELDS",
    "PLUGIN_PARAMETERS_KEY",
    "PLUGIN_CATALOG_PATH",
    "PLUGIN_CATALOG_RESOURCE",
    "PLUGIN_CATALOG_SCHEMA",
    "PLUGIN_CONTRACT_VERSION",
    "PLUGIN_DESCRIPTOR_SCHEMA",
    "PluginContractError",
    "PluginDescriptor",
]
