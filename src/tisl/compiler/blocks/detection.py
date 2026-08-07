from __future__ import annotations

from dataclasses import dataclass

from ...contracts import BlockRequest, BlockSpec
from ...contracts.circuit import MEASURE
from ...contracts.schedule import PulseOp
from . import BlockContext
from ._pulse import pulse_parameters, resolved_values


@dataclass(frozen=True, slots=True)
class DetectionBlock:
    spec: BlockSpec

    def lower(self, request: BlockRequest, context: BlockContext) -> tuple[PulseOp, ...]:
        values = resolved_values(self.spec, request)
        channel = context.channel_for_role("readout")
        return tuple(
            PulseOp(
                channel=channel,
                start_us=0.0,
                duration_us=values["duration_us"],
                freq_mhz=values["freq_mhz"],
                phase_turns=values["phase_turns"],
                amplitude=values["amplitude"],
                origin_kind=MEASURE,
                origin_index=index,
                qubits=(qubit,),
                block_id=request.instance_id,
            )
            for index, qubit in enumerate(context.qubits)
        )


BLOCK = DetectionBlock(
    spec=BlockSpec(
        block_id="detection",
        label="Detection",
        description="Open the readout window for every declared qubit.",
        parameters=pulse_parameters(
            frequency_mhz=0.0, duration_us=400.0, phase_turns=0.0, amplitude=1.0,
        ),
        required_roles=("readout",),
        default_order=50,
        include_in_default=True,
        category="measurement",
    )
)
