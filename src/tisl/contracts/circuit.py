"""電路的中介表示（IR），以及一個 QASM 子集的 parser。

三層，刻意分開：

``Circuit``
    人寫的東西。閘的名字、目標、角度。與硬體無關。

``NativeOp`` / ``NativeProgram``
    降階後的**原生原語**：``rx`` / ``ry`` / ``rz`` / ``xxphase`` / ``idle`` / ``measure``。
    這一層仍與硬體無關，但已經沒有任何需要再拆解的複合閘。

``NativeProgram.flatten()``
    平行陣列（``gate_code[]`` / ``q1[]`` / ``q2[]`` / ``angle[]``）。
    這個形狀不是為了效率，是為了**可執行**：ARTIQ kernel 不能迭代任意
    Python 物件，只能吃 list of int/float。把扁平化放在契約層，
    是為了讓 host 端與 kernel 端對「事件表長什麼樣」只有一個定義。

## parser 的立場：不認得就拒絕

一個安靜丟掉自己看不懂的那一行的 parser，會讓「電路跑完了」與
「電路的一半沒被執行」在輸出上完全一樣。所以這裡沒有 best-effort 模式：
無法對應到原生原語的敘述會 raise，並指出是第幾行。
"""

from __future__ import annotations

import ast
import math
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from .run import MAX_RUN_QUBITS

#: 原生原語。**這份清單就是編譯目標**——任何 modality 都必須實作它們，
#: 而任何電路都必須被降階成它們。加一個原語是跨越所有 modality 的決定，
#: 所以它刻意很短。
RX = "rx"
RY = "ry"
RZ = "rz"
XXPHASE = "xxphase"
IDLE = "idle"
MEASURE = "measure"

NATIVE_OPS: tuple[str, ...] = (RX, RY, RZ, XXPHASE, IDLE, MEASURE)

#: 給 kernel 用的整數編碼。順序即編碼，**不得重排**——
#: 重排會讓已落盤的證據包裡的事件表被誤讀，而且不會有任何錯誤訊息。
GATE_CODE: dict[str, int] = {name: index for index, name in enumerate(NATIVE_OPS)}
CODE_GATE: dict[int, str] = {index: name for name, index in GATE_CODE.items()}


class CircuitError(ValueError):
    """電路不合法。在編譯之前擋下來。"""


class CircuitParseError(CircuitError):
    """QASM input is malformed or contains an unsupported statement."""


@dataclass(frozen=True, slots=True)
class NativeOp:
    """一個原生原語。

    ``q2`` 只有 ``xxphase`` 用得到；``angle`` 對 ``idle`` 是秒、對旋轉是弧度。
    用同一個欄位承載兩種單位是刻意的取捨——扁平化之後 kernel 只認得
    一個 float 陣列，多一個陣列就多一份要對齊的東西。單位由 ``kind`` 決定。
    """

    kind: str
    q1: int
    q2: int = -1
    angle: float = 0.0

    def __post_init__(self) -> None:
        if self.kind not in GATE_CODE:
            raise CircuitError(f"{self.kind!r} is not a native op; known: {list(NATIVE_OPS)}")
        if self.q1 < 0:
            raise CircuitError(f"{self.kind} needs a non-negative target, got q1={self.q1}")
        if self.kind == XXPHASE:
            if self.q2 < 0:
                raise CircuitError("xxphase needs two targets")
            if self.q1 == self.q2:
                raise CircuitError(f"xxphase on the same qubit twice (q{self.q1})")
        elif self.q2 >= 0:
            raise CircuitError(f"{self.kind} is single-qubit but was given q2={self.q2}")

    @property
    def qubits(self) -> tuple[int, ...]:
        return (self.q1,) if self.q2 < 0 else (self.q1, self.q2)


