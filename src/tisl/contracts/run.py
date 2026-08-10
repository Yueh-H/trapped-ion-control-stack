"""執行設定與結果。"""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass, field
from typing import Any

from .device_api import DeviceContractError, json_safe
from .evidence import EvidenceBundle, sha256_of
from .ids import RunId
from .telemetry import TerminalState


class ConfigError(ValueError):
    """設定不合法。在提交之前擋下來，不要讓它跑到一半才死。"""


MAX_RUN_QUBITS = 12


@dataclass(frozen=True, slots=True)
class ScanAxis:
    """一條掃描軸。

    The original public form is a linear ``start/stop/points`` grid.  The
    optional ``explicit_values`` form is additive and keeps the same address
    and point-count contract, so adapters can consume both through
    :meth:`values` without learning a second axis type.
    """

    block: str
    param: str
    start: float
    stop: float
    points: int
    explicit_values: tuple[float, ...] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.block, str) or not self.block.strip():
            raise ConfigError("axis block must be a non-empty string")
        if not isinstance(self.param, str) or not self.param.strip():
            raise ConfigError("axis param must be a non-empty string")
        for name, value in (("start", self.start), ("stop", self.stop)):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ConfigError(f"axis {self.block}.{self.param} {name} must be numeric")
            try:
                number = float(value)
            except (OverflowError, ValueError) as exc:
                raise ConfigError(
                    f"axis {self.block}.{self.param} {name} must be finite"
                ) from exc
            if not math.isfinite(number):
                raise ConfigError(f"axis {self.block}.{self.param} {name} must be finite")
        if type(self.points) is not int:
            raise ConfigError(f"axis {self.block}.{self.param} points must be an integer")
        if self.points < 1:
            raise ConfigError(f"axis {self.block}.{self.param} needs at least 1 point")
        if self.explicit_values is not None:
            if not isinstance(self.explicit_values, (list, tuple)) or not self.explicit_values:
                raise ConfigError(
                    f"axis {self.block}.{self.param} explicit_values must be a non-empty array"
                )
            values: list[float] = []
            for index, value in enumerate(self.explicit_values):
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ConfigError(
                        f"axis {self.block}.{self.param} explicit_values[{index}] "
                        "must be numeric"
                    )
                number = float(value)
                if not math.isfinite(number):
                    raise ConfigError(
                        f"axis {self.block}.{self.param} explicit_values[{index}] "
                        "must be finite"
                    )
                values.append(number)
            if len(values) != self.points:
                raise ConfigError(
                    f"axis {self.block}.{self.param} explicit_values length "
                    f"{len(values)} != points {self.points}"
                )
            if len(set(values)) != len(values):
                raise ConfigError(
                    f"axis {self.block}.{self.param} explicit_values must be unique"
                )
            if float(self.start) != values[0] or float(self.stop) != values[-1]:
                raise ConfigError(
                    f"axis {self.block}.{self.param} start/stop must match the first/last "
                    "explicit value"
                )
            object.__setattr__(self, "explicit_values", tuple(values))
        elif self.points > 1 and self.start == self.stop:
            raise ConfigError(f"axis {self.block}.{self.param} spans zero range over {self.points} points")

    def values(self) -> list[float]:
        if self.explicit_values is not None:
            return list(self.explicit_values)
        if self.points == 1:
            return [float(self.start)]
        step = (float(self.stop) - float(self.start)) / (self.points - 1)
        return [float(self.start) + step * i for i in range(self.points)]

    @classmethod
    def from_values(
        cls,
        block: str,
        param: str,
        values: tuple[float, ...],
    ) -> "ScanAxis":
        if type(values) is not tuple or not values:
            raise ConfigError("explicit scan values must be a non-empty tuple")
        return cls(
            block=block,
            param=param,
            start=values[0],
            stop=values[-1],
            points=len(values),
            explicit_values=values,
        )

    @classmethod
    def from_dict(cls, payload: object) -> "ScanAxis":
        """Reconstruct either compact explicit or canonical persisted form."""

        if type(payload) is not dict:
            raise ConfigError("scan axis must be a JSON object")
        allowed = {"block", "param", "start", "stop", "points", "explicit_values"}
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ConfigError(f"scan axis has unknown fields {unknown}")
        missing_identity = sorted({"block", "param"} - set(payload))
        if missing_identity:
            raise ConfigError(f"scan axis is missing fields {missing_identity}")
        has_grid = [name in payload for name in ("start", "stop", "points")]
        explicit = payload.get("explicit_values")
        if explicit is not None:
            if not isinstance(explicit, (list, tuple)):
                raise ConfigError("axis explicit_values must be a non-empty array")
            if any(has_grid) and not all(has_grid):
                raise ConfigError(
                    "explicit scan axis must provide all or none of start/stop/points"
                )
            if all(has_grid):
                return cls(
                    block=payload["block"],
                    param=payload["param"],
                    start=payload["start"],
                    stop=payload["stop"],
                    points=payload["points"],
                    explicit_values=tuple(explicit),
                )
            return cls.from_values(
                block=payload["block"],
                param=payload["param"],
                values=tuple(explicit),
            )
        if not all(has_grid):
            raise ConfigError(
                "linear scan axis requires start, stop, and points"
            )
        return cls(
            block=payload["block"],
            param=payload["param"],
            start=payload["start"],
            stop=payload["stop"],
            points=payload["points"],
        )

    @property
    def address(self) -> str:
        return f"{self.block}.{self.param}"

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "block": self.block,
            "param": self.param,
            "start": self.start,
            "stop": self.stop,
            "points": self.points,
        }
        if self.explicit_values is not None:
            payload["explicit_values"] = self.explicit_values
        return payload


