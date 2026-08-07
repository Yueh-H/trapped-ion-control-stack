"""理想狀態向量模擬 —— 只認得原生原語。

沒有 numpy：qubit 數在這個平台的範圍（≤ 12）內，純 Python 的複數
夠快，而少一個相依就少一種「在別人機器上跑不起來」的方式
（與 :mod:`tisl.analysis` 同一個理由）。

**完全確定性**：抽樣順序由 shot 的順序決定，相同 seed ⇒ 相同 counts。
這是重播能逐 byte 比對的前提。
"""

from __future__ import annotations

import cmath
import math
import random
from dataclasses import dataclass

from ..contracts.circuit import IDLE, MEASURE, RX, RY, RZ, XXPHASE, NativeProgram

#: 超過這個 qubit 數就拒絕。2^n 的記憶體成長是無界的，而無界成長的
#: 資料結構正是 quality_attributes 的 scalability 要求為零的東西。
MAX_QUBITS = 12


class SimulationError(ValueError):
    """電路無法被模擬。"""


@dataclass
class StateVector:
    """``2^n`` 個複數振幅。索引的位元順序：**q0 是最低位**。

    位元順序是最常見的靜默錯誤來源之一：兩份程式碼各自假設一種，
    結果只是「機率分佈長得不太一樣」，不會有任何例外。
    所以它寫在型別的說明裡，並且由測試釘住。
    """

    n_qubits: int
    amplitudes: list[complex]

    @classmethod
    def zero(cls, n_qubits: int) -> StateVector:
        if not 1 <= n_qubits <= MAX_QUBITS:
            raise SimulationError(f"n_qubits must be in 1..{MAX_QUBITS}, got {n_qubits}")
        amps = [0j] * (1 << n_qubits)
        amps[0] = 1 + 0j
        return cls(n_qubits=n_qubits, amplitudes=amps)

    def probabilities(self) -> list[float]:
        return [abs(a) ** 2 for a in self.amplitudes]

    def marginal(self, qubit: int) -> float:
        """該 qubit 量到 ``|1>``（亮）的機率。"""
        bit = 1 << qubit
        return sum(abs(a) ** 2 for index, a in enumerate(self.amplitudes) if index & bit)

    def apply_1q(self, qubit: int, matrix: tuple[complex, complex, complex, complex]) -> None:
        a, b, c, d = matrix
        bit = 1 << qubit
        for index in range(len(self.amplitudes)):
            if index & bit:
                continue
            lo, hi = self.amplitudes[index], self.amplitudes[index | bit]
            self.amplitudes[index] = a * lo + b * hi
            self.amplitudes[index | bit] = c * lo + d * hi

    def apply_xx(self, q1: int, q2: int, angle: float) -> None:
        """XX(θ) = exp(-i·θ·σx⊗σx)。

        在 σx⊗σx 的本徵基底下是對角的，但直接寫成
        ``cos(θ)·I - i·sin(θ)·(σx⊗σx)`` 更短也更容易對照公式——
        後者是文獻裡寫的形式，前者需要讀者自己驗證基底變換。
        """
        cos, sin = math.cos(angle), math.sin(angle)
        bit1, bit2 = 1 << q1, 1 << q2
        seen: set[int] = set()
        for index in range(len(self.amplitudes)):
            if index in seen:
                continue
            partner = index ^ bit1 ^ bit2
            seen.add(index)
            seen.add(partner)
            u, v = self.amplitudes[index], self.amplitudes[partner]
            self.amplitudes[index] = cos * u - 1j * sin * v
            self.amplitudes[partner] = cos * v - 1j * sin * u


def _rx(angle: float) -> tuple[complex, complex, complex, complex]:
    c, s = math.cos(angle / 2), math.sin(angle / 2)
    return (c + 0j, -1j * s, -1j * s, c + 0j)


def _ry(angle: float) -> tuple[complex, complex, complex, complex]:
    c, s = math.cos(angle / 2), math.sin(angle / 2)
    return (c + 0j, -s + 0j, s + 0j, c + 0j)


def _rz(angle: float) -> tuple[complex, complex, complex, complex]:
    phase = cmath.exp(-1j * angle / 2)
    return (phase, 0j, 0j, phase.conjugate())


def simulate(program: NativeProgram) -> StateVector:
    """理想演化。``measure`` 不塌縮——它只標記哪些 qubit 要被讀出。

    不塌縮是刻意的：這個模擬器的用途是提供**分佈**當作第二意見，
    中途塌縮會讓同一個電路每次跑出不同的態，那就沒有東西可以比對了。
    真正的逐 shot 抽樣在 :func:`sample_counts`。
    """
    if program.n_qubits > MAX_QUBITS:
        raise SimulationError(
            f"{program.n_qubits} qubits exceeds the cap of {MAX_QUBITS}; "
            "the state vector grows as 2^n and this platform refuses unbounded growth"
        )
    state = StateVector.zero(program.n_qubits)
    for index, op in enumerate(program.ops):
        if op.kind == RX:
            state.apply_1q(op.q1, _rx(op.angle))
        elif op.kind == RY:
            state.apply_1q(op.q1, _ry(op.angle))
        elif op.kind == RZ:
            state.apply_1q(op.q1, _rz(op.angle))
        elif op.kind == XXPHASE:
            state.apply_xx(op.q1, op.q2, op.angle)
        elif op.kind in (IDLE, MEASURE):
            # 理想演化裡 idle 什麼都不做。**這正是它不能證明的東西**：
            # 真實系統的 idle 會退相干，而這裡不會。
            continue
        else:
            raise SimulationError(f"op {index}: {op.kind!r} has no ideal-simulation rule")
    return state


def sample_counts(
    state: StateVector,
    readout_qubits: tuple[int, ...],
    shots: int,
    rng: random.Random,
) -> tuple[int, ...]:
    """對讀出 qubit 做投影抽樣，回傳長度 ``2^len(readout_qubits)`` 的計數。

    索引的位元順序與 ``readout_qubits`` 的**順序**一致（第 0 個是最低位），
    不是與 qubit 編號一致——讀出的是哪幾顆由電路決定，不一定連號。
    """
    if not readout_qubits:
        raise SimulationError("nothing to sample: the circuit measures no qubit")
    if shots <= 0:
        raise SimulationError("shots must be positive")

    outcomes = 1 << len(readout_qubits)
    weights = [0.0] * outcomes
    for index, probability in enumerate(state.probabilities()):
        if probability == 0.0:
            continue
        key = 0
        for position, qubit in enumerate(readout_qubits):
            if index & (1 << qubit):
                key |= 1 << position
        weights[key] += probability

    cumulative: list[float] = []
    running = 0.0
    for weight in weights:
        running += weight
        cumulative.append(running)

    counts = [0] * outcomes
    for _ in range(shots):
        draw = rng.random() * running
        for key, edge in enumerate(cumulative):
            if draw <= edge:
                counts[key] += 1
                break
        else:  # 浮點誤差讓 draw 落在最後一個邊界之外
            counts[-1] += 1
    return tuple(counts)