@dataclass(frozen=True, slots=True)
class NativeProgram:
    """降階完成的電路。這是編譯器的輸入。"""

    ops: tuple[NativeOp, ...]
    n_qubits: int
    source: str = ""

    def __post_init__(self) -> None:
        if self.n_qubits < 1:
            raise CircuitError("a program needs at least one qubit")
        for index, op in enumerate(self.ops):
            out_of_range = [q for q in op.qubits if q >= self.n_qubits]
            if out_of_range:
                raise CircuitError(
                    f"op {index} ({op.kind}) targets q{out_of_range} but the program "
                    f"declares only {self.n_qubits} qubits"
                )

    @property
    def measured_qubits(self) -> tuple[int, ...]:
        return tuple(sorted({op.q1 for op in self.ops if op.kind == MEASURE}))

    @property
    def used_qubits(self) -> tuple[int, ...]:
        return tuple(sorted({q for op in self.ops for q in op.qubits}))

    @property
    def two_qubit_pairs(self) -> tuple[tuple[int, int], ...]:
        return tuple(sorted({
            (min(op.q1, op.q2), max(op.q1, op.q2)) for op in self.ops if op.kind == XXPHASE
        }))

    def counts_by_kind(self) -> dict[str, int]:
        return {kind: sum(1 for op in self.ops if op.kind == kind) for kind in NATIVE_OPS}

    def flatten(self) -> dict[str, list[Any]]:
        """平行陣列。ARTIQ kernel 只吃得下這個形狀。"""
        return {
            "gate_code": [GATE_CODE[op.kind] for op in self.ops],
            "q1": [op.q1 for op in self.ops],
            "q2": [op.q2 for op in self.ops],
            "angle": [float(op.angle) for op in self.ops],
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "n_qubits": self.n_qubits,
            "source": self.source,
            "ops": [
                {"kind": op.kind, "q1": op.q1, "q2": op.q2, "angle": op.angle} for op in self.ops
            ],
        }


@dataclass(frozen=True, slots=True)
class Circuit:
    """使用者層的電路。``lower()`` 把複合閘拆成原生原語。"""

    n_qubits: int
    gates: tuple[tuple[str, tuple[int, ...], float], ...] = ()
    name: str = "circuit"
    metadata: dict[str, Any] = field(default_factory=dict)

    def lower(self) -> NativeProgram:
        ops: list[NativeOp] = []
        for name, qubits, angle in self.gates:
            lowering = _LOWERING.get(name)
            if lowering is None:
                raise CircuitError(
                    f"gate {name!r} has no lowering; supported: {list(SUPPORTED_GATES)}"
                )
            expected = _GATE_ARITY[name]
            if len(qubits) != expected:
                raise CircuitError(
                    f"gate {name!r} needs exactly {expected} qubit target"
                    f"{'s' if expected != 1 else ''}, got {len(qubits)}"
                )
            if expected > 1 and len(set(qubits)) != expected:
                raise CircuitError(
                    f"gate {name!r} needs {expected} distinct qubit targets, got {qubits}"
                )
            ops.extend(lowering(qubits, angle))
        return NativeProgram(ops=tuple(ops), n_qubits=self.n_qubits, source=self.name)


# --- 複合閘 → 原生原語 -------------------------------------------------------
#
# 只放**真的需要**的幾個。一個號稱支援 40 種閘、其中 33 種沒有測試的
# 編譯器，比一個只支援 7 種的編譯器更難信任。

def _one(kind: str) -> Callable[[tuple[int, ...], float], list[NativeOp]]:
    def build(qubits: tuple[int, ...], angle: float) -> list[NativeOp]:
        return [NativeOp(kind=kind, q1=qubits[0], angle=angle)]
    return build


def _lower_x(qubits: tuple[int, ...], _angle: float) -> list[NativeOp]:
    return [NativeOp(kind=RX, q1=qubits[0], angle=math.pi)]


def _lower_y(qubits: tuple[int, ...], _angle: float) -> list[NativeOp]:
    return [NativeOp(kind=RY, q1=qubits[0], angle=math.pi)]


def _lower_z(qubits: tuple[int, ...], _angle: float) -> list[NativeOp]:
    return [NativeOp(kind=RZ, q1=qubits[0], angle=math.pi)]


def _lower_h(qubits: tuple[int, ...], _angle: float) -> list[NativeOp]:
    """H = RX(π) · RY(π/2), with the rightmost pulse applied first.

    離子阱的原生集合裡沒有 H。用兩個原生旋轉合成是標準做法，
    而**哪一種分解**會影響誤差累積——所以它寫在這裡，有名字、可被測試，
    而不是散落在各個 backend 裡各做各的。

    ``NativeOp`` is stored in execution order, so RY precedes RX below.  Under
    the state-vector convention used by this package the result is ``-i H``;
    the remaining factor is a physically irrelevant global phase.
    """
    return [
        NativeOp(kind=RY, q1=qubits[0], angle=math.pi / 2),
        NativeOp(kind=RX, q1=qubits[0], angle=math.pi),
    ]


