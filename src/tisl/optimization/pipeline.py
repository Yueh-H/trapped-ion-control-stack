"""Service-callable compile → optimize → simulate reference pipeline."""

from __future__ import annotations

import copy
import time
from collections.abc import Iterable

from ..compiler import compile_program
from ..compiler.profile_store import sha256 as profile_sha256
from ..contracts.circuit import MEASURE, NativeOp, NativeProgram, parse_qasm
from ..contracts.device import DeviceProfile
from ..simulation import simulate
from .contracts import (
    MetricSnapshot,
    OptimizationPass,
    OptimizationResult,
    PassContext,
    PassTrace,
)
from .objectives import state_fidelity
from .passes import DEFAULT_PASSES

DEFAULT_SEED = 20260806
MINIMUM_FIDELITY = 1.0 - 1e-10


class OptimizationError(RuntimeError):
    """The optimization request or a pass is invalid."""


class InvalidPassError(OptimizationError):
    """A pass violates the pass contract."""


class SemanticRegressionError(OptimizationError):
    """A pass changes ideal program semantics beyond the accepted tolerance."""


def _elapsed_ms(start_ns: int) -> float:
    return (time.perf_counter_ns() - start_ns) / 1_000_000.0


def _validated_passes(passes: Iterable[OptimizationPass] | None) -> tuple[OptimizationPass, ...]:
    selected = DEFAULT_PASSES if passes is None else tuple(passes)
    seen: set[str] = set()
    validated: list[OptimizationPass] = []
    for index, candidate in enumerate(selected):
        if not isinstance(candidate, OptimizationPass):
            raise InvalidPassError(f"pass {index} does not implement OptimizationPass")
        if not isinstance(candidate.pass_id, str) or not candidate.pass_id.strip():
            raise InvalidPassError(f"pass {index} has an empty pass_id")
        if candidate.pass_id in seen:
            raise InvalidPassError(f"duplicate pass_id {candidate.pass_id!r}")
        seen.add(candidate.pass_id)
        validated.append(candidate)
    return tuple(validated)


def _measurement_targets(program: NativeProgram) -> tuple[int, ...]:
    """Measurement count, order, and target mapping as one stable signature."""
    return tuple(op.q1 for op in program.ops if op.kind == MEASURE)


def _split_measurement_blocks(
    program: NativeProgram,
) -> tuple[tuple[tuple[NativeOp, ...], ...], tuple[NativeOp, ...]]:
    """Remove measurements from pass-visible IR and retain their exact interleave."""
    blocks: list[list[NativeOp]] = [[]]
    measurements: list[NativeOp] = []
    for op in program.ops:
        if op.kind == MEASURE:
            measurements.append(op)
            blocks.append([])
        else:
            blocks[-1].append(op)
    return tuple(tuple(block) for block in blocks), tuple(measurements)


def _interleave_measurements(
    blocks: tuple[tuple[NativeOp, ...], ...],
    measurements: tuple[NativeOp, ...],
    template: NativeProgram,
) -> NativeProgram:
    if len(blocks) != len(measurements) + 1:
        raise OptimizationError("internal measurement-block topology is inconsistent")
    ops: list[NativeOp] = []
    for index, block in enumerate(blocks):
        ops.extend(block)
        if index < len(measurements):
            ops.append(measurements[index])
    return NativeProgram(ops=tuple(ops), n_qubits=template.n_qubits, source=template.source)


