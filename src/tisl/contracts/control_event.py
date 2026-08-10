"""Versioned events emitted by the two control-script entry points.

Scientific data, lifecycle state, operational observations, and the terminal
result share one envelope so JSONL, ARTIQ datasets, and embedding callbacks see
the same ordered stream.  The payload remains extensible; the envelope itself
is strict and dependency-free.
"""

from __future__ import annotations

import enum
import math
from dataclasses import dataclass
from typing import Any

from .device_api import DeviceContractError, JsonValue, json_safe


CONTROL_EVENT_SCHEMA = "tisl.control-event/v1"


class ControlEventError(ValueError):
    """A producer attempted to publish an invalid control event."""


class ControlStage(enum.Enum):
    BEFORE = "before"
    DURING = "during"
    AFTER = "after"


@dataclass(frozen=True, slots=True)
class ControlEvent:
    schema: str
    sequence: int
    emitted_at_s: float
    stage: ControlStage
    kind: str
    run_id: str | None
    payload: dict[str, JsonValue]

    def __post_init__(self) -> None:
        if self.schema != CONTROL_EVENT_SCHEMA:
            raise ControlEventError(f"unsupported control event schema {self.schema!r}")
        if type(self.sequence) is not int or self.sequence < 1:
            raise ControlEventError("control event sequence must be a positive integer")
        if (
            isinstance(self.emitted_at_s, bool)
            or not isinstance(self.emitted_at_s, (int, float))
            or not math.isfinite(float(self.emitted_at_s))
            or float(self.emitted_at_s) < 0.0
        ):
            raise ControlEventError("emitted_at_s must be finite and non-negative")
        if type(self.stage) is not ControlStage:
            raise ControlEventError("stage must be a ControlStage")
        if type(self.kind) is not str or not self.kind.strip():
            raise ControlEventError("kind must be a non-empty string")
        if self.run_id is not None and (type(self.run_id) is not str or not self.run_id.strip()):
            raise ControlEventError("run_id must be a non-empty string or null")
        if type(self.payload) is not dict:
            raise ControlEventError("payload must be a JSON object")
        try:
            safe = json_safe(self.payload, path="control_event.payload")
        except DeviceContractError as exc:
            raise ControlEventError(str(exc)) from exc
        assert isinstance(safe, dict)
        object.__setattr__(self, "payload", safe)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "sequence": self.sequence,
            "emitted_at_s": float(self.emitted_at_s),
            "stage": self.stage.value,
            "type": self.kind,
            "run_id": self.run_id,
            "payload": self.payload,
        }


__all__ = [
    "CONTROL_EVENT_SCHEMA",
    "ControlEvent",
    "ControlEventError",
    "ControlStage",
]