def _lower_cnot(qubits: tuple[int, ...], _angle: float) -> list[NativeOp]:
    """CNOT(c, t) = RY(π/2)_c · XX(π/4) · RX(-π/2)_c · RX(-π/2)_t · RY(-π/2)_c

    這是 Mølmer–Sørensen 型 XX 的標準等價分解。它是**離子阱特有**的：
    在超導系統上 CNOT 是原生閘，在這裡不是。
    """
    control, target = qubits[0], qubits[1]
    return [
        NativeOp(kind=RY, q1=control, angle=math.pi / 2),
        NativeOp(kind=XXPHASE, q1=control, q2=target, angle=math.pi / 4),
        NativeOp(kind=RX, q1=control, angle=-math.pi / 2),
        NativeOp(kind=RX, q1=target, angle=-math.pi / 2),
        NativeOp(kind=RY, q1=control, angle=-math.pi / 2),
    ]


def _lower_t(qubits: tuple[int, ...], _angle: float) -> list[NativeOp]:
    """T = phase(π/4) = RZ(π/4), up to a global phase."""

    return [NativeOp(kind=RZ, q1=qubits[0], angle=math.pi / 4)]


def _lower_swap(qubits: tuple[int, ...], _angle: float) -> list[NativeOp]:
    first, second = qubits
    return [
        *_lower_cnot((first, second), 0.0),
        *_lower_cnot((second, first), 0.0),
        *_lower_cnot((first, second), 0.0),
    ]


def _lower_cz(qubits: tuple[int, ...], _angle: float) -> list[NativeOp]:
    control, target = qubits
    return [
        *_lower_h((target,), 0.0),
        *_lower_cnot((control, target), 0.0),
        *_lower_h((target,), 0.0),
    ]


def _lower_cp(qubits: tuple[int, ...], angle: float) -> list[NativeOp]:
    """Controlled phase ``diag(1, 1, 1, exp(i·angle))``."""

    control, target = qubits
    return [
        NativeOp(kind=RZ, q1=control, angle=angle / 2),
        *_lower_cnot((control, target), 0.0),
        NativeOp(kind=RZ, q1=target, angle=-angle / 2),
        *_lower_cnot((control, target), 0.0),
        NativeOp(kind=RZ, q1=target, angle=angle / 2),
    ]


def _lower_cry(qubits: tuple[int, ...], angle: float) -> list[NativeOp]:
    control, target = qubits
    return [
        NativeOp(kind=RY, q1=target, angle=angle / 2),
        *_lower_cnot((control, target), 0.0),
        NativeOp(kind=RY, q1=target, angle=-angle / 2),
        *_lower_cnot((control, target), 0.0),
    ]


def _lower_ccx(qubits: tuple[int, ...], _angle: float) -> list[NativeOp]:
    """Exact Toffoli decomposition using H, CNOT, and ±π/4 Z rotations."""

    control_a, control_b, target = qubits
    return [
        *_lower_h((target,), 0.0),
        *_lower_cnot((control_b, target), 0.0),
        NativeOp(kind=RZ, q1=target, angle=-math.pi / 4),
        *_lower_cnot((control_a, target), 0.0),
        NativeOp(kind=RZ, q1=target, angle=math.pi / 4),
        *_lower_cnot((control_b, target), 0.0),
        NativeOp(kind=RZ, q1=target, angle=-math.pi / 4),
        *_lower_cnot((control_a, target), 0.0),
        NativeOp(kind=RZ, q1=control_b, angle=math.pi / 4),
        NativeOp(kind=RZ, q1=target, angle=math.pi / 4),
        *_lower_h((target,), 0.0),
        *_lower_cnot((control_a, control_b), 0.0),
        NativeOp(kind=RZ, q1=control_a, angle=math.pi / 4),
        NativeOp(kind=RZ, q1=control_b, angle=-math.pi / 4),
        *_lower_cnot((control_a, control_b), 0.0),
    ]


_LOWERING: dict[str, Any] = {
    RX: _one(RX), RY: _one(RY), RZ: _one(RZ),
    IDLE: _one(IDLE), MEASURE: _one(MEASURE),
    "x": _lower_x, "y": _lower_y, "z": _lower_z,
    "h": _lower_h, "t": _lower_t,
    "cx": _lower_cnot, "cnot": _lower_cnot,
    "swap": _lower_swap, "cz": _lower_cz,
    "cp": _lower_cp, "cry": _lower_cry, "ccx": _lower_ccx,
    XXPHASE: lambda qs, a: [NativeOp(kind=XXPHASE, q1=qs[0], q2=qs[1], angle=a)],
}

