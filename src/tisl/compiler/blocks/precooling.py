from ...contracts import BlockSpec
from ._pulse import RolePulseBlock, pulse_parameters

BLOCK = RolePulseBlock(
    spec=BlockSpec(
        block_id="precooling",
        label="Precooling",
        description="Coarse cooling before the Doppler stage.",
        parameters=pulse_parameters(
            frequency_mhz=-20.0, duration_us=1000.0, phase_turns=0.0, amplitude=0.8,
        ),
        required_roles=("cooling",),
        default_order=10,
        include_in_default=True,
        category="preparation",
    ),
    role="cooling",
    preferred_channel="precooling",
)
