"""Strict declarative device database without executable configuration.

This module parses JSON text only.  Filesystem access belongs to a composition
root such as the CLI.  Driver names remain opaque identifiers: resolving them
is possible only through factories explicitly supplied to :class:`DeviceRegistry`.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ..contracts.device_api import (
    DeviceContractError,
    DeviceMethodSpec,
    DeviceParameterSpec,
    DeviceSpec,
    DeviceTransport,
    JsonValue,
    ValueKind,
    json_safe,
)
from .device_registry import DeviceFactory, DeviceRegistry


DEVICE_DATABASE_SCHEMA = "tisl.device-db/v1"

_ROOT_FIELDS = {"schema_version", "profile", "devices", "aliases"}
_PROFILE_FIELDS = {"name", "summary", "simulated", "reference", "vendor_certified"}
_DEVICE_FIELDS = {"name", "driver", "transport", "arguments", "methods", "summary"}
_METHOD_FIELDS = {"name", "parameters", "returns", "summary"}
_PARAMETER_REQUIRED_FIELDS = {"name", "type", "required"}
_PARAMETER_FIELDS = _PARAMETER_REQUIRED_FIELDS | {
    "unit", "minimum", "maximum", "schema",
}


class DeviceDatabaseError(ValueError):
    """The database is ambiguous, executable, or outside the supported schema."""


def _stored_object(value: JsonValue, *, path: str) -> dict[str, JsonValue]:
    """Narrow an object read back from the already-validated canonical document."""
    if not isinstance(value, dict):
        raise DeviceDatabaseError(f"stored {path} is not an object")
    return value


def _stored_list(value: JsonValue, *, path: str) -> list[JsonValue]:
    """Narrow an array read back from the already-validated canonical document."""
    if not isinstance(value, list):
        raise DeviceDatabaseError(f"stored {path} is not an array")
    return value


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise DeviceDatabaseError(f"duplicate JSON field {key!r}")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise DeviceDatabaseError(f"non-finite JSON number {value!r} is not allowed")


def _object(value: Any, *, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise DeviceDatabaseError(f"{path} must be an object")
    return value


def _list(value: Any, *, path: str) -> list[Any]:
    if not isinstance(value, list):
        raise DeviceDatabaseError(f"{path} must be an array")
    return value


def _string(value: Any, *, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DeviceDatabaseError(f"{path} must be a non-empty string")
    return value


def _boolean(value: Any, *, path: str) -> bool:
    if type(value) is not bool:
        raise DeviceDatabaseError(f"{path} must be a boolean")
    return value


def _number(value: Any, *, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DeviceDatabaseError(f"{path} must be a finite number")
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise DeviceDatabaseError(f"{path} must be a finite number") from exc
    if not math.isfinite(number):
        raise DeviceDatabaseError(f"{path} must be finite")
    return number


def _fields(value: dict[str, Any], expected: set[str], *, path: str) -> None:
    missing = sorted(expected - set(value))
    unknown = sorted(set(value) - expected)
    if missing:
        raise DeviceDatabaseError(f"{path} is missing fields {missing}")
    if unknown:
        raise DeviceDatabaseError(f"{path} has unknown fields {unknown}")


def _optional_fields(
    value: dict[str, Any], required: set[str], allowed: set[str], *, path: str,
) -> None:
    missing = sorted(required - set(value))
    unknown = sorted(set(value) - allowed)
    if missing:
        raise DeviceDatabaseError(f"{path} is missing fields {missing}")
    if unknown:
        raise DeviceDatabaseError(f"{path} has unknown fields {unknown}")


def _parse_parameter(value: Any, *, path: str) -> DeviceParameterSpec:
    payload = _object(value, path=path)
    _optional_fields(payload, _PARAMETER_REQUIRED_FIELDS, _PARAMETER_FIELDS, path=path)
    try:
        kind = ValueKind(_string(payload["type"], path=f"{path}.type"))
        unit = payload.get("unit", "")
        if not isinstance(unit, str):
            raise DeviceDatabaseError(f"{path}.unit must be a string")
        return DeviceParameterSpec(
            name=_string(payload["name"], path=f"{path}.name"),
            kind=kind,
            required=_boolean(payload["required"], path=f"{path}.required"),
            unit=unit,
            minimum=(None if payload.get("minimum") is None else _number(
                payload["minimum"], path=f"{path}.minimum"
            )),
            maximum=(None if payload.get("maximum") is None else _number(
                payload["maximum"], path=f"{path}.maximum"
            )),
            schema=(None if payload.get("schema") is None else _object(
                payload["schema"], path=f"{path}.schema"
            )),
        )
    except (DeviceContractError, ValueError) as exc:
        raise DeviceDatabaseError(f"{path}: {exc}") from exc


def _parse_method(value: Any, *, path: str) -> DeviceMethodSpec:
    payload = _object(value, path=path)
    _fields(payload, _METHOD_FIELDS, path=path)
    parameters = tuple(
        _parse_parameter(parameter, path=f"{path}.parameters[{index}]")
        for index, parameter in enumerate(_list(payload["parameters"], path=f"{path}.parameters"))
    )
    try:
        returns = ValueKind(_string(payload["returns"], path=f"{path}.returns"))
        return DeviceMethodSpec(
            name=_string(payload["name"], path=f"{path}.name"),
            parameters=parameters,
            returns=returns,
            summary=_string(payload["summary"], path=f"{path}.summary"),
        )
    except (DeviceContractError, ValueError) as exc:
        raise DeviceDatabaseError(f"{path}: {exc}") from exc


def _parse_device(value: Any, *, path: str) -> DeviceSpec:
    payload = _object(value, path=path)
    _fields(payload, _DEVICE_FIELDS, path=path)
    methods = tuple(
        _parse_method(method, path=f"{path}.methods[{index}]")
        for index, method in enumerate(_list(payload["methods"], path=f"{path}.methods"))
    )
    arguments = _object(payload["arguments"], path=f"{path}.arguments")
    try:
        transport = DeviceTransport(_string(payload["transport"], path=f"{path}.transport"))
        return DeviceSpec(
            device_id=_string(payload["name"], path=f"{path}.name"),
            driver_id=_string(payload["driver"], path=f"{path}.driver"),
            transport=transport,
            methods=methods,
            config=arguments,
            summary=_string(payload["summary"], path=f"{path}.summary"),
        )
    except (DeviceContractError, ValueError) as exc:
        raise DeviceDatabaseError(f"{path}: {exc}") from exc


def _method_payload(method: DeviceMethodSpec) -> dict[str, JsonValue]:
    return {
        "name": method.name,
        "parameters": [
            {
                "name": parameter.name,
                "type": parameter.kind.value,
                "required": parameter.required,
                **({"unit": parameter.unit} if parameter.unit else {}),
                **({"minimum": parameter.minimum} if parameter.minimum is not None else {}),
                **({"maximum": parameter.maximum} if parameter.maximum is not None else {}),
                **({"schema": json_safe(parameter.schema)} if parameter.schema is not None else {}),
            }
            for parameter in method.parameters
        ],
        "returns": method.returns.value,
        "summary": method.summary,
    }


def _device_payload(spec: DeviceSpec) -> dict[str, JsonValue]:
    return {
        "name": spec.device_id,
        "driver": spec.driver_id,
        "transport": spec.transport.value,
        "arguments": json_safe(spec.config),
        "methods": [_method_payload(method) for method in spec.methods],
        "summary": spec.summary,
    }


def _resolve_alias(name: str, devices: set[str], aliases: Mapping[str, str]) -> tuple[str, list[str]]:
    current = name
    chain: list[str] = []
    while current in aliases:
        if current in chain:
            start = chain.index(current)
            cycle = chain[start:] + [current]
            raise DeviceDatabaseError(f"alias cycle detected: {' -> '.join(cycle)}")
        chain.append(current)
        current = aliases[current]
    if current not in devices:
        via = f" via {' -> '.join(chain)}" if chain else ""
        raise DeviceDatabaseError(f"unknown alias target {current!r}{via}")
    return current, chain


@dataclass(frozen=True, slots=True)
class DeviceDatabase:
    """Validated database stored as immutable canonical JSON.

    Every public payload is decoded afresh, so callers cannot mutate the
    database through a returned dict or a ``DeviceSpec.config`` reference.
    """

    _canonical_json: str

    @property
    def schema_version(self) -> str:
        return str(self.to_dict()["schema_version"])

    @property
    def profile(self) -> dict[str, JsonValue]:
        return dict(_stored_object(self.to_dict()["profile"], path="profile"))

    @property
    def aliases(self) -> dict[str, str]:
        payload = _stored_object(self.to_dict()["aliases"], path="aliases")
        aliases: dict[str, str] = {}
        for alias, target in payload.items():
            if not isinstance(target, str):
                raise DeviceDatabaseError(f"stored alias {alias!r} has a non-string target")
            aliases[alias] = target
        return aliases

    def to_dict(self) -> dict[str, JsonValue]:
        decoded: object = json.loads(self._canonical_json)
        safe = json_safe(decoded)
        if not isinstance(safe, dict):
            raise DeviceDatabaseError("stored device database root is not an object")
        return safe

    def device_specs(self) -> tuple[DeviceSpec, ...]:
        payload = self.to_dict()
        devices = _stored_list(payload["devices"], path="devices")
        return tuple(
            _parse_device(device, path=f"devices[{index}]")
            for index, device in enumerate(devices)
        )

    def register_into(self, registry: DeviceRegistry) -> DeviceRegistry:
        """Register into a composition root that already owns explicit factories."""
        for spec in self.device_specs():
            registry.register(spec)
        for alias, target in self.aliases.items():
            registry.register_alias(alias, target)
        registry.validate()
        return registry

    def create_registry(self, factories: Mapping[str, DeviceFactory]) -> DeviceRegistry:
        return self.register_into(DeviceRegistry(factories))

    def describe(self, name: str) -> dict[str, JsonValue]:
        payload = self.to_dict()
        devices: dict[str, dict[str, JsonValue]] = {}
        for index, value in enumerate(_stored_list(payload["devices"], path="devices")):
            device = _stored_object(value, path=f"devices[{index}]")
            device_name = device.get("name")
            if not isinstance(device_name, str):
                raise DeviceDatabaseError(f"stored devices[{index}].name is not a string")
            devices[device_name] = device
        canonical, chain = _resolve_alias(name, set(devices), self.aliases)
        alias_chain: list[JsonValue] = list(chain)
        return {
            "requested_name": name,
            "canonical_name": canonical,
            "alias_chain": alias_chain,
            "spec": devices[canonical],
        }


def load_device_database(text: str) -> DeviceDatabase:
    """Parse and validate one schema-versioned JSON document."""
    if not isinstance(text, str):
        raise DeviceDatabaseError("device database input must be JSON text")
    try:
        raw = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except DeviceDatabaseError:
        raise
    except (json.JSONDecodeError, TypeError) as exc:
        raise DeviceDatabaseError(f"invalid device database JSON: {exc}") from exc

    root = _object(raw, path="root")
    _fields(root, _ROOT_FIELDS, path="root")
    schema = _string(root["schema_version"], path="schema_version")
    if schema != DEVICE_DATABASE_SCHEMA:
        raise DeviceDatabaseError(
            f"unsupported schema_version {schema!r}; expected {DEVICE_DATABASE_SCHEMA!r}"
        )

    profile = _object(root["profile"], path="profile")
    _fields(profile, _PROFILE_FIELDS, path="profile")
    normal_profile: dict[str, JsonValue] = {
        "name": _string(profile["name"], path="profile.name"),
        "summary": _string(profile["summary"], path="profile.summary"),
        "simulated": _boolean(profile["simulated"], path="profile.simulated"),
        "reference": _boolean(profile["reference"], path="profile.reference"),
        "vendor_certified": _boolean(
            profile["vendor_certified"], path="profile.vendor_certified"
        ),
    }
    if normal_profile["vendor_certified"] is not False:
        raise DeviceDatabaseError(
            "profile.vendor_certified must be false; this schema carries configuration, not certification"
        )

    specs = tuple(
        _parse_device(device, path=f"devices[{index}]")
        for index, device in enumerate(_list(root["devices"], path="devices"))
    )
    if not specs:
        raise DeviceDatabaseError("devices must contain at least one device")
    names = [spec.device_id for spec in specs]
    if len(names) != len(set(names)):
        raise DeviceDatabaseError(f"duplicate device names {names}")

    alias_payload = _object(root["aliases"], path="aliases")
    aliases: dict[str, str] = {}
    for alias, target_value in alias_payload.items():
        target = _string(target_value, path=f"aliases.{alias}")
        if alias in names:
            raise DeviceDatabaseError(f"alias {alias!r} duplicates a device name")
        aliases[_string(alias, path="alias name")] = target
    for alias in aliases:
        _resolve_alias(alias, set(names), aliases)

    normal: dict[str, JsonValue] = {
        "schema_version": DEVICE_DATABASE_SCHEMA,
        "profile": normal_profile,
        "devices": [_device_payload(spec) for spec in specs],
        "aliases": dict(sorted(aliases.items())),
    }
    canonical = json.dumps(normal, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return DeviceDatabase(canonical)
