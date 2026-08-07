"""Deterministic compiler verification for the clean-room ideal model.

QASM parsing/lowering produces a ``NativeProgram`` before the comparison.  The
verifier then compares two executable paths:

``lowered NativeProgram -> ideal state-vector distribution``
``lowered NativeProgram -> PulseSchedule -> reconstructed NativeProgram -> distribution``

Agreement is useful executable evidence for the schedule round trip.  It does not
validate QASM parsing/lowering, and it is not a formal QCEC proof,
independent-simulator agreement, or evidence about hardware.  Those boundaries
are carried by every report rather than left to documentation.
"""

from __future__ import annotations

import enum
import hashlib
import json
import math
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Any, Iterable

from ..contracts.circuit import (
    IDLE,
    MEASURE,
    SUPPORTED_GATES,
    CircuitError,
    CircuitParseError,
    NativeProgram,
    parse_qasm,
)
from ..contracts.device import DeviceProfile
from ..simulation import SimulationError, simulate
from .core import CompileError, compile_program, reconstruct_program
from .profile_store import sha256 as profile_sha256


SCHEMA_VERSION = "tisl.compiler-verification/v1"
BASELINE_SCHEMA_VERSION = "tisl.compiler-baseline/v1"
VERIFIER_VERSION = "1.0.0"
DEFAULT_TOOLCHAIN_ID = "tisl-cleanroom-compiler/v1"
DEFAULT_TV_LIMIT = 1e-9
DEFAULT_BH_MINIMUM = 1.0 - 1e-12

DOES_NOT_PROVE: tuple[str, ...] = (
    "QASM parsing or high-level-to-NativeProgram lowering correctness; both compared paths start after lowering",
    "formal QCEC or equivalence for circuits outside the verified input",
    "agreement between independent simulators; both paths use the same ideal state-vector engine",
    "hardware timing, noise, decoherence, crosstalk, calibration error, or device fidelity",
    "compatibility with any vendor compiler, binary, gateware, or private protocol",
)

# Compiler modalities are imported lazily by compile_program.  The verifier owns
# this lock so concurrent verification cannot observe partially initialized module
# discovery state.  It does not claim to serialize unrelated direct compiler calls.
_VERIFICATION_COMPILE_LOCK = threading.RLock()


class FailureKind(enum.Enum):
    UNSUPPORTED_GATE = "unsupported_gate"
    PARSE_ERROR = "parse_error"
    COMPILE_ERROR = "compile_error"
    SIMULATION_ERROR = "simulation_error"
    INJECTION_NOT_APPLICABLE = "injection_not_applicable"
    DISTRIBUTION_MISMATCH = "distribution_mismatch"


class VerificationInjection(enum.Enum):
    NONE = "none"
    HALF_ANGLE_NATIVE = "half_angle_native"


class BaselineVerdict(enum.Enum):
    MATCH = "match"
    TOOLCHAIN_DRIFT = "toolchain_drift"
    BEHAVIOR_REGRESSION = "behavior_regression"


@dataclass(frozen=True, slots=True)
class DistributionMetrics:
    total_variation: float
    bhattacharyya_coefficient: float

    def to_dict(self) -> dict[str, float]:
        return {
            "total_variation": self.total_variation,
            "bhattacharyya_coefficient": self.bhattacharyya_coefficient,
        }


@dataclass(frozen=True, slots=True)
class VerificationFailure:
    kind: FailureKind
    circuit_id: str
    message: str
    observed_total_variation: float | None = None
    allowed_total_variation: float | None = None
    operation_index: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "circuit_id": self.circuit_id,
            "message": self.message,
            "observed_total_variation": self.observed_total_variation,
            "allowed_total_variation": self.allowed_total_variation,
            "operation_index": self.operation_index,
        }


