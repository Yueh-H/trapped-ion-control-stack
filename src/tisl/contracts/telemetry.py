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
import math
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
    ``counts`` 依 computational-basis outcome index 排列；單 qubit 因此固定為
    ``(count_0/dark, count_1/bright)``。每顆 qubit 的 marginal 則由
    ``per_qubit_counts`` 明確攜帶，不允許 consumer 從 aggregate ``y`` 猜測。
    ``per_qubit_photon_histograms`` 是另一種獨立 telemetry：tuple index 是
    photon count、值是落在該 bin 的 shot 數。0/1 outcome histogram 絕不能
    被 presentation layer 改名後冒充 photon histogram。
    """

    run_id: RunId
    index: int
    x: float
    y: float
    shots: int
    counts: tuple[int, ...] = ()
    readout_qubits: tuple[int, ...] = ()
    per_qubit_counts: tuple[tuple[int, int], ...] = ()
    per_qubit_photon_histograms: tuple[tuple[int, ...], ...] = ()
    photon_count_threshold: int | None = None
    coordinates: tuple[float, ...] = ()
    axis_addresses: tuple[str, ...] = ()
    acquired_at_s: float | None = None
    backend_sequence: int | None = None

    def __post_init__(self) -> None:
        if self.index < 0:
            raise ValueError("point index must be non-negative")
        if self.shots <= 0:
            raise ValueError("shots must be positive")
        if type(self.coordinates) is not tuple or any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
            for value in self.coordinates
        ):
            raise ValueError("coordinates must be a tuple of finite numeric values")
        if type(self.axis_addresses) is not tuple or any(
            type(address) is not str or not address.strip()
            for address in self.axis_addresses
        ):
            raise ValueError("axis_addresses must be a tuple of non-empty strings")
        if len(self.coordinates) != len(self.axis_addresses):
            raise ValueError("one axis address is required for every coordinate")
        if len(set(self.axis_addresses)) != len(self.axis_addresses):
            raise ValueError("axis addresses must be unique")
        if self.acquired_at_s is not None and (
            isinstance(self.acquired_at_s, bool)
            or not isinstance(self.acquired_at_s, (int, float))
            or not math.isfinite(float(self.acquired_at_s))
            or float(self.acquired_at_s) < 0.0
        ):
            raise ValueError("acquired_at_s must be finite and non-negative or null")
        if self.backend_sequence is not None and (
            type(self.backend_sequence) is not int or self.backend_sequence < 0
        ):
            raise ValueError("backend_sequence must be a non-negative integer or null")
        if self.counts and sum(self.counts) != self.shots:
            # count-sum gate：讀出的總數對不上請求的 shots，就是資料有問題。
            raise ValueError(f"count sum {sum(self.counts)} != shots {self.shots}")
        if self.counts and len(self.counts) & (len(self.counts) - 1):
            raise ValueError("outcome counts must contain 2**n computational-basis bins")
        if any(count < 0 for count in self.counts):
            raise ValueError("outcome counts must be non-negative")
        if bool(self.readout_qubits) != bool(self.per_qubit_counts):
            raise ValueError("readout_qubits and per_qubit_counts must be provided together")
        if len(self.readout_qubits) != len(self.per_qubit_counts):
            raise ValueError("one per_qubit_counts pair is required for every readout qubit")
        if self.per_qubit_photon_histograms and not self.readout_qubits:
            raise ValueError("photon histograms require typed readout qubits")
        if self.per_qubit_photon_histograms and (
            len(self.per_qubit_photon_histograms) != len(self.readout_qubits)
        ):
            raise ValueError("one photon histogram is required for every readout qubit")
        if self.photon_count_threshold is not None:
            if (isinstance(self.photon_count_threshold, bool)
                    or not isinstance(self.photon_count_threshold, int)
                    or self.photon_count_threshold < 0):
                raise ValueError("photon count threshold must be a non-negative integer")
            if not self.per_qubit_photon_histograms:
                raise ValueError("photon count threshold requires photon histograms")
        if len(set(self.readout_qubits)) != len(self.readout_qubits):
            raise ValueError("readout qubits must be unique")
        if self.counts and self.readout_qubits:
            expected_bins = 1 << len(self.readout_qubits)
            if len(self.counts) != expected_bins:
                raise ValueError(
                    f"raw outcome bin count {len(self.counts)} != 2**"
                    f"{len(self.readout_qubits)} ({expected_bins}) readout bins"
                )
        if any(qubit < 0 for qubit in self.readout_qubits):
            raise ValueError("readout qubits must be non-negative")
        for qubit, outcome_histogram in zip(
            self.readout_qubits, self.per_qubit_counts, strict=True,
        ):
            if len(outcome_histogram) != 2:
                raise ValueError(f"qubit {qubit}: histogram must contain outcomes 0 and 1")
            dark, bright = outcome_histogram
            if dark < 0 or bright < 0:
                raise ValueError(f"qubit {qubit}: histogram counts must be non-negative")
            if dark + bright != self.shots:
                raise ValueError(
                    f"qubit {qubit}: marginal count sum {dark + bright} != shots {self.shots}"
                )
        if self.counts and self.readout_qubits:
            for position, (qubit, reported) in enumerate(
                zip(self.readout_qubits, self.per_qubit_counts, strict=True)
            ):
                bright = sum(
                    frequency
                    for outcome, frequency in enumerate(self.counts)
                    if outcome & (1 << position)
                )
                derived = (self.shots - bright, bright)
                if reported != derived:
                    raise ValueError(
                        f"qubit {qubit}: reported marginal {reported} does not match "
                        f"computational-basis counts {derived} (readout order is LSB-first)"
                    )
        if self.per_qubit_photon_histograms:
            for position, (qubit, histogram) in enumerate(
                zip(self.readout_qubits, self.per_qubit_photon_histograms, strict=True)
            ):
                if not histogram:
                    raise ValueError(f"qubit {qubit}: photon histogram must not be empty")
                if len(histogram) > 4096:
                    raise ValueError(f"qubit {qubit}: photon histogram exceeds 4096 bins")
                if any(isinstance(value, bool) or not isinstance(value, int) or value < 0
                       for value in histogram):
                    raise ValueError(
                        f"qubit {qubit}: photon histogram counts must be non-negative integers"
                    )
                if sum(histogram) != self.shots:
                    raise ValueError(
                        f"qubit {qubit}: photon histogram sum {sum(histogram)} "
                        f"!= shots {self.shots}"
                    )
                if self.photon_count_threshold is not None:
                    threshold = self.photon_count_threshold
                    dark = sum(histogram[:threshold])
                    bright = sum(histogram[threshold:])
                    if (dark, bright) != self.per_qubit_counts[position]:
                        raise ValueError(
                            f"qubit {qubit}: thresholded photon histogram "
                            f"{(dark, bright)} does not match reported marginal "
                            f"{self.per_qubit_counts[position]}"
                        )

    def to_event(self) -> dict[str, Any]:
        per_qubit: list[dict[str, Any]] = []
        for position, (qubit, (dark, bright)) in enumerate(zip(
            self.readout_qubits, self.per_qubit_counts, strict=True,
        )):
            item: dict[str, Any] = {
                "qubit": qubit,
                "bright_count": bright,
                "probability": bright / self.shots,
                "histogram": {"0": dark, "1": bright},
            }
            if self.per_qubit_photon_histograms:
                photon_histogram = self.per_qubit_photon_histograms[position]
                item["mean_count"] = sum(
                    photon_count * frequency
                    for photon_count, frequency in enumerate(photon_histogram)
                ) / self.shots
                item["photon_histogram"] = {
                    str(photon_count): frequency
                    for photon_count, frequency in enumerate(photon_histogram)
                    if frequency
                }
            per_qubit.append(item)

        return {
            "type": "point",
            "run_id": str(self.run_id),
            "index": self.index,
            "x": self.x,
            "y": self.y,
            "coordinates": {
                address: value
                for address, value in zip(
                    self.axis_addresses, self.coordinates, strict=True,
                )
            },
            "acquired_at_s": self.acquired_at_s,
            "backend_sequence": self.backend_sequence,
            "shots": self.shots,
            "counts": list(self.counts),
            "readout_qubits": list(self.readout_qubits),
            "photon_count_threshold": self.photon_count_threshold,
            "per_qubit": per_qubit,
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
