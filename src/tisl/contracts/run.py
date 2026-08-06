"""執行設定與結果。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from .evidence import EvidenceBundle, sha256_of
from .ids import RunId
from .telemetry import TerminalState


class ConfigError(ValueError):
    """設定不合法。在提交之前擋下來，不要讓它跑到一半才死。"""


@dataclass(frozen=True, slots=True)
class ScanAxis:
    """一條掃描軸。"""

    block: str
    param: str
    start: float
    stop: float
    points: int

    def __post_init__(self) -> None:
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
        if not self.axes:
            raise ConfigError("a run needs at least one scan axis")
        if self.shots <= 0:
            raise ConfigError("shots must be positive")
        if not self.qubits:
            raise ConfigError("a run needs at least one qubit")
        if len(set(self.qubits)) != len(self.qubits):
            raise ConfigError(f"duplicate qubits in {self.qubits}")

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
