"""Conservative, deterministic optimization passes for the native gate IR."""

from __future__ import annotations

import math
from dataclasses import dataclass

from ..contracts.circuit import RX, RY, RZ, NativeOp, NativeProgram
from .contracts import PassContext

ROTATIONS = (RX, RY, RZ)
ANGLE_TOLERANCE = 1e-12


def _canonical_angle(angle: float) -> float:
    if not math.isfinite(angle):
        raise ValueError(f"rotation angle must be finite, got {angle}")
    canonical = (angle + math.pi) % (2.0 * math.pi) - math.pi
    return 0.0 if abs(canonical) <= ANGLE_TOLERANCE else canonical


@dataclass(frozen=True, slots=True)
class NormalizeRotations:
    """Canonicalize rotation angles and remove identity rotations."""

    pass_id: str = "normalize_rotations"

    def apply(self, program: NativeProgram, context: PassContext) -> NativeProgram:
        del context
        optimized: list[NativeOp] = []
        for op in program.ops:
            if op.kind not in ROTATIONS:
                optimized.append(op)
                continue
            angle = _canonical_angle(op.angle)
            if angle != 0.0:
                optimized.append(NativeOp(kind=op.kind, q1=op.q1, angle=angle))
        return NativeProgram(
            ops=tuple(optimized), n_qubits=program.n_qubits, source=program.source
        )


@dataclass(frozen=True, slots=True)
class FoldAdjacentRotations:
    """Fuse adjacent rotations about the same axis on the same qubit.

    The pass does not commute operations through other gates, even when that could be
    legal. Keeping the rule local makes its correctness independent of backend details.
    """

    pass_id: str = "fold_adjacent_rotations"

    def apply(self, program: NativeProgram, context: PassContext) -> NativeProgram:
        del context
        optimized: list[NativeOp] = []
        for op in program.ops:
            if (
                optimized
                and op.kind in ROTATIONS
                and optimized[-1].kind == op.kind
                and optimized[-1].q1 == op.q1
            ):
                previous = optimized.pop()
                angle = _canonical_angle(previous.angle + op.angle)
                if angle != 0.0:
                    optimized.append(NativeOp(kind=op.kind, q1=op.q1, angle=angle))
            else:
                optimized.append(op)
        return NativeProgram(
            ops=tuple(optimized), n_qubits=program.n_qubits, source=program.source
        )


DEFAULT_PASSES = (NormalizeRotations(), FoldAdjacentRotations())
