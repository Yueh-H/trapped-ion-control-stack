from __future__ import annotations

from dataclasses import dataclass, replace

from ...contracts import BlockRequest, BlockSpec
from ...contracts.circuit import MEASURE
from ...contracts.schedule import PulseOp
from . import BlockContext
from ._pulse import pulse_parameters, resolved_values


@dataclass(frozen=True, slots=True)
class GateOperationBlock:
    spec: BlockSpec

    def lower(self, request: BlockRequest, context: BlockContext) -> tuple[PulseOp, ...]:
        values = resolved_values(self.spec, request)
        ops = tuple(op for op in context.gate_schedule.ops if op.origin_kind != MEASURE)
        if not ops:
            raise ValueError("gate_operation: qasm contains no coherent gate operations")
        return tuple(
            replace(op, block_id=request.instance_id, **values)
            for op in ops
        )


BLOCK = GateOperationBlock(
    spec=BlockSpec(
        block_id="gate_operation",
        label="Gate operation",
        description="Compile the QASM circuit; optional values override every gate pulse in this block.",
        parameters=pulse_parameters(
            frequency_mhz=None, duration_us=None, phase_turns=None, amplitude=None,
        ),
        required_roles=("drive",),
        default_order=40,
        include_in_default=True,
        category="coherent_control",
    )
)