_GATE_ARITY: dict[str, int] = {
    RX: 1, RY: 1, RZ: 1, IDLE: 1, MEASURE: 1,
    "x": 1, "y": 1, "z": 1, "h": 1, "t": 1,
    "cx": 2, "cnot": 2, "swap": 2, "cz": 2,
    "cp": 2, "cry": 2, XXPHASE: 2,
    "ccx": 3,
}

SUPPORTED_GATES: tuple[str, ...] = tuple(sorted(_LOWERING))


# --- QASM 子集 ---------------------------------------------------------------

_IDENTIFIER = r"[A-Za-z_][A-Za-z0-9_]*"
_OPERAND_TEXT = rf"{_IDENTIFIER}(?:\[\d+\])?"
_RE_QREG = re.compile(
    rf"(?:qreg\s+(?P<v2_name>{_IDENTIFIER})\[(?P<v2_size>\d+)\]|"
    rf"qubit\s*\[(?P<v3_size>\d+)\]\s+(?P<v3_name>{_IDENTIFIER}))\s*;",
    re.I,
)
_RE_CREG = re.compile(
    rf"(?:creg\s+(?P<v2_name>{_IDENTIFIER})\[(?P<v2_size>\d+)\]|"
    rf"bit\s*\[(?P<v3_size>\d+)\]\s+(?P<v3_name>{_IDENTIFIER}))\s*;",
    re.I,
)
_RE_ROT = re.compile(
    rf"(?P<gate>rx|ry|rz)\s*\(\s*(?P<angle>[^)]+?)\s*\)\s*"
    rf"(?P<q_name>{_IDENTIFIER})\[(?P<q_index>\d+)\]\s*;",
    re.I,
)
_RE_ONEQ = re.compile(
    rf"(?P<gate>x|y|z|h|t)\s+(?P<q_name>{_IDENTIFIER})\[(?P<q_index>\d+)\]\s*;",
    re.I,
)
_RE_TWOQ = re.compile(
    rf"(?P<gate>cx|cnot|cz|swap)\s+"
    rf"(?P<q1_name>{_IDENTIFIER})\[(?P<q1_index>\d+)\]\s*,\s*"
    rf"(?P<q2_name>{_IDENTIFIER})\[(?P<q2_index>\d+)\]\s*;",
    re.I,
)
_RE_TWOQ_ANGLE = re.compile(
    rf"(?P<gate>cp|cry|xxphase)\s*\(\s*(?P<angle>[^)]+?)\s*\)\s*"
    rf"(?P<q1_name>{_IDENTIFIER})\[(?P<q1_index>\d+)\]\s*,\s*"
    rf"(?P<q2_name>{_IDENTIFIER})\[(?P<q2_index>\d+)\]\s*;",
    re.I,
)
_RE_THREEQ = re.compile(
    rf"(?P<gate>ccx)\s+"
    rf"(?P<q1_name>{_IDENTIFIER})\[(?P<q1_index>\d+)\]\s*,\s*"
    rf"(?P<q2_name>{_IDENTIFIER})\[(?P<q2_index>\d+)\]\s*,\s*"
    rf"(?P<q3_name>{_IDENTIFIER})\[(?P<q3_index>\d+)\]\s*;",
    re.I,
)
_RE_MEASURE = re.compile(
    rf"measure\s+(?P<q_name>{_IDENTIFIER})\[(?P<q_index>\d+)\]\s*"
    rf"(?:->\s*(?P<c_name>{_IDENTIFIER})\[(?P<c_index>\d+)\]\s*)?;",
    re.I,
)
_RE_MEASURE_ALL = re.compile(
    rf"measure\s+(?P<q_name>{_IDENTIFIER})\s*->\s*(?P<c_name>{_IDENTIFIER})\s*;",
    re.I,
)
_RE_DELAY = re.compile(
    rf"delay\s*\[\s*(?P<duration>[0-9.eE+-]+)\s*(?P<unit>ns|us|ms|s)\s*\]\s*"
    rf"(?P<q_name>{_IDENTIFIER})\[(?P<q_index>\d+)\]\s*;",
    re.I,
)
_RE_IGNORABLE = re.compile(
    r'(?:OPENQASM\s+(?:2\.0|3\.0)|include\s+"(?:qelib1|stdgates)\.inc")\s*;',
    re.I,
)
_RE_BARRIER = re.compile(
    rf"barrier\s+(?P<targets>{_OPERAND_TEXT}(?:\s*,\s*{_OPERAND_TEXT})*)\s*;",
    re.I,
)
_RE_OPERAND = re.compile(
    rf"(?P<name>{_IDENTIFIER})(?:\[(?P<index>\d+)\])?",
    re.I,
)

