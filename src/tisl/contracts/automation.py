"""Declarative, JSON-safe automation plans for registered control devices.

A device is a locked resource.  A block is a validated action on that resource.
Keeping those concepts separate lets the same RF source, DC supply, or AWG be
used by many profiles without embedding driver code in a profile document.
"""

from __future__ import annotations

import enum
import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from typing import Any

from .device_api import DeviceContractError, JsonValue, ValueKind, json_safe


AUTOMATION_PROFILE_SCHEMA = "tisl.automation-profile/v1"
AUTOMATION_PLAN_SCHEMA = "tisl.automation-plan/v1"
MAX_ACTION_TIMEOUT_S = 300.0
_ID = re.compile(r"^[a-z][a-z0-9_.-]*$")
_INSTANCE_ID = re.compile(r"^[a-z][a-z0-9_]*$")


class AutomationContractError(ValueError):
    """An automation profile, parameter binding, or plan is malformed."""


def _object(value: Any, *, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise AutomationContractError(f"{path} must be an object")
    return value


def _string(value: Any, *, path: str, nonempty: bool = True) -> str:
    if not isinstance(value, str) or (nonempty and not value.strip()):
        qualifier = "non-empty " if nonempty else ""
        raise AutomationContractError(f"{path} must be a {qualifier}string")
    return value


def _optional_number(value: Any, *, path: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AutomationContractError(f"{path} must be a finite number or null")
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise AutomationContractError(f"{path} must be a finite number or null") from exc
    if not math.isfinite(number):
        raise AutomationContractError(f"{path} must be finite")
    return number


def _safe_json(value: Any, *, path: str) -> JsonValue:
    try:
        return json_safe(value, path=path)
    except DeviceContractError as exc:
        raise AutomationContractError(str(exc)) from exc


class ActionPhase(enum.Enum):
    PREPARE = "prepare"
    RUN = "run"
    FINALIZE = "finalize"


@dataclass(frozen=True, slots=True)
class AutomationParameterSpec:
    parameter_id: str
    label: str
    kind: ValueKind
    default: JsonValue
    unit: str = ""
    minimum: float | None = None
    maximum: float | None = None
    description: str = ""

    def __post_init__(self) -> None:
        if not _ID.fullmatch(self.parameter_id):
            raise AutomationContractError(f"invalid automation parameter id {self.parameter_id!r}")
        if not self.label.strip():
            raise AutomationContractError(f"{self.parameter_id}: label is required")
        if self.minimum is not None and not math.isfinite(self.minimum):
            raise AutomationContractError(f"{self.parameter_id}: minimum must be finite")
        if self.maximum is not None and not math.isfinite(self.maximum):
            raise AutomationContractError(f"{self.parameter_id}: maximum must be finite")
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise AutomationContractError(f"{self.parameter_id}: minimum exceeds maximum")
        self.validate(self.default)

    def validate(self, value: Any) -> JsonValue:
        try:
            safe = self.kind.validate(value, path=self.parameter_id)
        except Exception as exc:
            raise AutomationContractError(str(exc)) from exc
        if self.kind in (ValueKind.INT, ValueKind.FLOAT):
            number = _optional_number(safe, path=self.parameter_id)
            assert number is not None
            if self.minimum is not None and number < self.minimum:
                raise AutomationContractError(
                    f"{self.parameter_id}={number} is below minimum {self.minimum}"
                )
            if self.maximum is not None and number > self.maximum:
                raise AutomationContractError(
                    f"{self.parameter_id}={number} exceeds maximum {self.maximum}"
                )
        return safe

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> AutomationParameterSpec:
        payload = _object(payload, path="automation parameter")
        expected = {
            "parameter_id", "label", "kind", "default", "unit",
            "minimum", "maximum", "description",
        }
        unknown = sorted(set(payload) - expected)
        missing = sorted({"parameter_id", "label", "kind", "default"} - set(payload))
        if missing or unknown:
            raise AutomationContractError(
                f"automation parameter fields: missing={missing}, unknown={unknown}"
            )
        try:
            kind = ValueKind(_string(payload["kind"], path="parameter.kind"))
        except ValueError as exc:
            raise AutomationContractError(f"unknown parameter kind {payload['kind']!r}") from exc
        return cls(
            parameter_id=_string(payload["parameter_id"], path="parameter.parameter_id"),
            label=_string(payload["label"], path="parameter.label"),
            kind=kind,
            default=_safe_json(payload["default"], path="parameter.default"),
            unit=_string(payload.get("unit", ""), path="parameter.unit", nonempty=False),
            minimum=_optional_number(payload.get("minimum"), path="parameter.minimum"),
            maximum=_optional_number(payload.get("maximum"), path="parameter.maximum"),
            description=_string(
                payload.get("description", ""), path="parameter.description", nonempty=False,
            ),
        )

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "parameter_id": self.parameter_id,
            "label": self.label,
            "kind": self.kind.value,
            "default": self.default,
            "unit": self.unit,
            "minimum": self.minimum,
            "maximum": self.maximum,
            "description": self.description,
        }


@dataclass(frozen=True, slots=True)
class CompensationTemplate:
    block_id: str
    arguments: dict[str, JsonValue] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _validate_block_id(self.block_id)
        object.__setattr__(
            self, "arguments", _safe_json(self.arguments, path="compensation.arguments")
        )

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> CompensationTemplate:
        payload = _object(payload, path="compensation")
        if set(payload) - {"block_id", "arguments"} or "block_id" not in payload:
            raise AutomationContractError("compensation needs block_id and optional arguments")
        arguments = payload.get("arguments", {})
        if not isinstance(arguments, dict):
            raise AutomationContractError("compensation.arguments must be an object")
        return cls(_string(payload["block_id"], path="compensation.block_id"), arguments)

    def to_dict(self) -> dict[str, JsonValue]:
        return {"block_id": self.block_id, "arguments": json_safe(self.arguments)}


@dataclass(frozen=True, slots=True)
class AutomationStepTemplate:
    instance_id: str
    block_id: str
    phase: ActionPhase
    arguments: dict[str, JsonValue] = field(default_factory=dict)
    timeout_s: float = 10.0
    compensation: CompensationTemplate | None = None

    def __post_init__(self) -> None:
        if not _INSTANCE_ID.fullmatch(self.instance_id):
            raise AutomationContractError(f"invalid action instance id {self.instance_id!r}")
        _validate_block_id(self.block_id)
        timeout_s = _optional_number(self.timeout_s, path=f"{self.instance_id}.timeout_s")
        if timeout_s is None or timeout_s <= 0 or timeout_s > MAX_ACTION_TIMEOUT_S:
            raise AutomationContractError(
                f"{self.instance_id}: timeout_s must be in (0, {MAX_ACTION_TIMEOUT_S}]"
            )
        object.__setattr__(self, "timeout_s", timeout_s)
        object.__setattr__(
            self,
            "arguments",
            _safe_json(self.arguments, path=f"{self.instance_id}.arguments"),
        )

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> AutomationStepTemplate:
        payload = _object(payload, path="automation step")
        expected = {"instance_id", "block_id", "phase", "arguments", "timeout_s", "compensation"}
        missing = sorted({"instance_id", "block_id", "phase"} - set(payload))
        unknown = sorted(set(payload) - expected)
        if missing or unknown:
            raise AutomationContractError(f"automation step fields: missing={missing}, unknown={unknown}")
        arguments = payload.get("arguments", {})
        if not isinstance(arguments, dict):
            raise AutomationContractError("step.arguments must be an object")
        compensation = payload.get("compensation")
        if compensation is not None and not isinstance(compensation, dict):
            raise AutomationContractError("step.compensation must be an object")
        try:
            phase = ActionPhase(_string(payload["phase"], path="step.phase"))
        except ValueError as exc:
            raise AutomationContractError(f"unknown action phase {payload['phase']!r}") from exc
        timeout_s = _optional_number(payload.get("timeout_s", 10.0), path="step.timeout_s")
        assert timeout_s is not None
        return cls(
            instance_id=_string(payload["instance_id"], path="step.instance_id"),
            block_id=_string(payload["block_id"], path="step.block_id"),
            phase=phase,
            arguments=arguments,
            timeout_s=timeout_s,
            compensation=(None if compensation is None else CompensationTemplate.from_dict(compensation)),
        )

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "instance_id": self.instance_id,
            "block_id": self.block_id,
            "phase": self.phase.value,
            "arguments": json_safe(self.arguments),
            "timeout_s": self.timeout_s,
            "compensation": None if self.compensation is None else self.compensation.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class AutomationProfile:
    profile_id: str
    label: str
    description: str
    parameters: tuple[AutomationParameterSpec, ...]
    steps: tuple[AutomationStepTemplate, ...]
    notes: tuple[str, ...] = ()
    schema_version: str = AUTOMATION_PROFILE_SCHEMA

    def __post_init__(self) -> None:
        if self.schema_version != AUTOMATION_PROFILE_SCHEMA:
            raise AutomationContractError(
                f"unsupported automation profile schema {self.schema_version!r}"
            )
        if not _ID.fullmatch(self.profile_id):
            raise AutomationContractError(f"invalid automation profile id {self.profile_id!r}")
        if not self.label.strip() or not self.description.strip():
            raise AutomationContractError(f"{self.profile_id}: label and description are required")
        parameter_ids = [item.parameter_id for item in self.parameters]
        instance_ids = [item.instance_id for item in self.steps]
        if len(parameter_ids) != len(set(parameter_ids)):
            raise AutomationContractError(f"duplicate automation parameters {parameter_ids}")
        if not self.steps or len(instance_ids) != len(set(instance_ids)):
            raise AutomationContractError(f"steps must be non-empty with unique ids, got {instance_ids}")
        order = {phase: index for index, phase in enumerate(ActionPhase)}
        phases = [order[step.phase] for step in self.steps]
        if phases != sorted(phases):
            raise AutomationContractError("automation phases must be ordered prepare → run → finalize")
        known = set(parameter_ids)
        for step in self.steps:
            _validate_references(step.arguments, known, path=step.instance_id)
            if step.compensation is not None:
                _validate_references(
                    step.compensation.arguments, known, path=f"{step.instance_id}.compensation"
                )

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> AutomationProfile:
        payload = _object(payload, path="automation profile")
        expected = {
            "schema_version", "profile_id", "label", "description", "parameters", "steps", "notes",
        }
        missing = sorted({"schema_version", "profile_id", "label", "description", "parameters", "steps"} - set(payload))
        unknown = sorted(set(payload) - expected)
        if missing or unknown:
            raise AutomationContractError(f"automation profile fields: missing={missing}, unknown={unknown}")
        if not isinstance(payload["parameters"], list) or not isinstance(payload["steps"], list):
            raise AutomationContractError("automation profile parameters and steps must be arrays")
        notes = payload.get("notes", [])
        if not isinstance(notes, list) or any(not isinstance(note, str) for note in notes):
            raise AutomationContractError("automation profile notes must be strings")
        return cls(
            profile_id=_string(payload["profile_id"], path="profile.profile_id"),
            label=_string(payload["label"], path="profile.label"),
            description=_string(payload["description"], path="profile.description"),
            parameters=tuple(AutomationParameterSpec.from_dict(item) for item in payload["parameters"]),
            steps=tuple(AutomationStepTemplate.from_dict(item) for item in payload["steps"]),
            notes=tuple(notes),
            schema_version=_string(payload["schema_version"], path="profile.schema_version"),
        )

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "schema_version": self.schema_version,
            "profile_id": self.profile_id,
            "label": self.label,
            "description": self.description,
            "parameters": [item.to_dict() for item in self.parameters],
            "steps": [item.to_dict() for item in self.steps],
            "notes": list(self.notes),
            "sha256": self.sha256(),
        }

    def sha256(self) -> str:
        payload = {
            "schema_version": self.schema_version,
            "profile_id": self.profile_id,
            "label": self.label,
            "description": self.description,
            "parameters": [item.to_dict() for item in self.parameters],
            "steps": [item.to_dict() for item in self.steps],
            "notes": list(self.notes),
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True, slots=True)
class DeviceAction:
    action_id: str
    device_id: str
    method: str
    kwargs: dict[str, JsonValue]
    phase: ActionPhase
    timeout_s: float
    compensation: DeviceAction | None = None

    def __post_init__(self) -> None:
        timeout_s = _optional_number(self.timeout_s, path=f"{self.action_id}.timeout_s")
        if timeout_s is None or timeout_s <= 0 or timeout_s > MAX_ACTION_TIMEOUT_S:
            raise AutomationContractError(
                f"{self.action_id}: timeout_s must be in (0, {MAX_ACTION_TIMEOUT_S}]"
            )
        object.__setattr__(self, "timeout_s", timeout_s)

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "action_id": self.action_id,
            "device_id": self.device_id,
            "method": self.method,
            "kwargs": json_safe(self.kwargs),
            "phase": self.phase.value,
            "timeout_s": self.timeout_s,
            "compensation": (
                None if self.compensation is None else self.compensation.to_dict()
            ),
        }