@dataclass(frozen=True, slots=True)
class RunConfig:
    """一次執行的完整輸入。

    ``effective_config_sha256`` 由這裡計算，並在**提交之前**寫進證據——
    這樣即使執行中途死掉，也留得下「我當時打算跑什麼」。
    """

    profile_id: str
    adapter: str
    axes: tuple[ScanAxis, ...]
    shots: int = 100
    qubits: tuple[int, ...] = (0,)
    seed: int | None = None
    analysis: str = "rabi"
    label: str = "run"
    extras: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("profile_id", "adapter", "analysis", "label"):
            value = getattr(self, name)
            if type(value) is not str or not value.strip():
                raise ConfigError(f"{name} must be a non-empty string")
        if type(self.axes) is not tuple or any(
            not isinstance(axis, ScanAxis) for axis in self.axes
        ):
            raise ConfigError("axes must be a tuple of ScanAxis values")
        if type(self.shots) is not int or self.shots <= 0:
            raise ConfigError("shots must be positive")
        if not self.qubits:
            raise ConfigError("a run needs at least one qubit")
        if len(self.qubits) > MAX_RUN_QUBITS:
            raise ConfigError(
                f"a run supports at most {MAX_RUN_QUBITS} qubits because dense joint "
                "readout grows as 2**n"
            )
        if len(set(self.qubits)) != len(self.qubits):
            raise ConfigError(f"duplicate qubits in {self.qubits}")
        if any(type(qubit) is not int or qubit < 0 for qubit in self.qubits):
            raise ConfigError("qubits must be non-negative integers")
        if self.seed is not None and (type(self.seed) is not int or self.seed < 0):
            raise ConfigError("seed must be a non-negative integer or null")
        if type(self.extras) is not dict:
            raise ConfigError("extras must be a JSON object")
        try:
            safe_extras = json_safe(self.extras, path="extras")
        except DeviceContractError as exc:
            raise ConfigError(str(exc)) from exc
        assert isinstance(safe_extras, dict)
        object.__setattr__(self, "extras", safe_extras)

    @property
    def total_points(self) -> int:
        total = 1
        for axis in self.axes:
            total *= axis.points
        return total

    @property
    def dimensionality(self) -> int:
        return len(self.axes)

    def to_dict(self) -> dict[str, Any]:
        # Keep the legacy linear-axis serialization byte-compatible by omitting
        # ``explicit_values`` when it is not used.  A zero-axis tuple denotes a
        # genuine one-shot execution and therefore still has one total point.
        return {
            "profile_id": self.profile_id,
            "adapter": self.adapter,
            "axes": tuple(axis.to_dict() for axis in self.axes),
            "shots": self.shots,
            "qubits": self.qubits,
            "seed": self.seed,
            "analysis": self.analysis,
            "label": self.label,
            "extras": copy.deepcopy(self.extras),
        }

    def sha256(self) -> str:
        return sha256_of(self.to_dict())


@dataclass(frozen=True, slots=True)
class RunResult:
    run_id: RunId
    terminal_state: TerminalState
    completed_points: int
    total_points: int
    evidence: EvidenceBundle
    fit: dict[str, float] = field(default_factory=dict)

    @property
    def is_partial(self) -> bool:
        return self.completed_points < self.total_points
