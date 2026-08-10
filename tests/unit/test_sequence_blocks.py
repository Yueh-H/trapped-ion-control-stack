"""Registry-driven experimental blocks and their shared scan address space."""

from __future__ import annotations

import sys
import textwrap

import pytest

from tisl.adapters.artiq_program import ArtiqProgramAdapter, limits_for_readout
from tisl.compiler.blocks import BlockRegistryError, all_blocks, catalog
from tisl.compiler.profiles import magic_reference
from tisl.compiler.sequence import (
    SequenceCompileError,
    compile_sequence,
    default_sequence,
    describe_sequence,
)
from tisl.contracts import (
    BlockRequest,
    RunConfig,
    RunId,
    ScanAxis,
    SequenceConfig,
    SequenceContractError,
)
from tisl.contracts.schedule import ScheduleError, addresses, apply
from tisl.kernels.contract import READOUT_EDGE_COUNTER

QASM = (
    "qubit[2] q;\n"
    "rx(pi) q[0];\n"
    "cx q[0], q[1];\n"
    "measure q[0];\n"
    "measure q[1];\n"
)

EXPECTED = [
    "precooling", "doppler_cooling", "initialization", "gate_operation", "detection"
]
FOUR_SWEEPS = {"freq_mhz", "duration_us", "phase_turns", "amplitude"}


def test_the_default_sequence_is_registry_ordered_not_compiler_hardcoded():
    assert [item["block_id"] for item in catalog()] == EXPECTED
    assert [request.block_id for request in default_sequence(QASM).blocks] == EXPECTED


def test_every_shipped_block_exposes_frequency_time_phase_and_amplitude():
    for block in all_blocks().values():
        declared = {item.parameter_id for item in block.spec.parameters}
        assert FOUR_SWEEPS <= declared, block.spec.block_id


def test_five_blocks_compile_into_one_ordered_schedule():
    schedule = compile_sequence(default_sequence(QASM), magic_reference())
    seen = []
    for op in schedule.ops:
        if not seen or seen[-1] != op.block_id:
            seen.append(op.block_id)
    assert seen == EXPECTED
    assert schedule.readout_qubits == (0, 1)
    assert schedule.channel_roles["precooling"] == "cooling"
    assert schedule.channel_roles["initialization"] == "preparation"


def test_each_block_has_a_first_class_scan_address():
    known = addresses(compile_sequence(default_sequence(QASM), magic_reference()))
    for block_id in EXPECTED:
        for parameter in FOUR_SWEEPS:
            assert f"block:{block_id}.{parameter}" in known


@pytest.mark.parametrize("block_id,parameter,value", [
    ("precooling", "freq_mhz", -25.0),
    ("doppler_cooling", "duration_us", 275.0),
    ("initialization", "phase_turns", 0.25),
    ("gate_operation", "amplitude", 0.3),
    ("detection", "duration_us", 650.0),
])
def test_scanning_a_block_changes_only_that_block(block_id, parameter, value):
    before = compile_sequence(default_sequence(QASM), magic_reference())
    after = apply(before, f"block:{block_id}", parameter, value)
    targeted = [op for op in after.ops if op.block_id == block_id]
    untouched = [
        (left, right) for left, right in zip(before.ops, after.ops, strict=True)
        if left.block_id != block_id
    ]
    assert targeted and all(getattr(op, parameter) == pytest.approx(value) for op in targeted)
    for left, right in untouched:
        # Start times may move when an earlier duration changes; physical fields must not.
        assert (left.duration_us, left.freq_mhz, left.phase_turns, left.amplitude) == pytest.approx(
            (right.duration_us, right.freq_mhz, right.phase_turns, right.amplitude)
        )


def test_unknown_block_parameters_fail_closed():
    config = default_sequence(QASM)
    broken = SequenceConfig(
        blocks=(BlockRequest("precooling", "precooling", parameters={"flavour": 1.0}),)
        + config.blocks[1:],
        qasm=QASM,
        qubits=(0, 1),
    )
    with pytest.raises(Exception, match="unknown parameters"):
        compile_sequence(broken, magic_reference())


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_block_parameters_fail_at_the_contract_boundary(value):
    with pytest.raises(SequenceContractError, match="must be finite"):
        BlockRequest("precooling", "precooling", parameters={"duration_us": value})


def test_enabled_requires_a_json_boolean_instead_of_truthiness():
    payload = default_sequence(QASM).to_dict()
    payload["blocks"][0]["enabled"] = "false"
    with pytest.raises(SequenceContractError, match="JSON boolean"):
        SequenceConfig.from_dict(payload)


def test_declared_qubits_must_fit_the_qasm_register_and_profile():
    config = SequenceConfig(
        blocks=default_sequence(QASM).blocks,
        qasm=QASM,
        qubits=(99,),
    )
    with pytest.raises(SequenceCompileError, match="exceed the QASM register"):
        compile_sequence(config, magic_reference())