_UNIT_SECONDS = {"ns": 1e-9, "us": 1e-6, "ms": 1e-3, "s": 1.0}
_ANGLE_NAMES = {"pi": math.pi, "-pi": -math.pi}


@dataclass(frozen=True, slots=True)
class _QasmRegister:
    kind: str
    name: str
    size: int
    declared_at: int


@dataclass(frozen=True, slots=True)
class _QasmOperand:
    register: str
    index: int

    def to_dict(self) -> dict[str, Any]:
        return {"register": self.register, "index": self.index}


def parse_qasm(text: str) -> Circuit:
    """把 QASM 子集轉成 :class:`Circuit`。**不認得的敘述會 raise。**"""
    quantum_register: _QasmRegister | None = None
    classical_register: _QasmRegister | None = None
    gates: list[tuple[str, tuple[int, ...], float]] = []
    bindings: list[dict[str, Any]] = []
    measurement_started = False
    measured_qubits: set[int] = set()

    for statement, lineno in _iter_qasm_statements(text):
        if _RE_IGNORABLE.fullmatch(statement):
            continue

        match = _RE_QREG.fullmatch(statement)
        if match:
            if quantum_register is not None:
                raise CircuitParseError(
                    f"line {lineno}: this QASM subset accepts exactly one quantum "
                    f"register; {quantum_register.name!r} was already declared on line "
                    f"{quantum_register.declared_at}"
                )
            quantum_register = _register_from_declaration(match, "quantum", lineno)
            _require_distinct_register_names(
                quantum_register, classical_register, lineno
            )
            continue

        match = _RE_CREG.fullmatch(statement)
        if match:
            if classical_register is not None:
                raise CircuitParseError(
                    f"line {lineno}: this QASM subset accepts at most one classical "
                    f"register; {classical_register.name!r} was already declared on line "
                    f"{classical_register.declared_at}"
                )
            classical_register = _register_from_declaration(match, "classical", lineno)
            _require_distinct_register_names(
                quantum_register, classical_register, lineno
            )
            continue

        match = _RE_ROT.fullmatch(statement)
        if match:
            if measurement_started:
                raise CircuitParseError(
                    f"line {lineno}: coherent operations after measurement are unsupported; "
                    "all measurements must form a terminal suffix"
                )
            operand = _quantum_operand(match, "q", quantum_register, lineno)
            gate = match.group("gate").lower()
            gates.append((gate, (operand.index,), _parse_angle(match.group("angle"), lineno)))
            bindings.append(_binding(gate, (operand,)))
            continue

        match = _RE_ONEQ.fullmatch(statement)
        if match:
            if measurement_started:
                raise CircuitParseError(
                    f"line {lineno}: coherent operations after measurement are unsupported; "
                    "all measurements must form a terminal suffix"
                )
            operand = _quantum_operand(match, "q", quantum_register, lineno)
            gate = match.group("gate").lower()
            gates.append((gate, (operand.index,), 0.0))
            bindings.append(_binding(gate, (operand,)))
            continue

        match = _RE_TWOQ.fullmatch(statement)
        if match:
            if measurement_started:
                raise CircuitParseError(
                    f"line {lineno}: coherent operations after measurement are unsupported; "
                    "all measurements must form a terminal suffix"
                )
            operands: tuple[_QasmOperand, ...] = (
                _quantum_operand(match, "q1", quantum_register, lineno),
                _quantum_operand(match, "q2", quantum_register, lineno),
            )
            parsed_gate = match.group("gate").lower()
            gate = "cx" if parsed_gate == "cnot" else parsed_gate
            _require_distinct_quantum_operands(operands, gate, lineno)
            gates.append((gate, tuple(item.index for item in operands), 0.0))
            bindings.append(_binding(gate, operands))
            continue

        match = _RE_TWOQ_ANGLE.fullmatch(statement)
        if match:
            if measurement_started:
                raise CircuitParseError(
                    f"line {lineno}: coherent operations after measurement are unsupported; "
                    "all measurements must form a terminal suffix"
                )
            operands = (
                _quantum_operand(match, "q1", quantum_register, lineno),
                _quantum_operand(match, "q2", quantum_register, lineno),
            )
            gate = match.group("gate").lower()
            _require_distinct_quantum_operands(operands, gate, lineno)
            gates.append((gate, tuple(item.index for item in operands),
                          _parse_angle(match.group("angle"), lineno)))
            bindings.append(_binding(gate, operands))
            continue

        match = _RE_THREEQ.fullmatch(statement)
        if match:
            if measurement_started:
                raise CircuitParseError(
                    f"line {lineno}: coherent operations after measurement are unsupported; "
                    "all measurements must form a terminal suffix"
                )
            operands = (
                _quantum_operand(match, "q1", quantum_register, lineno),
                _quantum_operand(match, "q2", quantum_register, lineno),
                _quantum_operand(match, "q3", quantum_register, lineno),
            )
            gate = match.group("gate").lower()
            _require_distinct_quantum_operands(operands, gate, lineno)
            gates.append((gate, tuple(item.index for item in operands), 0.0))
            bindings.append(_binding(gate, operands))
            continue

        match = _RE_DELAY.fullmatch(statement)
        if match:
            if measurement_started:
                raise CircuitParseError(
                    f"line {lineno}: delay after measurement is unsupported; "
                    "all measurements must form a terminal suffix"
                )
            operand = _quantum_operand(match, "q", quantum_register, lineno)
            seconds = (
                float(match.group("duration"))
                * _UNIT_SECONDS[match.group("unit").lower()]
            )
            gates.append((IDLE, (operand.index,), seconds))
            bindings.append(_binding(IDLE, (operand,)))
            continue

        match = _RE_MEASURE.fullmatch(statement)
        if match:
            quantum = _quantum_operand(match, "q", quantum_register, lineno)
            if quantum.index in measured_qubits:
                raise CircuitParseError(
                    f"line {lineno}: qubit {quantum.register}[{quantum.index}] is measured "
                    "more than once; repeated measurement is unsupported"
                )
            classical = _optional_classical_operand(
                match, classical_register, quantum, lineno
            )
            measurement_started = True
            measured_qubits.add(quantum.index)
            gates.append((MEASURE, (quantum.index,), 0.0))
            bindings.append(_binding(MEASURE, (quantum,), classical))
            continue

        match = _RE_MEASURE_ALL.fullmatch(statement)
        if match:
            # `measure q -> c` 是整個暫存器。展開成逐位元的 measure，
            # 因為下游（讀出通道、門檻）是逐 qubit 的。
            quantum_group, classical_group = _whole_measure_registers(
                match, quantum_register, classical_register, lineno
            )
            if measured_qubits:
                raise CircuitParseError(
                    f"line {lineno}: whole-register measurement repeats previously "
                    "measured qubits"
                )
            measurement_started = True
            measured_qubits.update(range(quantum_group.size))
            for qubit in range(quantum_group.size):
                gates.append((MEASURE, (qubit,), 0.0))
                bindings.append(_binding(
                    MEASURE,
                    (_QasmOperand(quantum_group.name, qubit),),
                    _QasmOperand(classical_group.name, qubit),
                ))
            continue

        match = _RE_BARRIER.fullmatch(statement)
        if match:
            if measurement_started:
                raise CircuitParseError(
                    f"line {lineno}: barrier after measurement is unsupported; "
                    "all measurements must form a terminal suffix"
                )
            for target in match.group("targets").split(","):
                operand_match = _RE_OPERAND.fullmatch(target.strip())
                assert operand_match is not None
                _validate_barrier_operand(operand_match, quantum_register, lineno)
            continue

        raise CircuitParseError(
            f"line {lineno}: {statement!r} does not map to any native primitive. "
            f"Supported: {list(SUPPORTED_GATES)} plus qreg/creg/delay/measure. "
            "This parser refuses rather than silently dropping the line."
        )

    if quantum_register is None:
        raise CircuitParseError("no qubit register was declared")
    register_metadata: dict[str, Any] = {
        "quantum": {"name": quantum_register.name, "size": quantum_register.size},
        "classical": (
            None
            if classical_register is None
            else {"name": classical_register.name, "size": classical_register.size}
        ),
    }
    return Circuit(
        n_qubits=quantum_register.size,
        gates=tuple(gates),
        name="qasm",
        metadata={"qasm_registers": register_metadata, "qasm_bindings": bindings},
    )


