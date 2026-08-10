"""Compile an ordered registry-driven block sequence into one pulse schedule."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from ..contracts import BlockRequest, SequenceConfig
from ..contracts.circuit import MEASURE, parse_qasm
from ..contracts.device import DeviceProfile
from ..contracts.schedule import PulseOp, PulseSchedule, apply, resequence
from .blocks import BlockContext, all_blocks, catalog, get_block
from .core import compile_program
from .describe import describe_schedule


class SequenceCompileError(ValueError):
    """The sequence cannot be lowered for the selected profile."""


def default_sequence(qasm: str, qubits: tuple[int, ...] = (0, 1)) -> SequenceConfig:
    """Build the default workflow from plug-in metadata, not a handwritten block list."""
    blocks = sorted(
        (block for block in all_blocks().values() if block.spec.include_in_default),
        key=lambda block: (block.spec.default_order, block.spec.block_id),
    )
    return SequenceConfig(
        blocks=tuple(
            BlockRequest(block_id=block.spec.block_id, instance_id=block.spec.block_id)
            for block in blocks
        ),
        qasm=qasm,
        qubits=qubits,
    )


def compile_sequence(config: SequenceConfig, profile: DeviceProfile) -> PulseSchedule:
    program = parse_qasm(config.qasm).lower()
    invalid_qubits = tuple(
        qubit
        for qubit in config.qubits
        if qubit >= program.n_qubits or qubit >= profile.n_qubits
    )
    if invalid_qubits:
        raise SequenceCompileError(
            f"sequence qubits {list(invalid_qubits)} exceed the QASM register "
            f"({program.n_qubits}) or profile capacity ({profile.n_qubits})"
        )
    gate_schedule = compile_program(program, profile)
    context = BlockContext(profile=profile, gate_schedule=gate_schedule, qubits=config.qubits)

    assembled: list[PulseOp] = []
    cursor = 0.0
    origin_cursor = 0

    for request in config.blocks:
        if not request.enabled:
            continue
        block = get_block(request.block_id)
        missing_roles = [
            role for role in block.spec.required_roles if not profile.channels_with_role(role)
        ]
        if missing_roles:
            raise SequenceCompileError(
                f"{request.instance_id}: profile {profile.device_id!r} is missing "
                f"channel roles {missing_roles}"
            )
        try:
            local = block.lower(request, context)
        except Exception as exc:  # noqa: BLE001 - add block identity to plug-in errors
            raise SequenceCompileError(f"{request.instance_id}: {exc}") from exc
        if not local:
            raise SequenceCompileError(f"{request.instance_id}: block produced no schedule operations")

        local_origins = sorted({op.origin_index for op in local})
        origin_map = {value: origin_cursor + index for index, value in enumerate(local_origins)}
        shifted = tuple(
            replace(
                op,
                start_us=cursor + op.start_us,
                origin_index=origin_map[op.origin_index],
                block_id=request.instance_id,
            )
            for op in local
        )
        assembled.extend(shifted)
        cursor = max(op.end_us for op in shifted)
        origin_cursor += len(local_origins)

    if not assembled:
        raise SequenceCompileError("every sequence block is disabled")

    readout_qubits = tuple(sorted({
        qubit
        for op in assembled if op.origin_kind == MEASURE
        for qubit in op.qubits
    }))
    return resequence(PulseSchedule(
        ops=tuple(assembled),
        modality=gate_schedule.modality,
        device_id=gate_schedule.device_id,
        globals=dict(gate_schedule.globals),
        qubit_params={q: dict(values) for q, values in gate_schedule.qubit_params.items()},
        channel_params={name: dict(values) for name, values in gate_schedule.channel_params.items()},
        channel_roles=dict(gate_schedule.channel_roles),
        readout_qubits=readout_qubits,
        notes=tuple(gate_schedule.notes) + (
            "sequence blocks are software-compiled reference operations; their parameters "
            "are not measurements from a physical device",
        ),
    ))


def describe_sequence(
    config: SequenceConfig,
    profile: DeviceProfile,
    *,
    overrides: dict[str, Any] | None = None,
    max_addresses: int = 800,
) -> dict[str, Any]:
    program = parse_qasm(config.qasm).lower()
    schedule = compile_sequence(config, profile)
    override_values = overrides or {}
    for address in sorted(override_values):
        block, _, parameter = str(address).rpartition(".")
        if not block or not parameter:
            raise SequenceCompileError(
                f"override key {address!r} is not an address like "
                "'block:doppler_cooling.freq_mhz'"
            )
        schedule = apply(schedule, block, parameter, float(override_values[address]))

    result = describe_schedule(
        schedule,
        n_qubits=program.n_qubits,
        native_ops=len(program.ops),
        op_counts=program.counts_by_kind(),
        two_qubit_pairs=program.two_qubit_pairs,
        max_addresses=max_addresses,
    )
    result.update({
        "sequence": config.to_dict(),
        "blocks": [
            {
                **request.to_dict(),
                "label": get_block(request.block_id).spec.label,
                "address_prefix": f"block:{request.instance_id}",
            }
            for request in config.blocks
        ],
        "block_catalog": catalog(),
    })
    return result