def test_sequence_description_connects_blocks_timing_and_addresses():
    payload = describe_sequence(default_sequence(QASM), magic_reference())
    assert [item["instance_id"] for item in payload["blocks"]] == EXPECTED
    assert all(item["block_id"] for item in payload["timing"])
    assert payload["addresses_total"] >= len(EXPECTED) * len(FOUR_SWEEPS)


def test_a_block_axis_executes_through_the_reference_runtime():
    sequence = default_sequence(QASM)
    cfg = RunConfig(
        profile_id="sequence-scan",
        adapter="artiq_program",
        axes=(ScanAxis("block:doppler_cooling", "freq_mhz", -12.0, -8.0, 3),),
        shots=10,
        seed=7,
        analysis="linear",
        extras={"qasm": QASM, "profile": "magic-reference", "sequence": sequence.to_dict()},
    )
    points = []
    ArtiqProgramAdapter().execute(
        cfg,
        RunId.mint("sequence", now="20260806-000000"),
        lambda point: (points.append(point), True)[1],
    )
    assert [point.x for point in points] == [-12.0, -10.0, -8.0]
    assert all(sum(point.counts) == point.shots == 10 for point in points)


def test_run_level_readout_selection_drives_execution_and_evidence_limits():
    qasm = "qubit[1] q;\nrx(pi) q[0];\nmeasure q[0];\n"
    default = default_sequence(qasm)
    sequence = SequenceConfig(blocks=default.blocks, qasm=qasm, qubits=(0,))
    cfg = RunConfig(
        profile_id="sequence-scan",
        adapter="artiq_program",
        axes=(ScanAxis("block:detection", "duration_us", 400.0, 400.0, 1),),
        shots=10,
        seed=7,
        analysis="linear",
        extras={
            "qasm": qasm,
            "profile": "magic-reference",
            "sequence": sequence.to_dict(),
            "readout_source": READOUT_EDGE_COUNTER,
        },
    )
    adapter = ArtiqProgramAdapter()
    points = []
    adapter.execute(
        cfg,
        RunId.mint("readout", now="20260806-000000"),
        lambda point: (points.append(point), True)[1],
    )
    assert len(points) == 1
    assert adapter.capability.extra_limits == limits_for_readout(READOUT_EDGE_COUNTER)


PLUGIN = textwrap.dedent(
    '''
    from tisl.contracts import BlockSpec
    from tisl.compiler.blocks._pulse import RolePulseBlock, pulse_parameters

    BLOCK = RolePulseBlock(
        spec=BlockSpec(
            block_id="spectroscopy_probe",
            label="Spectroscopy probe",
            description="Temporary OCP test block.",
            parameters=pulse_parameters(
                frequency_mhz=1.0, duration_us=10.0, phase_turns=0.0, amplitude=0.2,
            ),
            required_roles=("drive",),
        ),
        role="drive",
    )
    '''
)


@pytest.fixture()
def temporary_block(tmp_path, monkeypatch):
    from tisl.compiler import blocks as block_registry

    plugin_dir = tmp_path / "block_plugins"
    plugin_dir.mkdir()
    monkeypatch.setattr(
        block_registry,
        "__path__",
        [*block_registry.__path__, str(plugin_dir)],
    )
    path = plugin_dir / "spectroscopy_probe.py"
    path.write_text(PLUGIN, encoding="utf-8")
    try:
        yield path
    finally:
        sys.modules.pop("tisl.compiler.blocks.spectroscopy_probe", None)
        sys.modules.pop("tisl.compiler.blocks.spectroscopy_probe_clash", None)
        monkeypatch.undo()
        all_blocks(refresh=True)


def test_adding_one_module_extends_registry_compiler_and_addresses(temporary_block):
    assert "spectroscopy_probe" in all_blocks(refresh=True)
    config = SequenceConfig(
        blocks=(BlockRequest("spectroscopy_probe", "probe_after_init"),),
        qasm=QASM,
        qubits=(0, 1),
    )
    schedule = compile_sequence(config, magic_reference())
    assert schedule.ops[0].block_id == "probe_after_init"
    assert "block:probe_after_init.freq_mhz" in addresses(schedule)


def test_duplicate_plugin_ids_fail_at_discovery(temporary_block):
    clash = temporary_block.with_name("spectroscopy_probe_clash.py")
    clash.write_text(PLUGIN, encoding="utf-8")
    # Keep the tmp_path-owned source available for coverage reporting. The
    # fixture restores the package search path and registry cache.
    with pytest.raises(BlockRegistryError, match="duplicate sequence block id"):
        all_blocks(refresh=True)


def test_mistyped_block_address_is_rejected_with_a_suggestion():
    schedule = compile_sequence(default_sequence(QASM), magic_reference())
    with pytest.raises(ScheduleError, match="did you mean"):
        apply(schedule, "block:doppler_cooling", "frequency_mhz", -9.0)