def _register_from_declaration(
    match: re.Match[str], kind: str, lineno: int
) -> _QasmRegister:
    name = match.group("v2_name") or match.group("v3_name")
    raw_size = match.group("v2_size") or match.group("v3_size")
    try:
        size = int(raw_size)
    except (ValueError, OverflowError) as exc:
        raise CircuitParseError(
            f"line {lineno}: {kind} register size is not a bounded integer"
        ) from exc
    if size < 1:
        raise CircuitParseError(
            f"line {lineno}: {kind} register {name!r} must contain at least one bit"
        )
    if size > MAX_RUN_QUBITS:
        raise CircuitParseError(
            f"line {lineno}: {kind} register {name!r} exceeds this QASM subset's "
            f"{MAX_RUN_QUBITS}-bit limit"
        )
    return _QasmRegister(kind=kind, name=name, size=size, declared_at=lineno)


def _require_distinct_register_names(
    quantum: _QasmRegister | None,
    classical: _QasmRegister | None,
    lineno: int,
) -> None:
    if quantum is not None and classical is not None and quantum.name == classical.name:
        raise CircuitParseError(
            f"line {lineno}: quantum and classical registers cannot share the name "
            f"{quantum.name!r}"
        )


def _quantum_operand(
    match: re.Match[str],
    prefix: str,
    register: _QasmRegister | None,
    lineno: int,
) -> _QasmOperand:
    name = match.group(f"{prefix}_name")
    index = int(match.group(f"{prefix}_index"))
    return _validated_operand(register, name, index, "quantum", lineno)


