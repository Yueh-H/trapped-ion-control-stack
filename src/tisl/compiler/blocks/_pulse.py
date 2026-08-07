"""Small helpers shared by built-in pulse-shaped blocks."""

from __future__ import annotations

from dataclasses import dataclass

from ...contracts import BlockParameterSpec, BlockRequest, BlockSpec
from ...contracts.schedule import PulseOp
from . import BlockContext


def pulse_parameters(
    *, frequency_mhz: float | None, duration_us: float | None,
    phase_turns: float | None, amplitude: float | None,
) -> tuple[BlockParameterSpec, ...]:
    return (
        BlockParameterSpec(
            "freq_mhz", "Frequency", "MHz", frequency_mhz,
            minimum=-1000.0, maximum=1000.0, step=0.1,
            description="Frequency relative to the channel carrier.",
        ),
        BlockParameterSpec(
            "duration_us", "Duration", "µs", duration_us,
            minimum=0.0, maximum=10_000_000.0, step=1.0,
            description="Block duration in microseconds.",
        ),
        BlockParameterSpec(
            "phase_turns", "Phase", "turns", phase_turns,
            minimum=-100.0, maximum=100.0, step=0.01,
            description="Phase in turns; one turn is 2π radians.",
        ),
        BlockParameterSpec(
            "amplitude", "Amplitude", "normalized", amplitude,
            minimum=0.0, maximum=1.0, step=0.01,
            description="Normalized output amplitude.",
        ),
    )


def resolved_values(spec: BlockSpec, request: BlockRequest) -> dict[str, float]:
    unknown = sorted(set(request.parameters) - {item.parameter_id for item in spec.parameters})
    if unknown:
        raise ValueError(
            f"{request.instance_id}: unknown parameters {unknown}; "
            f"available={[item.parameter_id for item in spec.parameters]}"
        )
    values: dict[str, float] = {}
    for item in spec.parameters:
        if item.parameter_id in request.parameters:
            values[item.parameter_id] = item.validate(request.parameters[item.parameter_id])
        elif item.default is not None:
            values[item.parameter_id] = item.default
    return values


@dataclass(frozen=True, slots=True)
class RolePulseBlock:
    spec: BlockSpec
    role: str
    preferred_channel: str = ""
    attach_qubits: bool = False

    def lower(self, request: BlockRequest, context: BlockContext) -> tuple[PulseOp, ...]:
        values = resolved_values(self.spec, request)
        return (
            PulseOp(
                channel=context.channel_for_role(self.role, self.preferred_channel),
                start_us=0.0,
                duration_us=values["duration_us"],
                freq_mhz=values["freq_mhz"],
                phase_turns=values["phase_turns"],
                amplitude=values["amplitude"],
                origin_index=0,
                qubits=context.qubits if self.attach_qubits else (),
                block_id=request.instance_id,
            ),
        )