@dataclass(frozen=True, slots=True)
class CompilerVerificationReport:
    circuit_id: str
    qasm_sha256: str
    profile_id: str
    profile_sha256: str
    supported_gates: tuple[str, ...]
    injection: VerificationInjection
    lowered_distribution: tuple[float, ...]
    reconstructed_distribution: tuple[float, ...]
    metrics: DistributionMetrics | None
    equivalent: bool
    lowered_operation_count: int
    pulse_count: int
    schedule_sha256: str | None
    lowered_program_sha256: str | None
    reconstructed_program_sha256: str | None
    failure: VerificationFailure | None = None
    schema_version: str = SCHEMA_VERSION
    verifier_version: str = VERIFIER_VERSION
    simulation_model: str = "ideal_statevector"
    claim_level: str = "software_simulated"
    synthetic: bool = True
    hardware_claim_eligible: bool = False
    does_not_prove: tuple[str, ...] = DOES_NOT_PROVE

    @property
    def success(self) -> bool:
        return self.failure is None and self.equivalent

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "verifier_version": self.verifier_version,
            "circuit_id": self.circuit_id,
            "qasm_sha256": self.qasm_sha256,
            "profile_id": self.profile_id,
            "profile_sha256": self.profile_sha256,
            "supported_gates": list(self.supported_gates),
            "injection": self.injection.value,
            "simulation_model": self.simulation_model,
            "lowered_distribution": list(self.lowered_distribution),
            "reconstructed_distribution": list(self.reconstructed_distribution),
            "metrics": self.metrics.to_dict() if self.metrics else None,
            "equivalent": self.equivalent,
            "success": self.success,
            "lowered_operation_count": self.lowered_operation_count,
            "pulse_count": self.pulse_count,
            "schedule_sha256": self.schedule_sha256,
            "lowered_program_sha256": self.lowered_program_sha256,
            "reconstructed_program_sha256": self.reconstructed_program_sha256,
            "failure": self.failure.to_dict() if self.failure else None,
            "claim_level": self.claim_level,
            "synthetic": self.synthetic,
            "hardware_claim_eligible": self.hardware_claim_eligible,
            "does_not_prove": list(self.does_not_prove),
        }

    def canonical_bytes(self) -> bytes:
        return _canonical_bytes(self.to_dict())


@dataclass(frozen=True, slots=True)
class ConcurrentVerificationReport:
    circuit_id: str
    workers: int
    repeats: int
    report_sha256s: tuple[str, ...]
    byte_equivalent: bool
    lock_scope: str = "tisl.compiler.verification.compile_program"
    schema_version: str = SCHEMA_VERSION
    does_not_prove: tuple[str, ...] = DOES_NOT_PROVE

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "circuit_id": self.circuit_id,
            "workers": self.workers,
            "repeats": self.repeats,
            "report_sha256s": list(self.report_sha256s),
            "unique_report_sha256s": sorted(set(self.report_sha256s)),
            "byte_equivalent": self.byte_equivalent,
            "lock_scope": self.lock_scope,
            "does_not_prove": list(self.does_not_prove),
        }


@dataclass(frozen=True, slots=True)
class CompilerBaseline:
    circuit_id: str
    qasm_sha256: str
    profile_sha256: str
    behavior_sha256: str
    toolchain_id: str
    report_schema_version: str
    schema_version: str = BASELINE_SCHEMA_VERSION

    def to_dict(self) -> dict[str, str]:
        return {
            "schema_version": self.schema_version,
            "circuit_id": self.circuit_id,
            "qasm_sha256": self.qasm_sha256,
            "profile_sha256": self.profile_sha256,
            "behavior_sha256": self.behavior_sha256,
            "toolchain_id": self.toolchain_id,
            "report_schema_version": self.report_schema_version,
        }


@dataclass(frozen=True, slots=True)
class BaselineComparison:
    verdict: BaselineVerdict
    circuit_id: str
    baseline_behavior_sha256: str
    observed_behavior_sha256: str
    baseline_toolchain_id: str
    observed_toolchain_id: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {
            "verdict": self.verdict.value,
            "circuit_id": self.circuit_id,
            "baseline_behavior_sha256": self.baseline_behavior_sha256,
            "observed_behavior_sha256": self.observed_behavior_sha256,
            "baseline_toolchain_id": self.baseline_toolchain_id,
            "observed_toolchain_id": self.observed_toolchain_id,
            "message": self.message,
        }