@dataclass(frozen=True, slots=True)
class AutomationPlan:
    profile_id: str
    profile_sha256: str
    parameters: dict[str, JsonValue]
    actions: tuple[DeviceAction, ...]
    resources: tuple[str, ...]
    schema_version: str = AUTOMATION_PLAN_SCHEMA

    def payload(self) -> dict[str, JsonValue]:
        return {
            "schema_version": self.schema_version,
            "profile_id": self.profile_id,
            "profile_sha256": self.profile_sha256,
            "parameters": json_safe(self.parameters),
            "actions": [action.to_dict() for action in self.actions],
            "resources": list(self.resources),
        }

    def sha256(self) -> str:
        raw = json.dumps(self.payload(), sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        return hashlib.sha256(raw).hexdigest()

    def to_dict(self) -> dict[str, JsonValue]:
        return {**self.payload(), "plan_sha256": self.sha256()}


def resolve_parameter_values(
    profile: AutomationProfile, overrides: dict[str, Any] | None,
) -> dict[str, JsonValue]:
    supplied = overrides or {}
    specs = {item.parameter_id: item for item in profile.parameters}
    unknown = sorted(set(supplied) - set(specs))
    if unknown:
        raise AutomationContractError(
            f"profile {profile.profile_id!r} got unknown parameters {unknown}"
        )
    return {
        parameter_id: spec.validate(supplied.get(parameter_id, spec.default))
        for parameter_id, spec in specs.items()
    }


def resolve_arguments(value: JsonValue, parameters: dict[str, JsonValue]) -> JsonValue:
    if isinstance(value, dict):
        if set(value) == {"$parameter"}:
            parameter_id = value["$parameter"]
            if not isinstance(parameter_id, str) or parameter_id not in parameters:
                raise AutomationContractError(f"unknown parameter reference {parameter_id!r}")
            return parameters[parameter_id]
        return {key: resolve_arguments(item, parameters) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve_arguments(item, parameters) for item in value]
    return value


def split_device_block_id(block_id: str) -> tuple[str, str]:
    _validate_block_id(block_id)
    body = block_id[len("device:"):]
    device_id, separator, method = body.rpartition(".")
    if not separator or not device_id or not method:
        raise AutomationContractError(
            f"device block {block_id!r} must look like 'device:awg0.arm'"
        )
    return device_id, method


def _validate_block_id(block_id: str) -> None:
    if not isinstance(block_id, str) or not block_id.startswith("device:"):
        raise AutomationContractError(f"unsupported automation block id {block_id!r}")
    body = block_id[len("device:"):]
    if "." not in body:
        raise AutomationContractError(f"invalid device block id {block_id!r}")


def _validate_references(value: JsonValue, known: set[str], *, path: str) -> None:
    if isinstance(value, dict):
        if "$parameter" in value:
            if set(value) != {"$parameter"}:
                raise AutomationContractError(f"{path}: parameter reference cannot have siblings")
            parameter_id = value["$parameter"]
            if not isinstance(parameter_id, str) or parameter_id not in known:
                raise AutomationContractError(f"{path}: unknown parameter reference {parameter_id!r}")
            return
        for key, item in value.items():
            _validate_references(item, known, path=f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _validate_references(item, known, path=f"{path}[{index}]")


__all__ = [
    "AUTOMATION_PLAN_SCHEMA", "AUTOMATION_PROFILE_SCHEMA", "ActionPhase",
    "AutomationContractError", "AutomationParameterSpec", "AutomationPlan",
    "AutomationProfile", "AutomationStepTemplate", "CompensationTemplate",
    "DeviceAction", "resolve_arguments", "resolve_parameter_values",
    "split_device_block_id",
]
