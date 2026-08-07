"""D6 — typed synthetic photon/readout telemetry and fail-closed gates."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from tisl import registry  # noqa: E402
from tisl.analysis import computational_basis_parity, get as get_fitter  # noqa: E402
from tisl.contracts import LivePoint, RunConfig, ScanAxis, TerminalState  # noqa: E402
from tisl.core import Pipeline  # noqa: E402


CFG = RunConfig(
    profile_id="two-qubit-readout",
    adapter="sim",
    axes=(ScanAxis("raman", "time", 0.0, 8.0, 9),),
    shots=128,
    qubits=(0, 1),
    seed=20260807,
    analysis="rabi",
    label="demo6",
)

FAULT_CFG = RunConfig(
    profile_id="readout-failure-injection",
    adapter="fake_hardware",
    axes=(ScanAxis("raman", "time", 0.0, 4.0, 4),),
    shots=32,
    qubits=(0,),
    seed=20260807,
    analysis="rabi",
    label="demo6-fault",
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="directory for d06-readout-evidence.json")
    return parser.parse_args()


def write_json(path: Path, payload: Any) -> None:
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False),
        encoding="utf-8",
    )


def contains_key(payload: Any, key: str) -> bool:
    if isinstance(payload, dict):
        return key in payload or any(contains_key(value, key) for value in payload.values())
    if isinstance(payload, list):
        return any(contains_key(value, key) for value in payload)
    return False


def injected_failure(
    public_name: str,
    injection: str,
    *,
    verification_scope: str,
) -> dict[str, Any]:
    result = Pipeline(
        registry.get("fake_hardware", inject=injection, fail_at_point=1),
        now=lambda: f"20260807-06{len(public_name):04d}",
        analyzer=get_fitter("rabi"),
        analysis_version="1.0.0",
        source_commit="demo-d06",
    ).run(FAULT_CFG)
    evidence = result.evidence.to_dict()
    detected = (
        result.terminal_state is TerminalState.FAILED
        and evidence["acceptance"]["accepted"] is False
        and not contains_key(evidence, "fidelity")
    )
    if not detected:
        raise AssertionError(f"{public_name} was not rejected without a fidelity result")
    return {
        "injection": injection,
        "detected": detected,
        "terminal_state": result.terminal_state.value,
        "accepted": evidence["acceptance"]["accepted"],
        "fidelity_present": contains_key(evidence, "fidelity"),
        "reasons": evidence["acceptance"]["reasons"],
        "verification_scope": verification_scope,
    }


def main() -> int:
    args = parse_args()
    out = args.out or Path(tempfile.mkdtemp(prefix="tisl-d06-"))
    out.mkdir(parents=True, exist_ok=True)

    points: list[LivePoint] = []
    result = Pipeline(
        registry.get("sim"),
        now=lambda: "20260807-060000",
        analyzer=get_fitter("rabi"),
        analysis_version="1.0.0",
        source_commit="demo-d06",
        on_point=points.append,
    ).run(CFG)
    if result.terminal_state is not TerminalState.COMPLETED or not points:
        raise AssertionError("typed readout run did not complete")

    point = max(points, key=lambda item: item.y)
    event = point.to_event()
    count_sum_valid = sum(point.counts) == point.shots
    marginal_sums = {
        str(qubit): sum(counts)
        for qubit, counts in zip(point.readout_qubits, point.per_qubit_counts, strict=True)
    }
    photon_sums = {
        str(qubit): sum(histogram)
        for qubit, histogram in zip(
            point.readout_qubits, point.per_qubit_photon_histograms, strict=True
        )
    }
    parity = computational_basis_parity(point.counts, shots=point.shots)
    if not count_sum_valid or any(value != point.shots for value in marginal_sums.values()):
        raise AssertionError("typed outcome histograms failed the shot-count contract")
    if any(value != point.shots for value in photon_sums.values()):
        raise AssertionError("typed photon histograms failed the shot-count contract")

    try:
        LivePoint(
            run_id=result.run_id,
            index=0,
            x=0.0,
            y=0.5,
            shots=10,
            counts=(3, 3),
        )
    except ValueError as exc:
        count_sum_mismatch = {
            "detected": True,
            "error": type(exc).__name__,
            "message": str(exc),
            "fidelity_present": False,
        }
    else:
        raise AssertionError("count-sum mismatch was accepted")

    failures = {
        "all_dark": injected_failure(
            "all_dark",
            "all_dark_counts",
            verification_scope=(
                "declared fake-adapter fault propagation; not an independent physical "
                "all-dark detector"
            ),
        ),
        "count_sum_mismatch": count_sum_mismatch,
        "stale_readback": injected_failure(
            "stale_readback",
            "stale_dataset",
            verification_scope=(
                "declared fake-adapter fault propagation; no independent hardware "
                "freshness validator is exercised"
            ),
        ),
        "wrong_pmt_map": injected_failure(
            "wrong_pmt_map",
            "invalid_mapping",
            verification_scope=(
                "declared fake-adapter fault propagation; no physical qubit-to-PMT "
                "mapping validator is exercised"
            ),
        ),
    }
    evidence = result.evidence.to_dict()
    if not evidence["synthetic"] or evidence["hardware_claim_eligible"]:
        raise AssertionError("synthetic readout was mislabeled as physical evidence")

    report = {
        "demo": "D6",
        "telemetry_contract": "LivePoint",
        "readout": {
            "event": event,
            "outcome_histogram": list(point.counts),
            "count_sum_valid": count_sum_valid,
            "marginal_sums": marginal_sums,
            "photon_histogram_sums": photon_sums,
            "threshold": point.photon_count_threshold,
            "computational_basis_parity": parity,
            "parity_interpretation": "synthetic computational-basis summary; not Bell fidelity",
        },
        "failure_injections": failures,
        "claim_level": evidence["claim_level"],
        "synthetic": evidence["synthetic"],
        "hardware_claim_eligible": evidence["hardware_claim_eligible"],
        "does_not_prove": evidence["does_not_prove"],
        "fidelity_present": contains_key(evidence, "fidelity"),
        "fault_injection_boundary": (
            "FakeHardwareAdapter declares stale/mapping/all-dark faults; this demo "
            "verifies shared-pipeline fail-closed propagation, not independent "
            "hardware validators."
        ),
    }
    artifact = out / "d06-readout-evidence.json"
    write_json(artifact, report)

    print(f"typed qubits             : {event['readout_qubits']}")
    print(f"joint histogram          : {event['counts']} (sum={sum(event['counts'])})")
    print(f"per-qubit readout entries: {len(event['per_qubit'])}")
    print(f"photon threshold         : {event['photon_count_threshold']}")
    print(f"computational parity     : {parity:.6f}")
    for name, row in failures.items():
        print(f"fail-closed {name:<16}: {row['detected']}")
    print("boundary                 : synthetic telemetry; no physical fidelity claim")
    print(f"ARTIFACT: {artifact}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
