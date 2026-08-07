"""Data contracts for extensible experiment sequences.

The compiler discovers block implementations, but API/UI/execution exchange only
these immutable data objects.  A block implementation may change without changing
the sequence document or scan-axis contract.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

from .schedule import SWEEPABLE_PULSE_FIELDS

_ID = re.compile(r"^[a-z][a-z0-9_]*$")


class SequenceContractError(ValueError):
    """A block schema or sequence request is malformed."""


@dataclass(frozen=True, slots=True)
class BlockParameterSpec:
    """One numeric parameter exposed by a sequence block."""

    parameter_id: str
    label: str
    unit: str
    default: float | None
    minimum: float | None = None
    maximum: float | None = None
    step: float | None = None
    description: str = ""

    def __post_init__(self) -> None:
        if self.parameter_id not in SWEEPABLE_PULSE_FIELDS:
            raise SequenceContractError(
                f"block parameter {self.parameter_id!r} is not a sweepable pulse field; "
                f"known={list(SWEEPABLE_PULSE_FIELDS)}"
            )
        if not self.label.strip():
            raise SequenceContractError(f"{self.parameter_id}: label is required")
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise SequenceContractError(f"{self.parameter_id}: minimum exceeds maximum")
        if self.step is not None and self.step <= 0:
            raise SequenceContractError(f"{self.parameter_id}: step must be positive")
        if self.default is not None:
            self.validate(self.default)

    def validate(self, value: float) -> float:
        number = float(value)
        if not math.isfinite(number):
            raise SequenceContractError(
                f"{self.parameter_id} must be finite, got {number}"
            )
        if self.minimum is not None and number < self.minimum:
            raise SequenceContractError(
                f"{self.parameter_id}={number} is below minimum {self.minimum}"
            )
        if self.maximum is not None and number > self.maximum:
            raise SequenceContractError(
                f"{self.parameter_id}={number} exceeds maximum {self.maximum}"
            )
        return number

    def to_dict(self) -> dict[str, Any]:
        return {
            "parameter_id": self.parameter_id,
            "label": self.label,
            "unit": self.unit,
            "default": self.default,
            "minimum": self.minimum,
            "maximum": self.maximum,
            "step": self.step,
            "description": self.description,
        }


@dataclass(frozen=True, slots=True)
class BlockSpec:
    """Discoverable metadata for one block implementation."""

    block_id: str
    label: str
    description: str
    parameters: tuple[BlockParameterSpec, ...]
    required_roles: tuple[str, ...] = ()
    default_order: int = 100
    include_in_default: bool = False
    category: str = "control"

    def __post_init__(self) -> None:
        if not _ID.fullmatch(self.block_id):
            raise SequenceContractError(f"invalid block id {self.block_id!r}")
        if not self.label.strip() or not self.description.strip():
            raise SequenceContractError(f"{self.block_id}: label and description are required")
        ids = [item.parameter_id for item in self.parameters]
        if not ids or len(ids) != len(set(ids)):
            raise SequenceContractError(
                f"{self.block_id}: parameters must be non-empty and unique, got {ids}"
            )
        if any(not role.strip() for role in self.required_roles):
            raise SequenceContractError(f"{self.block_id}: required roles cannot be empty")

    def parameter(self, parameter_id: str) -> BlockParameterSpec:
        for item in self.parameters:
            if item.parameter_id == parameter_id:
                return item
        raise SequenceContractError(
            f"{self.block_id}: unknown parameter {parameter_id!r}; "
            f"available={[item.parameter_id for item in self.parameters]}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "block_id": self.block_id,
            "label": self.label,
            "description": self.description,
            "parameters": [item.to_dict() for item in self.parameters],
            "required_roles": list(self.required_roles),
            "default_order": self.default_order,
            "include_in_default": self.include_in_default,
            "category": self.category,
        }


@dataclass(frozen=True, slots=True)
class BlockRequest:
    """One block instance in an ordered sequence."""

    block_id: str
    instance_id: str
    enabled: bool = True
    parameters: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not _ID.fullmatch(self.block_id):
            raise SequenceContractError(f"invalid block id {self.block_id!r}")
        if not _ID.fullmatch(self.instance_id):
            raise SequenceContractError(f"invalid block instance id {self.instance_id!r}")
        parameters: dict[str, float] = {}
        for key, value in self.parameters.items():
            number = float(value)
            if not math.isfinite(number):
                raise SequenceContractError(
                    f"{self.instance_id}.{key} must be finite, got {number}"
                )
            parameters[str(key)] = number
        object.__setattr__(self, "parameters", parameters)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> BlockRequest:
        if not isinstance(payload, dict):
            raise SequenceContractError("each sequence block must be a JSON object")
        block_id = str(payload.get("block_id", ""))
        enabled = payload.get("enabled", True)
        if not isinstance(enabled, bool):
            raise SequenceContractError(
                f"{block_id or 'sequence block'}: enabled must be a JSON boolean"
            )
        parameters = payload.get("parameters", {})
        if not isinstance(parameters, dict):
            raise SequenceContractError(
                f"{block_id or 'sequence block'}: parameters must be a JSON object"
            )
        return cls(
            block_id=block_id,
            instance_id=str(payload.get("instance_id") or block_id),
            enabled=enabled,
            parameters=parameters,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "block_id": self.block_id,
            "instance_id": self.instance_id,
            "enabled": self.enabled,
            "parameters": dict(sorted(self.parameters.items())),
        }


@dataclass(frozen=True, slots=True)
class SequenceConfig:
    """Ordered block instances plus the circuit used by the gate block."""

    blocks: tuple[BlockRequest, ...]
    qasm: str
    qubits: tuple[int, ...]

    def __post_init__(self) -> None:
        if not self.blocks:
            raise SequenceContractError("a sequence needs at least one block")
        instances = [block.instance_id for block in self.blocks]
        if len(instances) != len(set(instances)):
            raise SequenceContractError(f"duplicate block instance ids: {instances}")
        if not self.qasm.strip():
            raise SequenceContractError("sequence qasm is required")
        if not self.qubits or any(q < 0 for q in self.qubits) or len(set(self.qubits)) != len(self.qubits):
            raise SequenceContractError(f"qubits must be unique non-negative indices, got {self.qubits}")

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> SequenceConfig:
        if not isinstance(payload, dict):
            raise SequenceContractError("sequence must be a JSON object")
        blocks = payload.get("blocks")
        if not isinstance(blocks, list):
            raise SequenceContractError("sequence.blocks must be a JSON array")
        qubits = payload.get("qubits", [0])
        if not isinstance(qubits, list):
            raise SequenceContractError("sequence.qubits must be a JSON array")
        return cls(
            blocks=tuple(BlockRequest.from_dict(item) for item in blocks),
            qasm=str(payload.get("qasm", "")),
            qubits=tuple(int(q) for q in qubits),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "blocks": [block.to_dict() for block in self.blocks],
            "qasm": self.qasm,
            "qubits": list(self.qubits),
        }