def optimize_program(
    program: NativeProgram,
    *,
    seed: int = DEFAULT_SEED,
    passes: Iterable[OptimizationPass] | None = None,
) -> tuple[NativeProgram, tuple[PassTrace, ...]]:
    """Apply passes in order and reject the first ideal-semantic regression."""
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        raise OptimizationError(f"seed must be a non-negative integer, got {seed!r}")

    selected = _validated_passes(passes)
    context = PassContext(seed=seed)
    blocks, measurements = _split_measurement_blocks(program)
    measurement_targets = _measurement_targets(program)
    current = _interleave_measurements(blocks, measurements, program)
    current_state = simulate(current)
    trace: list[PassTrace] = []

    for candidate in selected:
        transformed_blocks = []
        for block_index, block in enumerate(blocks):
            unitary_block = NativeProgram(
                ops=block, n_qubits=program.n_qubits, source=program.source
            )
            try:
                # A fresh copy prevents a stateful pass from carrying an operation across
                # a measurement barrier through instance state.
                isolated_pass = copy.deepcopy(candidate)
                transformed = isolated_pass.apply(unitary_block, context)
            except Exception as exc:
                raise InvalidPassError(
                    f"pass {candidate.pass_id!r} failed in unitary block {block_index}: {exc}"
                ) from exc
            if not isinstance(transformed, NativeProgram):
                raise InvalidPassError(
                    f"pass {candidate.pass_id!r} returned {type(transformed).__name__}, "
                    "expected NativeProgram"
                )
            if transformed.n_qubits != program.n_qubits:
                raise InvalidPassError(
                    f"pass {candidate.pass_id!r} changed n_qubits from "
                    f"{program.n_qubits} to {transformed.n_qubits} in block {block_index}"
                )
            if any(op.kind == MEASURE for op in transformed.ops):
                raise InvalidPassError(
                    f"pass {candidate.pass_id!r} introduced MEASURE into unitary block "
                    f"{block_index}; measurement topology is owned by the pipeline"
                )
            transformed_blocks.append(transformed.ops)

        following_blocks = tuple(transformed_blocks)
        following = _interleave_measurements(following_blocks, measurements, program)
        if _measurement_targets(following) != measurement_targets:
            raise OptimizationError("internal error: measurement topology changed during interleave")

        try:
            following_state = simulate(following)
            fidelity = state_fidelity(current_state, following_state)
        except Exception as exc:
            raise InvalidPassError(
                f"pass {candidate.pass_id!r} produced an unsimulatable program: {exc}"
            ) from exc
        if fidelity < MINIMUM_FIDELITY:
            raise SemanticRegressionError(
                f"pass {candidate.pass_id!r} changed ideal semantics: fidelity={fidelity:.12g}"
            )

        trace.append(PassTrace(
            pass_id=candidate.pass_id,
            before_operations=len(current.ops),
            after_operations=len(following.ops),
            changed=following != current,
            fidelity=fidelity,
        ))
        current, current_state = following, following_state
        blocks = following_blocks

    return current, tuple(trace)


def compile_optimize_simulate(
    qasm: str,
    profile: DeviceProfile,
    *,
    seed: int = DEFAULT_SEED,
    passes: Iterable[OptimizationPass] | None = None,
) -> OptimizationResult:
    """Run the reference vertical slice and return JSON-safe provenance and metrics."""
    program = parse_qasm(qasm).lower()

    started = time.perf_counter_ns()
    before_schedule = compile_program(program, profile)
    before_compile_ms = _elapsed_ms(started)

    started = time.perf_counter_ns()
    before_state = simulate(program)
    before_simulate_ms = _elapsed_ms(started)

    started = time.perf_counter_ns()
    optimized, trace = optimize_program(program, seed=seed, passes=passes)
    optimize_ms = _elapsed_ms(started)

    started = time.perf_counter_ns()
    after_schedule = compile_program(optimized, profile)
    after_compile_ms = _elapsed_ms(started)

    started = time.perf_counter_ns()
    after_state = simulate(optimized)
    after_simulate_ms = _elapsed_ms(started)

    fidelity = state_fidelity(before_state, after_state)
    if fidelity < MINIMUM_FIDELITY:
        raise SemanticRegressionError(
            f"optimized program changed ideal semantics: fidelity={fidelity:.12g}"
        )

    return OptimizationResult(
        seed=seed,
        profile_id=profile.device_id,
        profile_hash=profile_sha256(profile),
        before=MetricSnapshot(
            operations=len(program.ops),
            pulses=len(before_schedule.ops),
            duration_us=before_schedule.duration_us,
            compile_latency_ms=before_compile_ms,
            simulate_latency_ms=before_simulate_ms,
        ),
        after=MetricSnapshot(
            operations=len(optimized.ops),
            pulses=len(after_schedule.ops),
            duration_us=after_schedule.duration_us,
            compile_latency_ms=after_compile_ms,
            simulate_latency_ms=after_simulate_ms,
        ),
        trace=trace,
        fidelity=fidelity,
        optimize_latency_ms=optimize_ms,
        readout_qubits=optimized.measured_qubits,
        before_probabilities=tuple(before_state.probabilities()),
        after_probabilities=tuple(after_state.probabilities()),
    )
