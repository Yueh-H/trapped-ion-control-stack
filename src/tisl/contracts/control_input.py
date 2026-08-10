"""Typed, data-only requests for one-shot QASM and parameter scans.

These contracts deliberately contain no endpoint, executable, credential, or
driver binding.  A composition root selects installed adapters and transports;
client input only identifies an opaque, server-known program where needed.
"""

from __future__ import annotations

import ipaddress
import json
import math
import re
from dataclasses import dataclass, field
from typing import Any

from .circuit import parse_qasm
from .device_api import DeviceContractError, JsonValue, json_safe
from .evidence import sha256_of
from .run import ConfigError, RunConfig, ScanAxis
from .sequence import SequenceConfig

QASM_RUN_SCHEMA = "tisl.qasm-run/v1"
SCAN_RUN_SCHEMA = "tisl.scan-run/v1"
MAX_QASM_BYTES = 1_048_576
PROGRAM_SOURCE_FIELDS = ("qasm", "backend_ref", "installed_script")

_OPAQUE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_FORBIDDEN_KEY_PARTS = frozenset(
    {
        "address",
        "argv",
        "auth",
        "authorization",
        "bearer",
        "binary",
        "cmd",
        "command",
        "connection",
        "credential",
        "credentials",
        "cwd",
        "directory",
        "driver",
        "endpoint",
        "env",
        "environment",
        "executable",
        "file",
        "host",
        "hostname",
        "import",
        "ip",
        "module",
        "password",
        "path",
        "port",
        "protocol",
        "secret",
        "shell",
        "socket",
        "token",
        "transport",
        "url",
    }
)
_ALLOWED_EXTRA_KEYS = frozenset(
    {
        "experiment_model",
        "model_parameters",
        "overrides",
        "plugin_parameters",
        "point_delay_s",
        "readout_source",
        "sequence",
    }
)
_URI_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_WINDOWS_ABSOLUTE_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")
_HOST_PORT_RE = re.compile(
    r"^(?:localhost|[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?):[0-9]{1,5}$"
)
_COMMAND_PREFIX_RE = re.compile(
    r"^(?:ba|z|k|c)?sh\s|^python(?:[0-9.]+)?\s|^powershell(?:\.exe)?\s|^cmd(?:\.exe)?\s+/c\s",
    re.IGNORECASE,
)
_MAX_EXTRA_ITEMS = 128
_COMMON_FIELDS = frozenset(
    {
        "schema",
        "profile_id",
        "adapter",
        "shots",
        "qubits",
        "seed",
        "analysis",
        "label",
        "extras",
    }
)
_RESERVED_EXTRAS = frozenset(
    {
        "qasm",
        "profile",
        "control_request_schema",
        "backend_ref",
        "control_program_kind",
        "installed_script",
    }
)


class ControlInputError(ValueError):
    """A client-owned control request violates its typed contract."""


class ControlProgramBindingError(ControlInputError):
    """A RunConfig contains a missing, conflicting, or forged program binding."""


def resolve_control_program_binding(cfg: RunConfig) -> tuple[str, str | None]:
    """Return the exact program kind/source consumed by adapter admission.

    Legacy configs without ``control_program_kind`` are inferred from one and
    only one reserved source field.  Typed requests always carry the marker.
    """

    if not isinstance(cfg, RunConfig):
        raise TypeError("cfg must be a RunConfig")
    present = [field for field in PROGRAM_SOURCE_FIELDS if field in cfg.extras]
    declared = cfg.extras.get("control_program_kind")
    if declared is None:
        if len(present) > 1:
            raise ControlProgramBindingError(
                f"run config contains conflicting program bindings {present}"
            )
        kind = present[0] if present else "none"
    elif type(declared) is not str or declared not in {
        "none",
        "qasm",
        "backend_ref",
        "installed_script",
    }:
        raise ControlProgramBindingError(
            "control_program_kind must be one of "
            "['backend_ref', 'installed_script', 'none', 'qasm']"
        )
    else:
        kind = declared

    if kind == "none":
        if present:
            raise ControlProgramBindingError(
                f"program kind 'none' conflicts with bindings {present}"
            )
        return kind, None
    if present != [kind]:
        raise ControlProgramBindingError(
            f"program kind {kind!r} requires exactly its matching binding; found {present}"
        )
    source = cfg.extras.get(kind)
    if type(source) is not str or not source.strip():
        raise ControlProgramBindingError(f"program binding {kind!r} must be a non-empty string")
    if kind == "installed_script" and source != cfg.adapter:
        raise ControlProgramBindingError(
            "installed_script must exactly match the selected trusted adapter id"
        )
    return kind, source


