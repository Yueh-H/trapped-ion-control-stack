"""Versioned, domain-neutral active parameter workspace contract.

The workspace deliberately stores values, not copies of device/profile/scan
schemas.  Keys are namespaced identifiers such as ``scan.shots`` or
``automation.profile_id``; the owning registries remain the schema authority.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

from .device_api import DeviceContractError, JsonValue, json_safe


PARAMETER_WORKSPACE_SCHEMA = "tisl.parameter-workspace/v1"
PARAMETER_WORKSPACE_REFERENCE_FIELD = "parameter_workspace"
_NAMESPACED_KEY = re.compile(
    r"^[a-z][a-z0-9_-]*(?:\.[a-z][a-z0-9_-]*)+$"
)
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class ParameterWorkspaceContractError(ValueError):
    """A snapshot or optimistic update violates the public contract."""


def _json_map(value: Any, *, path: str) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise ParameterWorkspaceContractError(f"{path} must be a JSON object")
    try:
        safe = json_safe(value, path=path)
    except DeviceContractError as exc:
        raise ParameterWorkspaceContractError(str(exc)) from exc
    assert isinstance(safe, dict)
    for key in safe:
        if not _NAMESPACED_KEY.fullmatch(key):
            raise ParameterWorkspaceContractError(
                f"{path} key {key!r} must be a namespaced identifier like 'scan.shots'"
            )
    return safe


def _revision(value: Any, *, path: str) -> int:
    if type(value) is not int or value < 0:
        raise ParameterWorkspaceContractError(f"{path} must be a non-negative integer")
    return value


def _sha256(value: Any, *, path: str) -> str:
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise ParameterWorkspaceContractError(f"{path} must be a lowercase SHA-256 hex digest")
    return value


@dataclass(frozen=True, slots=True)
class ParameterWorkspace:
    revision: int = 0
    values: dict[str, JsonValue] = field(default_factory=dict)
    selection: dict[str, JsonValue] = field(default_factory=dict)
    schema_version: str = PARAMETER_WORKSPACE_SCHEMA

    def __post_init__(self) -> None:
        if self.schema_version != PARAMETER_WORKSPACE_SCHEMA:
            raise ParameterWorkspaceContractError(
                f"unsupported parameter workspace schema {self.schema_version!r}"
            )
        object.__setattr__(self, "revision", _revision(self.revision, path="revision"))
        object.__setattr__(self, "values", _json_map(self.values, path="values"))
        object.__setattr__(self, "selection", _json_map(self.selection, path="selection"))

    def payload(self) -> dict[str, JsonValue]:
        return {
            "schema_version": self.schema_version,
            "revision": self.revision,
            "values": json_safe(self.values),
            "selection": json_safe(self.selection),
        }

    def sha256(self) -> str:
        encoded = json.dumps(
            self.payload(), sort_keys=True, separators=(",", ":"), allow_nan=False,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def to_dict(self) -> dict[str, JsonValue]:
        return {**self.payload(), "sha256": self.sha256()}

    def reference(self) -> dict[str, JsonValue]:
        """Identity embedded into every request derived from this snapshot."""

        return {
            "schema_version": self.schema_version,
            "revision": self.revision,
            "sha256": self.sha256(),
        }

    @classmethod
    def from_dict(cls, payload: Any) -> ParameterWorkspace:
        if not isinstance(payload, dict):
            raise ParameterWorkspaceContractError("parameter workspace must be a JSON object")
        expected = {"schema_version", "revision", "values", "selection", "sha256"}
        missing = sorted(expected - set(payload))
        unknown = sorted(set(payload) - expected)
        if missing or unknown:
            raise ParameterWorkspaceContractError(
                f"parameter workspace fields: missing={missing}, unknown={unknown}"
            )
        workspace = cls(
            schema_version=payload["schema_version"],
            revision=payload["revision"],
            values=payload["values"],
            selection=payload["selection"],
        )
        supplied_hash = _sha256(payload["sha256"], path="sha256")
        if supplied_hash != workspace.sha256():
            raise ParameterWorkspaceContractError(
                "parameter workspace SHA-256 does not match its content"
            )
        return workspace


@dataclass(frozen=True, slots=True)
class ParameterWorkspaceUpdate:
    """Compare-and-swap command for PUT replacement or PATCH merge."""

    expected_revision: int
    expected_sha256: str
    values: dict[str, JsonValue] | None
    selection: dict[str, JsonValue] | None
    partial: bool

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "expected_revision",
            _revision(self.expected_revision, path="expected_revision"),
        )
        object.__setattr__(
            self,
            "expected_sha256",
            _sha256(self.expected_sha256, path="expected_sha256"),
        )
        if type(self.partial) is not bool:
            raise ParameterWorkspaceContractError("partial must be bool")
        if self.values is not None:
            object.__setattr__(self, "values", _json_map(self.values, path="values"))
        if self.selection is not None:
            object.__setattr__(
                self, "selection", _json_map(self.selection, path="selection")
            )
        if self.partial:
            if self.values is None and self.selection is None:
                raise ParameterWorkspaceContractError(
                    "PATCH requires at least one of values or selection"
                )
        elif self.values is None or self.selection is None:
            raise ParameterWorkspaceContractError(
                "PUT requires complete values and selection objects"
            )

    @classmethod
    def from_dict(cls, payload: Any, *, partial: bool) -> ParameterWorkspaceUpdate:
        if not isinstance(payload, dict):
            raise ParameterWorkspaceContractError("workspace update must be a JSON object")
        allowed = {"expected_revision", "expected_sha256", "values", "selection"}
        required = {"expected_revision", "expected_sha256"}
        missing = sorted(required - set(payload))
        unknown = sorted(set(payload) - allowed)
        if missing or unknown:
            raise ParameterWorkspaceContractError(
                f"workspace update fields: missing={missing}, unknown={unknown}"
            )
        return cls(
            expected_revision=payload["expected_revision"],
            expected_sha256=payload["expected_sha256"],
            values=payload.get("values"),
            selection=payload.get("selection"),
            partial=partial,
        )


__all__ = [
    "PARAMETER_WORKSPACE_SCHEMA",
    "PARAMETER_WORKSPACE_REFERENCE_FIELD",
    "ParameterWorkspace",
    "ParameterWorkspaceContractError",
    "ParameterWorkspaceUpdate",
]
