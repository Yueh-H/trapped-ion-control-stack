"""Demo 3 — executable NativeProgram/PulseSchedule round-trip evidence.

Run from the repository root::

    python demos/d03_compiler_verify/run.py
    python demos/d03_compiler_verify/run.py --out /tmp/tisl-d03

The verification is deliberately bounded: both compared paths start after QASM
parsing/lowering and share the bundled clean-room ideal state-vector model.  It
therefore checks the schedule round trip, not QASM lowering, formal QCEC,
independent-simulator agreement, or evidence about a physical device.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from tisl.compiler.profiles import magic_reference  # noqa: E402
from tisl.compiler.verification import (  # noqa: E402
    BaselineVerdict,
    FailureKind,
    VerificationInjection,
    compare_baseline,
    freeze_baseline,
    verify_circuit,
    verify_concurrently,
)


QASM = """
OPENQASM 3.0;
qubit[1] q;
rx(pi) q[0];
measure q[0];
"""
UNSUPPORTED_QASM = "qubit[3] q; toffoli q[0], q[1], q[2];"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="directory for JSON verification artifacts")
    return parser.parse_args()


def write_json(path: Path, payload: Any) -> None:
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False),
        encoding="utf-8",
    )


def main() -> int:
    args = parse_args()
    out = args.out or Path(tempfile.mkdtemp(prefix="tisl-d03-"))
    out.mkdir(parents=True, exist_ok=True)
    profile = magic_reference(1)

    report = verify_circuit(QASM, profile, circuit_id="rx-pi-reference")
    if not report.success or report.metrics is None:
        raise RuntimeError(json.dumps(report.to_dict(), ensure_ascii=False))

    unsupported = verify_circuit(
        UNSUPPORTED_QASM,
        magic_reference(3),
        circuit_id="unsupported-toffoli",
    )
    assert unsupported.failure is not None
    assert unsupported.failure.kind is FailureKind.UNSUPPORTED_GATE

    half_angle = verify_circuit(
        QASM,
        profile,
        circuit_id="rx-pi-reference",
        injection=VerificationInjection.HALF_ANGLE_NATIVE,
    )
    assert half_angle.failure is not None
    assert half_angle.failure.kind is FailureKind.DISTRIBUTION_MISMATCH
    assert half_angle.metrics is not None
    assert (
        half_angle.failure.observed_total_variation
        > half_angle.failure.allowed_total_variation
    )

    concurrent = verify_concurrently(
        QASM, profile, circuit_id="rx-pi-concurrent", workers=4, repeats=16,
    )
    assert concurrent.byte_equivalent

    baseline = freeze_baseline(report, toolchain_id="cleanroom-toolchain-a")
    baseline_match = compare_baseline(
        report, baseline, toolchain_id="cleanroom-toolchain-a",
    )
    toolchain_drift = compare_baseline(
        report, baseline, toolchain_id="cleanroom-toolchain-b",
    )
    behavior_regression = compare_baseline(
        half_angle, baseline, toolchain_id="cleanroom-toolchain-a",
    )
    assert baseline_match.verdict is BaselineVerdict.MATCH
    assert toolchain_drift.verdict is BaselineVerdict.TOOLCHAIN_DRIFT
    assert behavior_regression.verdict is BaselineVerdict.BEHAVIOR_REGRESSION

    write_json(out / "compiler-report.json", report.to_dict())
    write_json(
        out / "failure-report.json",
        {
            "reports": [unsupported.to_dict(), half_angle.to_dict()],
            "does_not_prove": list(report.does_not_prove),
        },
    )
    write_json(
        out / "contract-freeze-baseline.json",
        {
            "baseline": baseline.to_dict(),
            "comparisons": [
                baseline_match.to_dict(),
                toolchain_drift.to_dict(),
                behavior_regression.to_dict(),
            ],
            "does_not_prove": list(report.does_not_prove),
        },
    )
    write_json(out / "concurrency-report.json", concurrent.to_dict())

    print(f"supported gates      : {', '.join(report.supported_gates)}")
    print(f"circuit              : {report.circuit_id}")
    print(f"equivalent           : {report.equivalent}")
    print(f"TV distance          : {report.metrics.total_variation:.12g}")
    print(f"Bhattacharyya coeff. : {report.metrics.bhattacharyya_coefficient:.12g}")
    print(
        "unsupported gate     : "
        f"{unsupported.failure.kind.value} ({unsupported.failure.circuit_id})"
    )
    print(
        "half-angle injection : "
        f"{half_angle.failure.kind.value}; TV={half_angle.metrics.total_variation:.12g}; "
        f"op={half_angle.failure.operation_index}"
    )
    print(
        "concurrent reports   : "
        f"{concurrent.repeats}; byte-equivalent={concurrent.byte_equivalent}"
    )
    print(
        "baseline verdicts    : "
        f"{baseline_match.verdict.value}, {toolchain_drift.verdict.value}, "
        f"{behavior_regression.verdict.value}"
    )
    print(f"claim level          : {report.claim_level}")
    print("does not prove:")
    for limit in report.does_not_prove:
        print(f"  - {limit}")
    print(f"artifacts             : {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