def _exact_fields(
    value: object,
    *,
    path: str,
    allowed: frozenset[str],
    required: frozenset[str],
) -> dict[str, Any]:
    if type(value) is not dict:
        raise ControlInputError(f"{path} must be a JSON object")
    unknown = sorted(set(value) - allowed)
    missing = sorted(required - set(value))
    if unknown:
        raise ControlInputError(f"{path} has unknown fields {unknown}")
    if missing:
        raise ControlInputError(f"{path} is missing required fields {missing}")
    return value


def _key_parts(key: str) -> set[str]:
    camel_split = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key)
    return {part for part in re.split(r"[^A-Za-z0-9]+", camel_split.lower()) if part}


def _reject_forbidden_keys(value: JsonValue, *, path: str) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            parts = _key_parts(key)
            forbidden = sorted(parts & _FORBIDDEN_KEY_PARTS)
            if {"api", "key"} <= parts:
                forbidden.append("api_key")
            if forbidden:
                raise ControlInputError(
                    f"{path}.{key} is client-controlled and contains forbidden key "
                    f"component {forbidden[0]!r}"
                )
            _reject_forbidden_keys(child, path=f"{path}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _reject_forbidden_keys(child, path=f"{path}[{index}]")
    elif isinstance(value, str):
        candidate = value.strip()
        if _URI_RE.match(candidate):
            raise ControlInputError(
                f"{path} contains a client-controlled URI; connections are server-owned"
            )
        if candidate.startswith(("/", "\\\\")) or _WINDOWS_ABSOLUTE_PATH_RE.match(candidate):
            raise ControlInputError(
                f"{path} contains a client-controlled absolute path; paths are server-owned"
            )
        host = candidate
        if host.startswith("[") and "]" in host:
            host = host[1 : host.index("]")]
        elif host.count(":") == 1 and host.rsplit(":", 1)[1].isdigit():
            host = host.rsplit(":", 1)[0]
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise ControlInputError(
                f"{path} contains a client-controlled network address; connections are server-owned"
            )
        if _HOST_PORT_RE.fullmatch(candidate):
            raise ControlInputError(
                f"{path} contains a client-controlled host and port; connections are server-owned"
            )
        if _COMMAND_PREFIX_RE.match(candidate):
            raise ControlInputError(
                f"{path} contains command-like text; executables are server-owned"
            )


def _safe_object(value: object, *, path: str) -> dict[str, JsonValue]:
    if type(value) is not dict:
        raise ControlInputError(f"{path} must be a JSON object")
    try:
        safe = json_safe(value, path=path)
    except DeviceContractError as exc:
        raise ControlInputError(str(exc)) from exc
    assert isinstance(safe, dict)
    _reject_forbidden_keys(safe, path=path)
    return safe


def _request_object(value: object) -> dict[str, Any]:
    safe = _safe_object(value, path="request")
    return safe


def _qasm(value: object, *, path: str) -> str:
    if type(value) is not str or not value.strip():
        raise ControlInputError(f"{path} must be a non-empty string")
    if len(value.encode("utf-8")) > MAX_QASM_BYTES:
        raise ControlInputError(f"{path} exceeds the {MAX_QASM_BYTES}-byte limit")
    return value


def _qubits(value: object, *, path: str) -> tuple[int, ...]:
    if type(value) is not list:
        raise ControlInputError(f"{path} must be a JSON array")
    return tuple(value)


def _qasm_readout_qubits(
    qasm: str,
    selected: tuple[int, ...] | None,
    *,
    path: str,
) -> tuple[int, ...]:
    circuit = parse_qasm(qasm)
    qubits = tuple(range(circuit.n_qubits)) if selected is None else selected
    if type(qubits) is not tuple or not qubits:
        raise ControlInputError(f"{path} must contain at least one qubit")
    if any(type(qubit) is not int or qubit < 0 for qubit in qubits) or len(set(qubits)) != len(
        qubits
    ):
        raise ControlInputError(f"{path} must contain unique non-negative integers")
    outside = sorted(qubit for qubit in qubits if qubit >= circuit.n_qubits)
    if outside:
        raise ControlInputError(
            f"{path} contains qubits outside the QASM declaration: {outside}; "
            f"declared=0..{circuit.n_qubits - 1}"
        )
    measured = circuit.lower().measured_qubits
    if not measured:
        raise ControlInputError("request QASM must contain at least one measurement")
    missing = sorted(set(measured) - set(qubits))
    if missing:
        raise ControlInputError(f"{path} must reserve every QASM-measured qubit; missing {missing}")
    return qubits


def _extras(value: object) -> dict[str, JsonValue]:
    safe = _safe_object(value, path="request.extras")
    collisions = sorted(set(safe) & _RESERVED_EXTRAS)
    if collisions:
        raise ControlInputError(f"request.extras cannot override reserved fields {collisions}")
    unsupported = sorted(set(safe) - _ALLOWED_EXTRA_KEYS)
    if unsupported:
        raise ControlInputError(
            "request.extras has unsupported fields "
            f"{unsupported}; use plugin_parameters for declared adapter options"
        )
    _validate_extra_shapes(safe)
    return safe


def _bounded_object(value: JsonValue, *, path: str) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise ControlInputError(f"{path} must be a JSON object")
    if len(value) > _MAX_EXTRA_ITEMS:
        raise ControlInputError(f"{path} exceeds {_MAX_EXTRA_ITEMS} entries")
    return value


def _finite_number(value: JsonValue, *, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ControlInputError(f"{path} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise ControlInputError(f"{path} must be a finite number")
    return number


def _opaque_option_id(value: JsonValue, *, path: str) -> None:
    if not isinstance(value, str) or not _OPAQUE_ID_RE.fullmatch(value):
        raise ControlInputError(
            f"{path} must be an opaque id matching [A-Za-z0-9][A-Za-z0-9_.-]{{0,127}}"
        )


def _validate_extra_shapes(extras: dict[str, JsonValue]) -> None:
    for key, value in extras.items():
        path = f"request.extras.{key}"
        if key in {"experiment_model", "readout_source"}:
            _opaque_option_id(value, path=path)
        elif key == "point_delay_s":
            delay = _finite_number(value, path=path)
            if not 0.0 <= delay <= 3_600.0:
                raise ControlInputError(f"{path} must be between 0 and 3600 seconds")
        elif key in {"model_parameters", "overrides"}:
            values = _bounded_object(value, path=path)
            for name, item in values.items():
                if not name or len(name) > 128:
                    raise ControlInputError(f"{path} keys must be 1..128 characters")
                _finite_number(item, path=f"{path}.{name}")
        elif key == "plugin_parameters":
            _bounded_object(value, path=path)
        elif key == "sequence":
            sequence = _bounded_object(value, path=path)
            if "qasm" in sequence:
                raise ControlInputError(
                    f"{path}.qasm is forbidden; program.source is the only program truth"
                )
            _exact_fields(
                sequence,
                path=path,
                allowed=frozenset({"blocks", "qubits"}),
                required=frozenset({"blocks", "qubits"}),
            )
            blocks = sequence["blocks"]
            qubits = sequence["qubits"]
            if not isinstance(blocks, list) or not blocks:
                raise ControlInputError(f"{path}.blocks must be a non-empty JSON array")
            if (
                not isinstance(qubits, list)
                or not qubits
                or any(type(qubit) is not int or qubit < 0 for qubit in qubits)
                or len(set(qubits)) != len(qubits)
            ):
                raise ControlInputError(f"{path}.qubits must contain unique non-negative integers")
            try:
                SequenceConfig.from_dict({**sequence, "qasm": "qubit[1] q;"})
            except (TypeError, ValueError) as exc:
                raise ControlInputError(f"{path} is invalid: {exc}") from exc


def _require_qasm_sequence_binding(qasm: str, extras: dict[str, JsonValue]) -> None:
    sequence = extras.get("sequence")
    if not isinstance(sequence, dict):
        return
    blocks = sequence.get("blocks")
    assert isinstance(blocks, list)
    gate_blocks = [
        block
        for block in blocks
        if isinstance(block, dict) and block.get("block_id") == "gate_operation"
    ]
    if len(gate_blocks) != 1 or gate_blocks[0].get("enabled", True) is not True:
        raise ControlInputError(
            "a QASM sequence must contain exactly one enabled gate_operation block; "
            "otherwise the formally bound program would not execute"
        )
    qubits = sequence.get("qubits")
    assert isinstance(qubits, list)
    measured = parse_qasm(qasm).lower().measured_qubits
    if tuple(qubits) != measured:
        raise ControlInputError(
            "QASM sequence qubits must exactly equal the program's measured qubits "
            f"{list(measured)}, got {qubits}"
        )


def _encode_extras(value: object) -> tuple[dict[str, JsonValue], str]:
    safe = _extras(value)
    encoded = json.dumps(
        safe,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return safe, encoded


def _decode_extras(encoded: str) -> dict[str, JsonValue]:
    value = json.loads(encoded)
    assert isinstance(value, dict)
    return value


def _run_config(
    *,
    profile_id: Any,
    adapter: Any,
    axes: tuple[ScanAxis, ...],
    shots: Any,
    qubits: tuple[int, ...],
    seed: Any,
    analysis: Any,
    label: Any,
    extras: dict[str, JsonValue],
) -> RunConfig:
    try:
        return RunConfig(
            profile_id=profile_id,
            adapter=adapter,
            axes=axes,
            shots=shots,
            qubits=qubits,
            seed=seed,
            analysis=analysis,
            label=label,
            extras=extras,
        )
    except ConfigError as exc:
        raise ControlInputError(str(exc)) from exc


@dataclass(frozen=True, slots=True)
class QasmRunRequest:
    """A genuine one-shot QASM request; no synthetic scan axis is inserted."""

    schema: str
    qasm: str
    profile_id: str
    adapter: str
    shots: int = 100
    qubits: tuple[int, ...] | None = None
    seed: int | None = None
    analysis: str = "snapshot"
    label: str = "qasm-run"
    extras: dict[str, JsonValue] = field(default_factory=dict)
    _extras_json: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if self.schema != QASM_RUN_SCHEMA:
            raise ControlInputError(f"schema must be {QASM_RUN_SCHEMA!r}")
        object.__setattr__(self, "qasm", _qasm(self.qasm, path="request.qasm"))
        if self.qubits is not None and type(self.qubits) is not tuple:
            raise ControlInputError("qubits must be a tuple or null in the typed request")
        object.__setattr__(
            self,
            "qubits",
            _qasm_readout_qubits(self.qasm, self.qubits, path="request.qubits"),
        )
        safe_extras, encoded_extras = _encode_extras(self.extras)
        _require_qasm_sequence_binding(self.qasm, safe_extras)
        object.__setattr__(self, "extras", safe_extras)
        object.__setattr__(self, "_extras_json", encoded_extras)
        self.to_run_config()

    @classmethod
    def from_dict(cls, payload: object) -> "QasmRunRequest":
        request = _request_object(payload)
        allowed = _COMMON_FIELDS | {"qasm"}
        request = _exact_fields(
            request,
            path="request",
            allowed=allowed,
            required=frozenset({"schema", "qasm", "profile_id", "adapter"}),
        )
        return cls(
            schema=request["schema"],
            qasm=request["qasm"],
            profile_id=request["profile_id"],
            adapter=request["adapter"],
            shots=request.get("shots", 100),
            qubits=(
                _qubits(request["qubits"], path="request.qubits") if "qubits" in request else None
            ),
            seed=request.get("seed"),
            analysis=request.get("analysis", "snapshot"),
            label=request.get("label", "qasm-run"),
            extras=request.get("extras", {}),
        )

    def to_run_config(self) -> RunConfig:
        assert isinstance(self.qubits, tuple)
        extras = _decode_extras(self._extras_json)
        extras.update(
            {
                "qasm": self.qasm,
                "profile": self.profile_id,
                "control_program_kind": "qasm",
                "control_request_schema": self.schema,
            }
        )
        return _run_config(
            profile_id=self.profile_id,
            adapter=self.adapter,
            axes=(),
            shots=self.shots,
            qubits=self.qubits,
            seed=self.seed,
            analysis=self.analysis,
            label=self.label,
            extras=extras,
        )

    def to_dict(self) -> dict[str, Any]:
        assert isinstance(self.qubits, tuple)
        return {
            "schema": self.schema,
            "qasm": self.qasm,
            "profile_id": self.profile_id,
            "adapter": self.adapter,
            "shots": self.shots,
            "qubits": list(self.qubits),
            "seed": self.seed,
            "analysis": self.analysis,
            "label": self.label,
            "extras": _decode_extras(self._extras_json),
        }

    def sha256(self) -> str:
        return sha256_of(self.to_dict())


@dataclass(frozen=True, slots=True)
class ScanRunRequest:
    """A parameter scan over QASM or a server-installed opaque program id."""

    schema: str
    profile_id: str
    adapter: str
    program_kind: str
    program_source: str | None
    axes: tuple[ScanAxis, ...]
    shots: int = 100
    qubits: tuple[int, ...] | None = None
    seed: int | None = None
    analysis: str = "rabi"
    label: str = "scan-run"
    extras: dict[str, JsonValue] = field(default_factory=dict)
    _extras_json: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if self.schema != SCAN_RUN_SCHEMA:
            raise ControlInputError(f"schema must be {SCAN_RUN_SCHEMA!r}")
        if type(self.program_kind) is not str or self.program_kind not in {
            "qasm",
            "backend_ref",
            "installed_script",
            "none",
        }:
            raise ControlInputError(
                "program.kind must be one of ['backend_ref', 'installed_script', 'none', 'qasm']"
            )
        source = self.program_source
        if self.program_kind == "none":
            if source is not None:
                raise ControlInputError("program kind 'none' must not contain source")
        elif self.program_kind == "qasm":
            object.__setattr__(self, "program_source", _qasm(source, path="request.program.source"))
        elif type(source) is not str or not _OPAQUE_ID_RE.fullmatch(source):
            raise ControlInputError(
                f"program kind {self.program_kind!r} source must be an opaque id matching "
                "[A-Za-z0-9][A-Za-z0-9_.-]{0,127}"
            )
        if self.program_kind == "installed_script" and source != self.adapter:
            raise ControlInputError(
                "program kind 'installed_script' source must exactly match adapter"
            )
        if type(self.axes) is not tuple or not self.axes:
            raise ControlInputError("axes must be a non-empty tuple in the typed request")
        if any(not isinstance(axis, ScanAxis) for axis in self.axes):
            raise ControlInputError("axes must contain only ScanAxis values")
        addresses = [axis.address for axis in self.axes]
        if len(set(addresses)) != len(addresses):
            raise ControlInputError("scan axes must have unique block.param addresses")
        if self.qubits is not None and type(self.qubits) is not tuple:
            raise ControlInputError("qubits must be a tuple or null in the typed request")
        if self.program_kind == "qasm":
            assert self.program_source is not None
            object.__setattr__(
                self,
                "qubits",
                _qasm_readout_qubits(
                    self.program_source,
                    self.qubits,
                    path="request.qubits",
                ),
            )
        elif self.qubits is None:
            object.__setattr__(self, "qubits", (0,))
        safe_extras, encoded_extras = _encode_extras(self.extras)
        if self.program_kind == "qasm":
            assert self.program_source is not None
            _require_qasm_sequence_binding(self.program_source, safe_extras)
        object.__setattr__(self, "extras", safe_extras)
        object.__setattr__(self, "_extras_json", encoded_extras)
        self.to_run_config()

    @classmethod
    def from_dict(cls, payload: object) -> "ScanRunRequest":
        request = _request_object(payload)
        allowed = _COMMON_FIELDS | {"program", "axes"}
        request = _exact_fields(
            request,
            path="request",
            allowed=allowed,
            required=frozenset({"schema", "profile_id", "adapter", "program", "axes"}),
        )
        kind, source = _program(request["program"])
        return cls(
            schema=request["schema"],
            profile_id=request["profile_id"],
            adapter=request["adapter"],
            program_kind=kind,
            program_source=source,
            axes=_axes(request["axes"]),
            shots=request.get("shots", 100),
            qubits=(
                _qubits(request["qubits"], path="request.qubits") if "qubits" in request else None
            ),
            seed=request.get("seed"),
            analysis=request.get("analysis", "rabi"),
            label=request.get("label", "scan-run"),
            extras=request.get("extras", {}),
        )

    def to_run_config(self) -> RunConfig:
        assert isinstance(self.qubits, tuple)
        extras = _decode_extras(self._extras_json)
        extras.update(
            {
                "profile": self.profile_id,
                "control_program_kind": self.program_kind,
                "control_request_schema": self.schema,
            }
        )
        if self.program_kind != "none":
            assert self.program_source is not None
            extras[self.program_kind] = self.program_source
        return _run_config(
            profile_id=self.profile_id,
            adapter=self.adapter,
            axes=self.axes,
            shots=self.shots,
            qubits=self.qubits,
            seed=self.seed,
            analysis=self.analysis,
            label=self.label,
            extras=extras,
        )

    def to_dict(self) -> dict[str, Any]:
        assert isinstance(self.qubits, tuple)
        program: dict[str, Any] = {"kind": self.program_kind}
        if self.program_source is not None:
            program["source"] = self.program_source
        return {
            "schema": self.schema,
            "profile_id": self.profile_id,
            "adapter": self.adapter,
            "program": program,
            "axes": [_axis_dict(axis) for axis in self.axes],
            "shots": self.shots,
            "qubits": list(self.qubits),
            "seed": self.seed,
            "analysis": self.analysis,
            "label": self.label,
            "extras": _decode_extras(self._extras_json),
        }

    def sha256(self) -> str:
        return sha256_of(self.to_dict())


def _program(value: object) -> tuple[str, str | None]:
    if type(value) is not dict:
        raise ControlInputError("request.program must be a JSON object")
    kind = value.get("kind")
    if type(kind) is not str or kind not in {
        "backend_ref",
        "installed_script",
        "none",
        "qasm",
    }:
        raise ControlInputError(
            "program.kind must be one of ['backend_ref', 'installed_script', 'none', 'qasm']"
        )
    if kind == "none" and "source" in value:
        raise ControlInputError("program kind 'none' must not contain source")
    allowed = frozenset({"kind"}) if kind == "none" else frozenset({"kind", "source"})
    required = allowed
    program = _exact_fields(
        value,
        path="request.program",
        allowed=allowed,
        required=required,
    )
    return program["kind"], program.get("source")


def _axes(value: object) -> tuple[ScanAxis, ...]:
    if type(value) is not list or not value:
        raise ControlInputError("request.axes must be a non-empty JSON array")
    result: list[ScanAxis] = []
    for index, raw_axis in enumerate(value):
        path = f"request.axes[{index}]"
        axis = _exact_fields(
            raw_axis,
            path=path,
            allowed=frozenset({"block", "param", "linear", "explicit"}),
            required=frozenset({"block", "param"}),
        )
        has_linear = "linear" in axis
        has_explicit = "explicit" in axis
        if has_linear == has_explicit:
            raise ControlInputError(f"{path} must contain exactly one of linear or explicit")
        try:
            if has_linear:
                linear = _exact_fields(
                    axis["linear"],
                    path=f"{path}.linear",
                    allowed=frozenset({"start", "stop", "points"}),
                    required=frozenset({"start", "stop", "points"}),
                )
                parsed = ScanAxis(
                    block=axis["block"],
                    param=axis["param"],
                    start=linear["start"],
                    stop=linear["stop"],
                    points=linear["points"],
                )
            else:
                explicit = _exact_fields(
                    axis["explicit"],
                    path=f"{path}.explicit",
                    allowed=frozenset({"values"}),
                    required=frozenset({"values"}),
                )
                values = explicit["values"]
                if type(values) is not list:
                    raise ControlInputError(f"{path}.explicit.values must be a JSON array")
                parsed = ScanAxis.from_values(
                    block=axis["block"],
                    param=axis["param"],
                    values=tuple(values),
                )
        except ConfigError as exc:
            raise ControlInputError(str(exc)) from exc
        result.append(parsed)
    addresses = [axis.address for axis in result]
    if len(set(addresses)) != len(addresses):
        raise ControlInputError("request.axes contains a duplicate block.param address")
    return tuple(result)


def _axis_dict(axis: ScanAxis) -> dict[str, Any]:
    payload: dict[str, Any] = {"block": axis.block, "param": axis.param}
    if axis.explicit_values is not None:
        payload["explicit"] = {"values": list(axis.explicit_values)}
    else:
        payload["linear"] = {
            "start": axis.start,
            "stop": axis.stop,
            "points": axis.points,
        }
    return payload