def distribution_metrics(
    lowered: Iterable[float], reconstructed: Iterable[float],
) -> DistributionMetrics:
    """Calculate TV distance and Bhattacharyya coefficient from two distributions."""
    left = tuple(float(value) for value in lowered)
    right = tuple(float(value) for value in reconstructed)
    if not left or len(left) != len(right):
        raise ValueError("distributions must be non-empty and have equal length")
    if any(not math.isfinite(value) or value < 0.0 for value in left + right):
        raise ValueError("distribution entries must be finite and non-negative")
    if not math.isclose(sum(left), 1.0, abs_tol=1e-9):
        raise ValueError(f"lowered distribution sums to {sum(left):.12g}, expected 1")
    if not math.isclose(sum(right), 1.0, abs_tol=1e-9):
        raise ValueError(
            f"reconstructed distribution sums to {sum(right):.12g}, expected 1"
        )
    tv = 0.5 * sum(abs(a - b) for a, b in zip(left, right, strict=True))
    bh = sum(math.sqrt(a * b) for a, b in zip(left, right, strict=True))
    return DistributionMetrics(
        total_variation=min(1.0, max(0.0, tv)),
        bhattacharyya_coefficient=min(1.0, max(0.0, bh)),
    )


def verify_circuit(
    qasm: str,
    profile: DeviceProfile,
    *,
    circuit_id: str,
    injection: VerificationInjection = VerificationInjection.NONE,
    tv_limit: float = DEFAULT_TV_LIMIT,
    bh_minimum: float = DEFAULT_BH_MINIMUM,
) -> CompilerVerificationReport:
    """Compare lowered/reconstructed ideal distributions without raising expected failures."""
    if not isinstance(circuit_id, str) or not circuit_id.strip():
        raise ValueError("circuit_id must be a non-empty string")
    if isinstance(injection, str):
        injection = VerificationInjection(injection)
    if not 0.0 <= tv_limit <= 1.0:
        raise ValueError("tv_limit must be in [0, 1]")
    if not 0.0 <= bh_minimum <= 1.0:
        raise ValueError("bh_minimum must be in [0, 1]")

    qasm_hash = _sha256_text(qasm)
    profile_hash = profile_sha256(profile)
    try:
        lowered_program = parse_qasm(qasm).lower()
    except CircuitParseError as exc:
        kind = (
            FailureKind.UNSUPPORTED_GATE
            if "does not map to any native primitive" in str(exc)
            else FailureKind.PARSE_ERROR
        )
        return _failed_report(
            circuit_id, qasm_hash, profile, profile_hash, injection,
            VerificationFailure(kind, circuit_id, str(exc)),
        )
    except CircuitError as exc:
        return _failed_report(
            circuit_id, qasm_hash, profile, profile_hash, injection,
            VerificationFailure(FailureKind.PARSE_ERROR, circuit_id, str(exc)),
        )

    try:
        with _VERIFICATION_COMPILE_LOCK:
            schedule = compile_program(lowered_program, profile)
        reconstructed_program = reconstruct_program(schedule, profile)
    except CompileError as exc:
        return _failed_report(
            circuit_id, qasm_hash, profile, profile_hash, injection,
            VerificationFailure(FailureKind.COMPILE_ERROR, circuit_id, str(exc)),
            lowered_operation_count=len(lowered_program.ops),
        )

    injected_index: int | None = None
    if injection is VerificationInjection.HALF_ANGLE_NATIVE:
        reconstructed_program, injected_index = _inject_half_angle(reconstructed_program)
        if injected_index is None:
            return _failed_report(
                circuit_id, qasm_hash, profile, profile_hash, injection,
                VerificationFailure(
                    FailureKind.INJECTION_NOT_APPLICABLE,
                    circuit_id,
                    "half-angle injection needs a non-zero native rotation",
                ),
                lowered_operation_count=len(lowered_program.ops),
                pulse_count=len(schedule.ops),
                schedule_sha256=_sha256_json(schedule.to_dict()),
            )

    try:
        lowered_distribution = tuple(simulate(lowered_program).probabilities())
        reconstructed_distribution = tuple(simulate(reconstructed_program).probabilities())
        metrics = distribution_metrics(lowered_distribution, reconstructed_distribution)
    except (SimulationError, ValueError) as exc:
        return _failed_report(
            circuit_id, qasm_hash, profile, profile_hash, injection,
            VerificationFailure(FailureKind.SIMULATION_ERROR, circuit_id, str(exc)),
            lowered_operation_count=len(lowered_program.ops),
            pulse_count=len(schedule.ops),
            schedule_sha256=_sha256_json(schedule.to_dict()),
        )

    equivalent = (
        metrics.total_variation <= tv_limit
        and metrics.bhattacharyya_coefficient >= bh_minimum
    )
    failure = None
    if not equivalent:
        failure = VerificationFailure(
            FailureKind.DISTRIBUTION_MISMATCH,
            circuit_id,
            f"circuit {circuit_id!r}: TV {metrics.total_variation:.12g} exceeds "
            f"{tv_limit:.12g} or Bhattacharyya {metrics.bhattacharyya_coefficient:.12g} "
            f"is below {bh_minimum:.12g}",
            observed_total_variation=metrics.total_variation,
            allowed_total_variation=tv_limit,
            operation_index=injected_index,
        )
    return CompilerVerificationReport(
        circuit_id=circuit_id,
        qasm_sha256=qasm_hash,
        profile_id=profile.device_id,
        profile_sha256=profile_hash,
        supported_gates=SUPPORTED_GATES,
        injection=injection,
        lowered_distribution=lowered_distribution,
        reconstructed_distribution=reconstructed_distribution,
        metrics=metrics,
        equivalent=equivalent,
        lowered_operation_count=len(lowered_program.ops),
        pulse_count=len(schedule.ops),
        schedule_sha256=_sha256_json(schedule.to_dict()),
        lowered_program_sha256=_sha256_json(lowered_program.flatten()),
        reconstructed_program_sha256=_sha256_json(reconstructed_program.flatten()),
        failure=failure,
    )


