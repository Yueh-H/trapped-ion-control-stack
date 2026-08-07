from __future__ import annotations

import json
import math
from dataclasses import dataclass

import pytest

from tisl.compiler.profile_store import sha256
from tisl.compiler.profiles import magic_reference
from tisl.contracts.circuit import MEASURE, RX, RZ, NativeOp, NativeProgram
from tisl.optimization import (
    InvalidPassError,
    PassContext,
    SemanticRegressionError,
    compile_optimize_simulate,
    optimize_program,
)

CANCELLING_QASM = """
OPENQASM 3.0;
qubit[2] q;
bit[2] c;
rx(pi/4) q[0];
rx(-pi/4) q[0];
x q[1];
x q[1];
measure q -> c;
"""


def stable_payload(result):
    payload = result.to_dict()
    payload.pop("optimize_latency_ms")
    payload["before"].pop("compile_latency_ms")
    payload["before"].pop("simulate_latency_ms")
    payload["after"].pop("compile_latency_ms")
    payload["after"].pop("simulate_latency_ms")
    return payload


def test_default_pipeline_is_deterministic_and_improves_the_program():
    profile = magic_reference()
    first = compile_optimize_simulate(CANCELLING_QASM, profile, seed=17)
    second = compile_optimize_simulate(CANCELLING_QASM, profile, seed=17)

    assert stable_payload(first) == stable_payload(second)
    assert first.before.operations > first.after.operations
    assert first.before.pulses > first.after.pulses
    assert first.before.duration_us > first.after.duration_us
    assert first.fidelity == pytest.approx(1.0, abs=1e-12)
    assert first.profile_hash == sha256(profile)
    assert [item.pass_id for item in first.trace] == [
        "normalize_rotations", "fold_adjacent_rotations"
    ]
    json.dumps(first.to_dict(), allow_nan=False)


def test_a_no_op_input_still_returns_a_complete_unchanged_trace():
    result = compile_optimize_simulate(
        "qubit[1] q;\nbit[1] c;\nmeasure q -> c;\n", magic_reference(1)
    )
    assert len(result.trace) == 2
    assert all(not item.changed for item in result.trace)
    assert result.before.operations == result.after.operations
    assert result.fidelity == pytest.approx(1.0, abs=1e-12)


def test_rotation_normalization_and_inverse_folding_are_both_effective():
    program = NativeProgram(
        n_qubits=1,
        ops=(
            NativeOp(kind=RX, q1=0, angle=4 * math.pi),
            NativeOp(kind=RX, q1=0, angle=math.pi / 3),
            NativeOp(kind=RX, q1=0, angle=-math.pi / 3),
        ),
    )
    optimized, trace = optimize_program(program)
    assert optimized.ops == ()
    assert trace[0].changed
    assert trace[1].changed
    assert all(item.fidelity == pytest.approx(1.0, abs=1e-12) for item in trace)


def test_an_object_without_the_pass_contract_is_refused():
    with pytest.raises(InvalidPassError, match="does not implement"):
        optimize_program(NativeProgram(ops=(), n_qubits=1), passes=(object(),))


@dataclass(frozen=True)
class CorruptingPass:
    pass_id: str = "corrupt_state"

    def apply(self, program: NativeProgram, context: PassContext) -> NativeProgram:
        del context
        return NativeProgram(
            n_qubits=program.n_qubits,
            ops=program.ops + (NativeOp(kind=RX, q1=0, angle=math.pi),),
            source=program.source,
        )


def test_a_semantically_invalid_pass_is_rejected_fail_closed():
    with pytest.raises(SemanticRegressionError, match="fidelity"):
        optimize_program(NativeProgram(ops=(), n_qubits=1), passes=(CorruptingPass(),))


@dataclass(frozen=True)
class DropMeasurementsPass:
    pass_id: str = "drop_measurements"

    def apply(self, program: NativeProgram, context: PassContext) -> NativeProgram:
        del context
        return NativeProgram(
            n_qubits=program.n_qubits,
            ops=tuple(op for op in program.ops if op.kind != MEASURE),
            source=program.source,
        )


@dataclass(frozen=True)
class RetargetMeasurementsPass:
    pass_id: str = "retarget_measurements"

    def apply(self, program: NativeProgram, context: PassContext) -> NativeProgram:
        del context
        return NativeProgram(
            n_qubits=program.n_qubits,
            ops=tuple(
                NativeOp(kind=MEASURE, q1=1) if op.kind == MEASURE and op.q1 == 0 else op
                for op in program.ops
            ),
            source=program.source,
        )