def _validated_operand(
    register: _QasmRegister | None,
    name: str,
    index: int,
    kind: str,
    lineno: int,
) -> _QasmOperand:
    rendered = f"{name}[{index}]"
    if register is None:
        raise CircuitParseError(
            f"line {lineno}: {kind} operand {rendered} appears before its register declaration"
        )
    if name != register.name:
        raise CircuitParseError(
            f"line {lineno}: {kind} operand {rendered} names an undeclared register; "
            f"the declared {kind} register is {register.name!r}"
        )
    if index >= register.size:
        raise CircuitParseError(
            f"line {lineno}: {kind} operand {rendered} is outside declared register "
            f"{register.name}[{register.size}]"
        )
    return _QasmOperand(register=name, index=index)


def _require_distinct_quantum_operands(
    operands: tuple[_QasmOperand, ...],
    gate: str,
    lineno: int,
) -> None:
    indices = tuple(item.index for item in operands)
    if len(set(indices)) != len(indices):
        rendered = ", ".join(
            f"{item.register}[{item.index}]" for item in operands
        )
        raise CircuitParseError(
            f"line {lineno}: gate {gate!r} requires distinct quantum operands; "
            f"got {rendered}"
        )


def _optional_classical_operand(
    match: re.Match[str],
    register: _QasmRegister | None,
    quantum: _QasmOperand,
    lineno: int,
) -> _QasmOperand | None:
    name = match.group("c_name")
    if name is None:
        return None
    index = int(match.group("c_index"))
    classical = _validated_operand(register, name, index, "classical", lineno)
    if classical.index != quantum.index:
        raise CircuitParseError(
            f"line {lineno}: non-identity measurement mapping "
            f"{quantum.register}[{quantum.index}] -> "
            f"{classical.register}[{classical.index}] is not supported by this IR"
        )
    return classical


def _whole_measure_registers(
    match: re.Match[str],
    quantum: _QasmRegister | None,
    classical: _QasmRegister | None,
    lineno: int,
) -> tuple[_QasmRegister, _QasmRegister]:
    q_name = match.group("q_name")
    c_name = match.group("c_name")
    if quantum is None:
        raise CircuitParseError(
            f"line {lineno}: quantum register {q_name!r} was used before declaration"
        )
    if classical is None:
        raise CircuitParseError(
            f"line {lineno}: classical register {c_name!r} was used before declaration"
        )
    if q_name != quantum.name:
        raise CircuitParseError(
            f"line {lineno}: whole-register measurement names undeclared quantum "
            f"register {q_name!r}; declared: {quantum.name!r}"
        )
    if c_name != classical.name:
        raise CircuitParseError(
            f"line {lineno}: whole-register measurement names undeclared classical "
            f"register {c_name!r}; declared: {classical.name!r}"
        )
    if quantum.size != classical.size:
        raise CircuitParseError(
            f"line {lineno}: whole-register measurement requires equal sizes, got "
            f"{quantum.name}[{quantum.size}] -> {classical.name}[{classical.size}]"
        )
    return quantum, classical


