"""Fail-closed contracts at the boundary of a future hardware adapter.

These values are software assertions about a captured readiness snapshot.  They
do not claim that a physical device, interlock, readback path, or safe state has
been independently verified; that requires separate hardware acceptance work.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any

from .device_api import DeviceContractError, json_safe
from .evidence import sha256_of


_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class HardwareContractError(ValueError):
    """A hardware-boundary value violates its public contract."""


class HardwareNotReadyError(RuntimeError):
    """A readiness snapshot cannot authorize hardware execution."""


def _canonical_document(value: Any, *, path: str) -> str:
    if type(value) is not dict or not value:
        raise HardwareContractError(f"{path} must be a non-empty JSON object")
    try:
        safe = json_safe(value, path=path)
    except DeviceContractError as exc:
        raise HardwareContractError(str(exc)) from exc
    assert isinstance(safe, dict)
    return json.dumps(
        safe,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _non_empty_string(value: Any, *, path: str) -> str:
    if type(value) is not str or not value.strip():
        raise HardwareContractError(f"{path} must be a non-empty string")
    return value


def _non_negative_int(value: Any, *, path: str) -> int:
    if type(value) is not int or value < 0:
        raise HardwareContractError(f"{path} must be a non-negative integer")
    return value


def _finite_number(value: Any, *, path: str, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        requirement = "positive" if positive else "non-negative"
        raise HardwareContractError(f"{path} must be a finite {requirement} number")
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise HardwareContractError(f"{path} must be finite") from exc
    if not math.isfinite(number) or number < 0.0 or (positive and number == 0.0):
        requirement = "positive" if positive else "non-negative"
        raise HardwareContractError(f"{path} must be a finite {requirement} number")
    return number


def _sha256(value: Any, *, path: str) -> str:
    if type(value) is not str or not _SHA256.fullmatch(value):
        raise HardwareContractError(f"{path} must be a lowercase SHA-256 hex digest")
    return value


def _strict_bool(value: Any, *, path: str) -> bool:
    if type(value) is not bool:
        raise HardwareContractError(f"{path} must be bool")
    return value


@dataclass(frozen=True, slots=True, init=False)
class HardwareSafetyDocuments:
    """Immutable canonical documents admitted for one exact run config.

    Document properties return detached JSON objects, so callers cannot mutate
    the canonical payload held by this contract after admission.
    """

    device_id: str
    config_sha256: str
    _limits_json: str
    _calibration_json: str
    _command_manifest_json: str

    def __init__(
        self,
        *,
        device_id: str,
        config_sha256: str,
        limits: dict[str, Any],
        calibration: dict[str, Any],
        command_manifest: dict[str, Any],
    ) -> None:
        object.__setattr__(self, "device_id", _non_empty_string(device_id, path="device_id"))
        object.__setattr__(
            self, "config_sha256", _sha256(config_sha256, path="config_sha256"),
        )
        object.__setattr__(
            self, "_limits_json", _canonical_document(limits, path="limits"),
        )
        object.__setattr__(
            self,
            "_calibration_json",
            _canonical_document(calibration, path="calibration"),
        )
        object.__setattr__(
            self,
            "_command_manifest_json",
            _canonical_document(command_manifest, path="command_manifest"),
        )

    @staticmethod
    def _decode(payload: str) -> dict[str, Any]:
        value = json.loads(payload)
        assert isinstance(value, dict)
        return value

    @property
    def limits(self) -> dict[str, Any]:
        return self._decode(self._limits_json)

    @property
    def calibration(self) -> dict[str, Any]:
        return self._decode(self._calibration_json)

    @property
    def command_manifest(self) -> dict[str, Any]:
        return self._decode(self._command_manifest_json)

    @property
    def limits_sha256(self) -> str:
        return sha256_of(self.limits)

    @property
    def calibration_sha256(self) -> str:
        return sha256_of(self.calibration)

    @property
    def command_manifest_sha256(self) -> str:
        return sha256_of(self.command_manifest)

    def to_dict(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "config_sha256": self.config_sha256,
            "limits": self.limits,
            "calibration": self.calibration,
            "command_manifest": self.command_manifest,
            "limits_sha256": self.limits_sha256,
            "calibration_sha256": self.calibration_sha256,
            "command_manifest_sha256": self.command_manifest_sha256,
        }

    def sha256(self) -> str:
        return sha256_of(self.to_dict())


@dataclass(frozen=True, slots=True)
class HardwareReadiness:
    """A hashable, time-bounded snapshot supplied by a hardware adapter.

    ``ready`` checks only facts captured in the snapshot.  Callers must invoke
    :meth:`assert_ready` with their trusted current time immediately before an
    execution attempt; merely constructing this object never authorizes I/O.
    """

    adapter: str
    device_id: str
    device_serial: str
    firmware_version: str
    state_revision: int
    acquired_at_s: float
    max_age_s: float
    capability_sha256: str
    limits_sha256: str
    calibration_sha256: str
    command_manifest_sha256: str
    interlock_ok: bool
    safe_state_ok: bool
    readback_ok: bool
    issues: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in ("adapter", "device_id", "device_serial", "firmware_version"):
            object.__setattr__(
                self,
                name,
                _non_empty_string(getattr(self, name), path=name),
            )
        object.__setattr__(
            self,
            "state_revision",
            _non_negative_int(self.state_revision, path="state_revision"),
        )
        object.__setattr__(
            self,
            "acquired_at_s",
            _finite_number(self.acquired_at_s, path="acquired_at_s"),
        )
        object.__setattr__(
            self,
            "max_age_s",
            _finite_number(self.max_age_s, path="max_age_s", positive=True),
        )
        for name in (
            "capability_sha256",
            "limits_sha256",
            "calibration_sha256",
            "command_manifest_sha256",
        ):
            object.__setattr__(self, name, _sha256(getattr(self, name), path=name))
        for name in ("interlock_ok", "safe_state_ok", "readback_ok"):
            object.__setattr__(self, name, _strict_bool(getattr(self, name), path=name))
        if type(self.issues) is not tuple:
            raise HardwareContractError("issues must be a tuple of non-empty strings")
        if any(type(issue) is not str or not issue.strip() for issue in self.issues):
            raise HardwareContractError("issues must contain only non-empty strings")
        if len(set(self.issues)) != len(self.issues):
            raise HardwareContractError("issues must not contain duplicates")

    @property
    def ready(self) -> bool:
        """Whether all captured readiness assertions are affirmative."""

        return (
            self.interlock_ok
            and self.safe_state_ok
            and self.readback_ok
            and not self.issues
        )

    def assert_ready(self, now_s: float) -> None:
        """Fail closed unless the snapshot is affirmative, current, and not future-dated."""

        now = _finite_number(now_s, path="now_s")
        failures: list[str] = []
        if not self.interlock_ok:
            failures.append("interlock is not okay")
        if not self.safe_state_ok:
            failures.append("safe state is not confirmed")
        if not self.readback_ok:
            failures.append("readback is not okay")
        failures.extend(f"reported issue: {issue}" for issue in self.issues)
        age_s = now - self.acquired_at_s
        if age_s < 0.0:
            failures.append("readiness snapshot is future-dated")
        elif age_s > self.max_age_s:
            failures.append(
                f"readiness snapshot is stale: age={age_s:g}s exceeds max_age={self.max_age_s:g}s"
            )
        if failures:
            raise HardwareNotReadyError("; ".join(failures))

    def to_dict(self) -> dict[str, Any]:
        return {
            "adapter": self.adapter,
            "device_id": self.device_id,
            "device_serial": self.device_serial,
            "firmware_version": self.firmware_version,
            "state_revision": self.state_revision,
            "acquired_at_s": self.acquired_at_s,
            "max_age_s": self.max_age_s,
            "capability_sha256": self.capability_sha256,
            "limits_sha256": self.limits_sha256,
            "calibration_sha256": self.calibration_sha256,
            "command_manifest_sha256": self.command_manifest_sha256,
            "interlock_ok": self.interlock_ok,
            "safe_state_ok": self.safe_state_ok,
            "readback_ok": self.readback_ok,
            "issues": list(self.issues),
            "ready": self.ready,
        }

    def sha256(self) -> str:
        return sha256_of(self.to_dict())


@dataclass(frozen=True, slots=True)
class HardwareStopReport:
    """Result reported by a safe-state or emergency-stop request.

    Boolean fields are adapter reports, not independent physical proof.
    """

    adapter: str
    device_id: str
    inhibited: bool
    safe_state_confirmed: bool
    completed_at_s: float
    detail: str

    def __post_init__(self) -> None:
        for name in ("adapter", "device_id", "detail"):
            object.__setattr__(
                self,
                name,
                _non_empty_string(getattr(self, name), path=name),
            )
        for name in ("inhibited", "safe_state_confirmed"):
            object.__setattr__(self, name, _strict_bool(getattr(self, name), path=name))
        object.__setattr__(
            self,
            "completed_at_s",
            _finite_number(self.completed_at_s, path="completed_at_s"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "adapter": self.adapter,
            "device_id": self.device_id,
            "inhibited": self.inhibited,
            "safe_state_confirmed": self.safe_state_confirmed,
            "completed_at_s": self.completed_at_s,
            "detail": self.detail,
        }


__all__ = [
    "HardwareContractError",
    "HardwareNotReadyError",
    "HardwareReadiness",
    "HardwareSafetyDocuments",
    "HardwareStopReport",
]
