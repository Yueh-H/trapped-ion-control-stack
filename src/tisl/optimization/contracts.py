"""Optimization 的公開資料契約。

這些型別只承載可序列化的結果；pass 不知道 service、device driver 或任何
特定廠商 API。時間欄位是觀測值，不能拿來做 deterministic replay 比對。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from ..contracts.circuit import NativeProgram

SCHEMA_VERSION = "1.0.0"


@dataclass(frozen=True, slots=True)
class PassContext:
    """傳給 pass 的穩定輸入；未來 stochastic pass 也必須只使用此 seed。"""

    seed: int


@runtime_checkable
class OptimizationPass(Protocol):
    """一個 deterministic、host-side 的 NativeProgram transformation。"""

    @property
    def pass_id(self) -> str: ...

    def apply(self, program: NativeProgram, context: PassContext) -> NativeProgram:
        ...


@dataclass(frozen=True, slots=True)
class PassTrace:
    pass_id: str
    before_operations: int
    after_operations: int
    changed: bool
    fidelity: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "pass_id": self.pass_id,
            "before_operations": self.before_operations,
            "after_operations": self.after_operations,
            "changed": self.changed,
            "fidelity": self.fidelity,
        }


@dataclass(frozen=True, slots=True)
class MetricSnapshot:
    operations: int
    pulses: int
    duration_us: float
    compile_latency_ms: float
    simulate_latency_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "operations": self.operations,
            "pulses": self.pulses,
            "duration_us": self.duration_us,
            "compile_latency_ms": self.compile_latency_ms,
            "simulate_latency_ms": self.simulate_latency_ms,
        }


@dataclass(frozen=True, slots=True)
class OptimizationResult:
    """一次 compile → optimize → simulate 的 JSON-safe 結果。"""

    seed: int
    profile_id: str
    profile_hash: str
    before: MetricSnapshot
    after: MetricSnapshot
    trace: tuple[PassTrace, ...]
    fidelity: float
    optimize_latency_ms: float
    readout_qubits: tuple[int, ...]
    before_probabilities: tuple[float, ...]
    after_probabilities: tuple[float, ...]
    simulation_model: str = "ideal_statevector"
    schema_version: str = SCHEMA_VERSION
    does_not_prove: tuple[str, ...] = (
        "hardware fidelity or hardware timing",
        "decoherence, crosstalk, calibration drift, or readout discrimination",
        "compatibility with any vendor-private protocol",
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "seed": self.seed,
            "profile_id": self.profile_id,
            "profile_hash": self.profile_hash,
            "simulation_model": self.simulation_model,
            "before": self.before.to_dict(),
            "after": self.after.to_dict(),
            "trace": [item.to_dict() for item in self.trace],
            "fidelity": self.fidelity,
            "optimize_latency_ms": self.optimize_latency_ms,
            "readout_qubits": list(self.readout_qubits),
            "before_probabilities": list(self.before_probabilities),
            "after_probabilities": list(self.after_probabilities),
            "does_not_prove": list(self.does_not_prove),
        }
