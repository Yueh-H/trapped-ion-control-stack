from __future__ import annotations

import json
import math
from dataclasses import FrozenInstanceError

import pytest

from tisl.compiler.profiles import magic_reference
from tisl.compiler.verification import (
    BASELINE_SCHEMA_VERSION,
    SCHEMA_VERSION,
    BaselineVerdict,
    FailureKind,
    VerificationInjection,
    compare_baseline,
    distribution_metrics,
    freeze_baseline,
    verify_circuit,
    verify_concurrently,
)


QASM = "qubit[1] q; rx(pi) q[0]; measure q[0];"


def test_distribution_metrics_are_calculated_from_both_distributions():
    metrics = distribution_metrics((1.0, 0.0), (0.5, 0.5))

    assert metrics.total_variation == pytest.approx(0.5)
    assert metrics.bhattacharyya_coefficient == pytest.approx(math.sqrt(0.5))
    with pytest.raises(ValueError, match="equal length"):
        distribution_metrics((1.0,), (0.5, 0.5))


def test_success_report_is_immutable_json_safe_and_carries_claim_boundaries():
    report = verify_circuit(QASM, magic_reference(1), circuit_id="rx-pi")

    assert report.success
    assert report.equivalent
    assert report.metrics is not None
    assert report.metrics.total_variation == pytest.approx(0.0, abs=1e-12)
    assert report.metrics.bhattacharyya_coefficient == pytest.approx(1.0, abs=1e-12)
    assert report.schedule_sha256 and len(report.schedule_sha256) == 64
    assert report.lowered_program_sha256 and len(report.lowered_program_sha256) == 64
    assert (
        report.reconstructed_program_sha256
        and len(report.reconstructed_program_sha256) == 64
    )
    assert report.supported_gates
    assert report.does_not_prove
    assert any("formal QCEC" in limit for limit in report.does_not_prove)
    assert any("lowering correctness" in limit for limit in report.does_not_prove)
    assert report.synthetic is True
    assert report.hardware_claim_eligible is False
    payload = json.loads(report.canonical_bytes())
    assert payload["schema_version"] == SCHEMA_VERSION
    assert "lowered_distribution" in payload
    assert "reconstructed_distribution" in payload
    assert "abstract_distribution" not in payload
    with pytest.raises(FrozenInstanceError):
        report.equivalent = False  # type: ignore[misc]


def test_unsupported_gate_returns_a_structured_failure_instead_of_generic_exception():
    report = verify_circuit(
        "qubit[3] q; toffoli q[0], q[1], q[2];",
        magic_reference(3),
        circuit_id="unsupported-toffoli",
    )

    assert not report.success
    assert report.failure is not None
    assert report.failure.kind is FailureKind.UNSUPPORTED_GATE
    assert report.failure.circuit_id == "unsupported-toffoli"
    assert "native primitive" in report.failure.message
    assert report.to_dict()["failure"]["kind"] == "unsupported_gate"
    assert report.does_not_prove


def test_half_angle_injection_fails_and_names_circuit_operation_and_tv_excess():
    report = verify_circuit(
        QASM,
        magic_reference(1),
        circuit_id="half-angle-history-bug",
        injection=VerificationInjection.HALF_ANGLE_NATIVE,
    )

    assert not report.success
    assert not report.equivalent
    assert report.metrics is not None
    assert report.metrics.total_variation > 0.1
    assert report.failure is not None
    assert report.failure.kind is FailureKind.DISTRIBUTION_MISMATCH
    assert report.failure.circuit_id == "half-angle-history-bug"
    assert report.failure.operation_index == 0
    assert report.failure.observed_total_variation == report.metrics.total_variation
    assert report.failure.observed_total_variation > report.failure.allowed_total_variation
    assert "half-angle-history-bug" in report.failure.message
    assert "TV" in report.failure.message


def test_concurrent_verification_of_same_input_is_byte_equivalent():
    result = verify_concurrently(
        QASM, magic_reference(1), circuit_id="concurrent-rx", workers=4, repeats=16,
    )

    assert result.byte_equivalent
    assert result.repeats == 16
    assert len(result.report_sha256s) == 16
    assert len(set(result.report_sha256s)) == 1
    assert result.does_not_prove


def test_baseline_distinguishes_toolchain_drift_from_behavior_regression():
    clean = verify_circuit(QASM, magic_reference(1), circuit_id="baseline-rx")
    baseline = freeze_baseline(clean, toolchain_id="toolchain-a")
    assert baseline.schema_version == BASELINE_SCHEMA_VERSION

    match = compare_baseline(clean, baseline, toolchain_id="toolchain-a")
    drift = compare_baseline(clean, baseline, toolchain_id="toolchain-b")
    corrupted = verify_circuit(
        QASM,
        magic_reference(1),
        circuit_id="baseline-rx",
        injection=VerificationInjection.HALF_ANGLE_NATIVE,
    )
    regression = compare_baseline(corrupted, baseline, toolchain_id="toolchain-a")

    assert match.verdict is BaselineVerdict.MATCH
    assert drift.verdict is BaselineVerdict.TOOLCHAIN_DRIFT
    assert drift.baseline_behavior_sha256 == drift.observed_behavior_sha256
    assert regression.verdict is BaselineVerdict.BEHAVIOR_REGRESSION
    assert regression.baseline_behavior_sha256 != regression.observed_behavior_sha256