def _validate_barrier_operand(
    match: re.Match[str],
    register: _QasmRegister | None,
    lineno: int,
) -> None:
    name = match.group("name")
    index_text = match.group("index")
    if register is None:
        raise CircuitParseError(
            f"line {lineno}: barrier target {name!r} appears before the quantum register declaration"
        )
    if name != register.name:
        raise CircuitParseError(
            f"line {lineno}: barrier names undeclared quantum register {name!r}; "
            f"declared: {register.name!r}"
        )
    if index_text is not None:
        _validated_operand(register, name, int(index_text), "quantum", lineno)


def _binding(
    operation: str,
    quantum: tuple[_QasmOperand, ...],
    classical: _QasmOperand | None = None,
) -> dict[str, Any]:
    return {
        "operation": operation,
        "quantum": [item.to_dict() for item in quantum],
        "classical": None if classical is None else classical.to_dict(),
    }


def _iter_qasm_statements(text: str) -> Iterator[tuple[str, int]]:
    """Yield complete semicolon-delimited statements and their starting line.

    ``//`` comments are removed before statement recognition, while newlines are
    retained so diagnostics still point at the original source line. Quoted include
    paths are protected from comment and delimiter handling.
    """
    buffer: list[str] = []
    statement_line: int | None = None
    line = 1
    index = 0
    in_string = False
    escaped = False

    while index < len(text):
        char = text[index]

        if not in_string and char == "/" and index + 1 < len(text) and text[index + 1] == "/":
            index += 2
            while index < len(text) and text[index] not in "\r\n":
                index += 1
            continue

        if statement_line is None and not char.isspace():
            statement_line = line
        buffer.append(char)

        if in_string:
            if char == '"' and not escaped:
                in_string = False
            escaped = char == "\\" and not escaped
            if char != "\\":
                escaped = False
        elif char == '"':
            in_string = True
            escaped = False
        elif char == ";":
            statement = "".join(buffer).strip()
            if statement:
                yield statement, statement_line or line
            buffer = []
            statement_line = None

        if char == "\n":
            line += 1
        index += 1

    trailing = "".join(buffer).strip()
    if trailing:
        raise CircuitParseError(
            f"line {statement_line or line}: {trailing!r} is missing terminating ';'"
        )


#: 角度算式允許的 AST 節點。白名單，不是黑名單——
#: 黑名單漏掉一項的代價是任意程式碼執行。
_ALLOWED_BINOPS = (ast.Add, ast.Sub, ast.Mult, ast.Div)
_ALLOWED_UNARYOPS = (ast.UAdd, ast.USub)


def _parse_angle(token: str, lineno: int) -> float:
    """只接受數字與 ``pi`` 組成的算式。**不用 eval。**

    ``eval`` 會把任意程式碼執行權交給輸入檔。對一個會從網路收電路提交的
    服務來說那不是理論風險，而「先用 regex 過濾再 eval」的寫法歷史上
    被繞過太多次了。這裡改成解析成 AST 再走白名單，沒有任何路徑
    能到達函式呼叫或屬性存取。
    """
    try:
        tree = ast.parse(token.strip(), mode="eval")
    except SyntaxError as exc:
        raise CircuitParseError(
            f"line {lineno}: angle {token!r} is not an expression: {exc.msg}"
        ) from exc
    return _eval_angle_node(tree.body, token, lineno)


def _eval_angle_node(node: ast.AST, token: str, lineno: int) -> float:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return float(node.value)
    if isinstance(node, ast.Name) and node.id.lower() == "pi":
        return math.pi
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, _ALLOWED_UNARYOPS):
        value = _eval_angle_node(node.operand, token, lineno)
        return -value if isinstance(node.op, ast.USub) else value
    if isinstance(node, ast.BinOp) and isinstance(node.op, _ALLOWED_BINOPS):
        left = _eval_angle_node(node.left, token, lineno)
        right = _eval_angle_node(node.right, token, lineno)
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            return left - right
        if isinstance(node.op, ast.Mult):
            return left * right
        if right == 0.0:
            raise CircuitParseError(f"line {lineno}: angle {token!r} divides by zero")
        return left / right
    raise CircuitParseError(
        f"line {lineno}: angle {token!r} may only contain numbers, pi, and + - * /"
    )
