"""執行期遙測：live point 與生命週期事件。

**這個模組修的是一個具體的 bug。**

在一個常見的實作裡，逐點資料被寫進一塊全域共用的看板，而「這批點屬於哪次執行」
靠的是「當下看板上那個 run id 欄位是什麼值」。這是隱式綁定：只要兩次執行的
邊界稍有重疊——上一次還在收尾、下一次已經開始——資料就會歸錯人，
而且不會有任何錯誤訊息。

這裡的修法沒有任何巧妙之處：``run_id`` 是 ``LivePoint`` 的必填欄位。
一個不知道自己屬於誰的資料點，在型別上無法被建構出來。
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import Any

from .ids import RunId


class Phase(enum.Enum):
    CREATED = "created"
    PREPARING = "preparing"
    PREPARED = "prepared"
    RUNNING = "running"
    FINALIZING = "finalizing"
    FINALIZED = "finalized"

    def __str__(self) -> str:
        return self.value


class Outcome(enum.Enum):
    PENDING = ""
    COMPLETED = "completed"
    INTERRUPTED = "interrupted"
    FAILED = "failed"

    def __str__(self) -> str:
        return self.value


class TerminalState(enum.Enum):
    """執行的最終狀態。單向、不可逆。"""

    COMPLETED = "completed"
    INTERRUPTED = "interrupted"
    FAILED = "failed"

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class LivePoint:
    """掃描過程中的一個資料點。

    ``run_id`` 是必填的第一個欄位，這不是風格選擇。
    """

    run_id: RunId
    index: int
    x: float
    y: float
    shots: int
    counts: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        if self.index < 0:
            raise ValueError("point index must be non-negative")
        if self.shots <= 0:
            raise ValueError("shots must be positive")
        if self.counts and sum(self.counts) != self.shots:
            # count-sum gate：讀出的總數對不上請求的 shots，就是資料有問題。
            raise ValueError(f"count sum {sum(self.counts)} != shots {self.shots}")

    def to_event(self) -> dict[str, Any]:
        return {
            "type": "point",
            "run_id": str(self.run_id),
            "index": self.index,
            "x": self.x,
            "y": self.y,
            "shots": self.shots,
        }


@dataclass(frozen=True, slots=True)
class LifecycleEvent:
    """生命週期轉移。``state_rev`` 單調遞增，讓消費者能偵測遺漏的事件。"""

    run_id: RunId
    phase: Phase
    outcome: Outcome
    state_rev: int
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def is_terminal(self) -> bool:
        """只有 FINALIZED 算數。

        注意 outcome 為 INTERRUPTED/FAILED **不等於**可以收尾——
        執行可能還在寫 partial 資料。收尾的唯一信號是 phase 走到 FINALIZED。
        """
        return self.phase is Phase.FINALIZED

    def to_event(self) -> dict[str, Any]:
        return {
            "type": "lifecycle",
            "run_id": str(self.run_id),
            "phase": self.phase.value,
            "outcome": self.outcome.value,
            "state_rev": self.state_rev,
            "detail": self.detail,
        }