def verify_concurrently(
    qasm: str,
    profile: DeviceProfile,
    *,
    circuit_id: str,
    workers: int = 4,
    repeats: int = 12,
) -> ConcurrentVerificationReport:
    """Run identical verification calls concurrently and compare canonical report bytes."""
    if not 1 <= workers <= 32:
        raise ValueError("workers must be in 1..32")
    if not 2 <= repeats <= 256:
        raise ValueError("repeats must be in 2..256")

    def run_once(_index: int) -> CompilerVerificationReport:
        return verify_circuit(qasm, profile, circuit_id=circuit_id)

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="tisl-compile-verify") as pool:
        reports = tuple(pool.map(run_once, range(repeats)))
    digests = tuple(hashlib.sha256(report.canonical_bytes()).hexdigest() for report in reports)
    return ConcurrentVerificationReport(
        circuit_id=circuit_id,
        workers=workers,
        repeats=repeats,
        report_sha256s=digests,
        byte_equivalent=len(set(digests)) == 1,
    )


def freeze_baseline(
    report: CompilerVerificationReport,
    *,
    toolchain_id: str = DEFAULT_TOOLCHAIN_ID,
) -> CompilerBaseline:
    if not report.success:
        raise ValueError("only a successful equivalent report can become a baseline")
    if not toolchain_id.strip():
        raise ValueError("toolchain_id must be non-empty")
    return CompilerBaseline(
        circuit_id=report.circuit_id,
        qasm_sha256=report.qasm_sha256,
        profile_sha256=report.profile_sha256,
        behavior_sha256=behavior_sha256(report),
        toolchain_id=toolchain_id,
        report_schema_version=report.schema_version,
    )


