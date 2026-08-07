from ...contracts import BlockSpec
from ._pulse import RolePulseBlock, pulse_parameters

BLOCK = RolePulseBlock(
    spec=BlockSpec(
        block_id="doppler_cooling",
        label="Doppler cooling",
        description="Near-resonant cooling immediately before state preparation.",
        parameters=pulse_parameters(
            frequency_mhz=-10.0, duration_us=200.0, phase_turns=0.0, amplitude=0.65,
        ),
        required_roles=("cooling",),
        default_order=20,
        include_in_default=True,
        category="preparation",
    ),
    role="cooling",
    preferred_channel="doppler_cooling",
)