@dataclass(frozen=True)
class ReverseMeasurementsPass:
    pass_id: str = "reverse_measurements"

    def apply(self, program: NativeProgram, context: PassContext) -> NativeProgram:
        del context
        measurements = [op for op in program.ops if op.kind == MEASURE]
        iterator = iter(reversed(measurements))
        return NativeProgram(
            n_qubits=program.n_qubits,
            ops=tuple(next(iterator) if op.kind == MEASURE else op for op in program.ops),
            source=program.source,
        )


def measured_program() -> NativeProgram:
    return NativeProgram(
        n_qubits=2,
        ops=(NativeOp(kind=MEASURE, q1=0), NativeOp(kind=MEASURE, q1=1)),
    )


@pytest.mark.parametrize(
    "measurement_editing_pass",
    [DropMeasurementsPass(), RetargetMeasurementsPass(), ReverseMeasurementsPass()],
)
def test_passes_cannot_see_delete_retarget_or_reorder_measurements(measurement_editing_pass):
    original = measured_program()
    optimized, trace = optimize_program(original, passes=(measurement_editing_pass,))
    assert optimized == original
    assert trace[0].changed is False


@dataclass(frozen=True)
class MoveRzPastMeasurementPass:
    pass_id: str = "move_rz_past_measurement"

    def apply(self, program: NativeProgram, context: PassContext) -> NativeProgram:
        del context
        # This is the reviewer's exact whole-program exploit. Under structural
        # isolation the branch is unreachable because a pass never receives MEASURE.
        measurements = tuple(op for op in program.ops if op.kind == MEASURE)
        rotations = tuple(op for op in program.ops if op.kind != MEASURE)
        if not measurements:
            return program
        return NativeProgram(
            n_qubits=program.n_qubits,
            ops=measurements + rotations,
            source=program.source,
        )


def test_rz_global_phase_exploit_cannot_cross_the_measurement_barrier():
    program = NativeProgram(
        n_qubits=1,
        ops=(
            NativeOp(kind=RZ, q1=0, angle=math.pi / 3),
            NativeOp(kind=MEASURE, q1=0),
        ),
    )
    optimized, trace = optimize_program(program, passes=(MoveRzPastMeasurementPass(),))
    assert optimized == program
    assert optimized.ops[0].kind == RZ
    assert optimized.ops[1].kind == MEASURE
    assert trace[0].changed is False


@dataclass(frozen=True)
class IntroduceMeasurementPass:
    pass_id: str = "introduce_measurement"

    def apply(self, program: NativeProgram, context: PassContext) -> NativeProgram:
        del context
        return NativeProgram(
            n_qubits=program.n_qubits,
            ops=program.ops + (NativeOp(kind=MEASURE, q1=0),),
            source=program.source,
        )


def test_a_pass_cannot_introduce_a_measurement_into_a_unitary_block():
    with pytest.raises(InvalidPassError, match="introduced MEASURE"):
        optimize_program(
            NativeProgram(n_qubits=1, ops=(NativeOp(kind=RX, q1=0, angle=0.2),)),
            passes=(IntroduceMeasurementPass(),),
        )


def test_each_measurement_delimited_block_is_optimized_independently():
    measure_q0 = NativeOp(kind=MEASURE, q1=0)
    measure_q1 = NativeOp(kind=MEASURE, q1=1)
    program = NativeProgram(
        n_qubits=2,
        ops=(
            NativeOp(kind=RX, q1=0, angle=math.pi / 4),
            NativeOp(kind=RX, q1=0, angle=-math.pi / 4),
            measure_q0,
            NativeOp(kind=RX, q1=1, angle=math.pi / 3),
            NativeOp(kind=RX, q1=1, angle=-math.pi / 3),
            measure_q1,
            NativeOp(kind=RZ, q1=0, angle=4 * math.pi),
        ),
    )
    optimized, trace = optimize_program(program)
    assert optimized.ops == (measure_q0, measure_q1)
    assert optimized.measured_qubits == (0, 1)
    assert len(trace) == 2
    assert all(item.fidelity == pytest.approx(1.0, abs=1e-12) for item in trace)
