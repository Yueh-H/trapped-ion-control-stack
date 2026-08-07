"""執行設定與結果。"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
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
    """一條掃描軸。"""

    block: str
    param: str
    start: float
    stop: float
    points: int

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
        if self.points > 1 and self.start == self.stop:
            raise ConfigError(f"axis {self.block}.{self.param} spans zero range over {self.points} points")

    def values(self) -> list[float]:
        if self.points == 1:
            return [self.start]
        step = (self.stop - self.start) / (self.points - 1)
        return [self.start + step * i for i in range(self.points)]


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
        if not self.axes:
            raise ConfigError("a run needs at least one scan axis")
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
        return asdict(self)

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
