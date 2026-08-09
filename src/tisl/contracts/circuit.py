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
            ops.extend(_LOWERING[name](qubits, angle))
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
    """H = RY(π/2) · RX(π)。

    離子阱的原生集合裡沒有 H。用兩個原生旋轉合成是標準做法，
    而**哪一種分解**會影響誤差累積——所以它寫在這裡，有名字、可被測試，
    而不是散落在各個 backend 裡各做各的。
    """
    return [
        NativeOp(kind=RX, q1=qubits[0], angle=math.pi),
        NativeOp(kind=RY, q1=qubits[0], angle=math.pi / 2),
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


_LOWERING: dict[str, Any] = {
    RX: _one(RX), RY: _one(RY), RZ: _one(RZ),
    IDLE: _one(IDLE), MEASURE: _one(MEASURE),
    "x": _lower_x, "y": _lower_y, "z": _lower_z, "h": _lower_h,
    "cx": _lower_cnot, "cnot": _lower_cnot,
    XXPHASE: lambda qs, a: [NativeOp(kind=XXPHASE, q1=qs[0], q2=qs[1], angle=a)],
}

SUPPORTED_GATES: tuple[str, ...] = tuple(sorted(_LOWERING))


# --- QASM 子集 ---------------------------------------------------------------

_RE_QREG = re.compile(r"(?:qreg\s+\w+\[(\d+)\]|qubit\s*\[(\d+)\]\s+\w+)\s*;", re.I)
_RE_CREG = re.compile(r"(?:creg\s+\w+\[(\d+)\]|bit\s*\[(\d+)\]\s+\w+)\s*;", re.I)
_RE_ROT = re.compile(r"(rx|ry|rz)\s*\(\s*([^)]+?)\s*\)\s*\w+\[(\d+)\]\s*;", re.I)
_RE_ONEQ = re.compile(r"(x|y|z|h)\s+\w+\[(\d+)\]\s*;", re.I)
_RE_CX = re.compile(r"(cx|cnot)\s+\w+\[(\d+)\]\s*,\s*\w+\[(\d+)\]\s*;", re.I)
_RE_XX = re.compile(r"xxphase\s*\(\s*([^)]+?)\s*\)\s*\w+\[(\d+)\]\s*,\s*\w+\[(\d+)\]\s*;", re.I)
_RE_MEASURE = re.compile(r"measure\s+\w+\[(\d+)\]\s*(?:->\s*\w+\[\d+\]\s*)?;", re.I)
_RE_MEASURE_ALL = re.compile(r"measure\s+(\w+)\s*->\s*\w+\s*;", re.I)
_RE_DELAY = re.compile(r"delay\s*\[\s*([0-9.eE+-]+)\s*(ns|us|ms|s)\s*\]\s*\w*\[?(\d*)\]?\s*;", re.I)
_RE_IGNORABLE = re.compile(
    r'(?:OPENQASM\s+\d+(?:\.\d+)?|include\s+"[^"\r\n]+"|'
    r'barrier\s+\w+(?:\[\d+\])?(?:\s*,\s*\w+(?:\[\d+\])?)*)\s*;',
    re.I,
)

_UNIT_SECONDS = {"ns": 1e-9, "us": 1e-6, "ms": 1e-3, "s": 1.0}
_ANGLE_NAMES = {"pi": math.pi, "-pi": -math.pi}


def parse_qasm(text: str) -> Circuit:
    """把 QASM 子集轉成 :class:`Circuit`。**不認得的敘述會 raise。**"""
    n_qubits = 0
    gates: list[tuple[str, tuple[int, ...], float]] = []

    for statement, lineno in _iter_qasm_statements(text):
        if _RE_IGNORABLE.fullmatch(statement):
            continue

        match = _RE_QREG.fullmatch(statement)
        if match:
            n_qubits = max(n_qubits, int(match.group(1) or match.group(2)))
            continue
        if _RE_CREG.fullmatch(statement):
            continue

        match = _RE_ROT.fullmatch(statement)
        if match:
            gates.append((match.group(1).lower(), (int(match.group(3)),),
                          _parse_angle(match.group(2), lineno)))
            continue

        match = _RE_ONEQ.fullmatch(statement)
        if match:
            gates.append((match.group(1).lower(), (int(match.group(2)),), 0.0))
            continue

        match = _RE_CX.fullmatch(statement)
        if match:
            gates.append(("cx", (int(match.group(2)), int(match.group(3))), 0.0))
            continue

        match = _RE_XX.fullmatch(statement)
        if match:
            gates.append((XXPHASE, (int(match.group(2)), int(match.group(3))),
                          _parse_angle(match.group(1), lineno)))
            continue

        match = _RE_DELAY.fullmatch(statement)
        if match:
            seconds = float(match.group(1)) * _UNIT_SECONDS[match.group(2).lower()]
            target = int(match.group(3)) if match.group(3) else 0
            gates.append((IDLE, (target,), seconds))
            continue

        match = _RE_MEASURE.fullmatch(statement)
        if match:
            gates.append((MEASURE, (int(match.group(1)),), 0.0))
            continue

        if _RE_MEASURE_ALL.fullmatch(statement):
            # `measure q -> c` 是整個暫存器。展開成逐位元的 measure，
            # 因為下游（讀出通道、門檻）是逐 qubit 的。
            for qubit in range(max(n_qubits, 1)):
                gates.append((MEASURE, (qubit,), 0.0))
            continue

        raise CircuitParseError(
            f"line {lineno}: {statement!r} does not map to any native primitive. "
            f"Supported: {list(SUPPORTED_GATES)} plus qreg/creg/delay/measure. "
            "This parser refuses rather than silently dropping the line."
        )

    if n_qubits == 0:
        raise CircuitParseError("no qubit register was declared")
    return Circuit(n_qubits=n_qubits, gates=tuple(gates), name="qasm")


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
