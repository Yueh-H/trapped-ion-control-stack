from ...contracts import BlockSpec
from ._pulse import RolePulseBlock, pulse_parameters

BLOCK = RolePulseBlock(
    spec=BlockSpec(
        block_id="initialization",
        label="Initialization",
        description="Prepare the declared qubits before coherent control.",
        parameters=pulse_parameters(
            frequency_mhz=0.0, duration_us=50.0, phase_turns=0.0, amplitude=0.4,
        ),
        required_roles=("preparation",),
        default_order=30,
        include_in_default=True,
        category="preparation",
    ),
    role="preparation",
    preferred_channel="initialization",
    attach_qubits=True,
)