def compare_baseline(
    report: CompilerVerificationReport,
    baseline: CompilerBaseline,
    *,
    toolchain_id: str = DEFAULT_TOOLCHAIN_ID,
) -> BaselineComparison:
    observed = behavior_sha256(report)
    if observed != baseline.behavior_sha256:
        verdict = BaselineVerdict.BEHAVIOR_REGRESSION
        message = "compiler behavior differs from the frozen baseline"
    elif toolchain_id != baseline.toolchain_id:
        verdict = BaselineVerdict.TOOLCHAIN_DRIFT
        message = "toolchain identity changed while frozen compiler behavior remained equal"
    else:
        verdict = BaselineVerdict.MATCH
        message = "toolchain identity and frozen compiler behavior both match"
    return BaselineComparison(
        verdict=verdict,
        circuit_id=report.circuit_id,
        baseline_behavior_sha256=baseline.behavior_sha256,
        observed_behavior_sha256=observed,
        baseline_toolchain_id=baseline.toolchain_id,
        observed_toolchain_id=toolchain_id,
        message=message,
    )


def behavior_sha256(report: CompilerVerificationReport) -> str:
    """Hash compiler behavior while deliberately excluding toolchain identity."""
    payload = {
        "circuit_id": report.circuit_id,
        "qasm_sha256": report.qasm_sha256,
        "profile_sha256": report.profile_sha256,
        "lowered_distribution": report.lowered_distribution,
        "reconstructed_distribution": report.reconstructed_distribution,
        "metrics": report.metrics.to_dict() if report.metrics else None,
        "equivalent": report.equivalent,
        "schedule_sha256": report.schedule_sha256,
        "lowered_program_sha256": report.lowered_program_sha256,
        "reconstructed_program_sha256": report.reconstructed_program_sha256,
        "failure": report.failure.to_dict() if report.failure else None,
    }
    return hashlib.sha256(_canonical_bytes(payload)).hexdigest()


def _inject_half_angle(program: NativeProgram) -> tuple[NativeProgram, int | None]:
    for index, op in enumerate(program.ops):
        if op.kind not in (IDLE, MEASURE) and abs(op.angle) > 1e-15:
            operations = list(program.ops)
            operations[index] = replace(op, angle=op.angle / 2.0)
            return NativeProgram(
                ops=tuple(operations),
                n_qubits=program.n_qubits,
                source=f"{program.source}:injected-half-angle",
            ), index
    return program, None


def _failed_report(
    circuit_id: str,
    qasm_hash: str,
    profile: DeviceProfile,
    profile_hash: str,
    injection: VerificationInjection,
    failure: VerificationFailure,
    *,
    lowered_operation_count: int = 0,
    pulse_count: int = 0,
    schedule_sha256: str | None = None,
) -> CompilerVerificationReport:
    return CompilerVerificationReport(
        circuit_id=circuit_id,
        qasm_sha256=qasm_hash,
        profile_id=profile.device_id,
        profile_sha256=profile_hash,
        supported_gates=SUPPORTED_GATES,
        injection=injection,
        lowered_distribution=(),
        reconstructed_distribution=(),
        metrics=None,
        equivalent=False,
        lowered_operation_count=lowered_operation_count,
        pulse_count=pulse_count,
        schedule_sha256=schedule_sha256,
        lowered_program_sha256=None,
        reconstructed_program_sha256=None,
        failure=failure,
    )


def _canonical_bytes(payload: Any) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def _sha256_json(payload: Any) -> str:
    return hashlib.sha256(_canonical_bytes(payload)).hexdigest()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


__all__ = [
    "BASELINE_SCHEMA_VERSION",
    "DEFAULT_BH_MINIMUM",
    "DEFAULT_TOOLCHAIN_ID",
    "DEFAULT_TV_LIMIT",
    "DOES_NOT_PROVE",
    "SCHEMA_VERSION",
    "VERIFIER_VERSION",
    "BaselineComparison",
    "BaselineVerdict",
    "CompilerBaseline",
    "CompilerVerificationReport",
    "ConcurrentVerificationReport",
    "DistributionMetrics",
    "FailureKind",
    "VerificationFailure",
    "VerificationInjection",
    "behavior_sha256",
    "compare_baseline",
    "distribution_metrics",
    "freeze_baseline",
    "verify_circuit",
    "verify_concurrently",
]
