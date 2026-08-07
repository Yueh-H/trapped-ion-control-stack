"""Demo 8 — execute every fail-closed failure through the production Pipeline.

Run from the repository root::

    python demos/d08_failure_lab/run.py
    python demos/d08_failure_lab/run.py --failure timeout --out /tmp/tisl-d08
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from tisl.adapters.fake_hardware import (  # noqa: E402
    FAILURE_CATALOG,
    FakeHardwareAdapter,
    fault_for,
)
from tisl.analysis import get as get_fitter  # noqa: E402
from tisl.contracts import RunConfig, ScanAxis, TerminalState  # noqa: E402
from tisl.core import Pipeline, RetryPolicy  # noqa: E402


CONFIG = RunConfig(
    profile_id="failure-lab",
    adapter="fake_hardware",
    axes=(ScanAxis("raman", "time", 0.0, 12.0, 10),),
    shots=20,
    seed=20260806,
    analysis="rabi",
    label="demo8",
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--failure", choices=FAILURE_CATALOG, help="run one failure instead of all nine")
    parser.add_argument("--out", type=Path, help="directory for failure-matrix.json")
    return parser.parse_args()


def write_json(path: Path, payload: Any) -> None:
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False),
        encoding="utf-8",
    )


def run_failure(name: str) -> dict[str, Any]:
    events = []
    declared = fault_for(name)
    result = Pipeline(
        FakeHardwareAdapter(inject=name),
        now=lambda: "20260806-000000",
        analyzer=get_fitter("rabi"),
        analysis_version="1.0.0",
        source_commit="demo-d08",
        on_event=events.append,
        retry=RetryPolicy(max_attempts=2),
    ).run(CONFIG)

    assert result.terminal_state in {TerminalState.FAILED, TerminalState.INTERRUPTED}
    assert events and events[-1].is_terminal
    terminal_event = events[-1].to_event()
    detected_fault = terminal_event["detail"]["fault"]
    assert detected_fault["kind"] == declared.kind.value
    assert detected_fault["retryable"] is declared.retryable
    assert detected_fault["user_message"] == declared.user_message

    evidence = result.evidence.to_dict()
    assert evidence["schema"] == "tisl.evidence/v1"
    assert evidence["synthetic"] is True
    assert evidence["hardware_claim_eligible"] is False
    assert evidence["does_not_prove"]
    assert evidence["acceptance"]["accepted"] is False
    assert evidence["acceptance"]["reasons"]

    return {
        "failure": name,
        "detection_point": "terminal_event.detail.fault",
        "fault": detected_fault,
        "terminal_state": result.terminal_state.value,
        "completed_points": result.completed_points,
        "terminal_event": terminal_event,
        "evidence": evidence,
    }


def main() -> int:
    args = parse_args()
    out = args.out or Path(tempfile.mkdtemp(prefix="tisl-d08-"))
    out.mkdir(parents=True, exist_ok=True)
    names = (args.failure,) if args.failure else FAILURE_CATALOG
    rows = [run_failure(name) for name in names]

    if args.failure is None:
        assert len(rows) == len(FAILURE_CATALOG) == 9
        assert {row["failure"] for row in rows} == set(FAILURE_CATALOG)
    assert all(not row["evidence"]["acceptance"]["accepted"] for row in rows)
    silent_successes = sum(
        row["terminal_state"] == "completed"
        or row["evidence"]["acceptance"]["accepted"]
        for row in rows
    )
    assert silent_successes == 0

    limits = sorted({
        limit
        for row in rows
        for limit in row["evidence"]["does_not_prove"]
    })
    artifact = {
        "catalog": list(names),
        "runs": rows,
        "silent_degradation_count": silent_successes,
        "does_not_prove": limits,
    }
    write_json(out / "failure-matrix.json", artifact)

    print(f"{'failure':<24}{'kind':<24}{'retry':<8}{'terminal':<14}accepted")
    print("-" * 82)
    for row in rows:
        fault = row["fault"]
        accepted = row["evidence"]["acceptance"]["accepted"]
        print(
            f"{row['failure']:<24}{fault['kind']:<24}{str(fault['retryable']):<8}"
            f"{row['terminal_state']:<14}{accepted}"
        )
    print(f"executed failures  : {len(rows)}")
    print(f"silent degradation : {silent_successes}")
    print("does not prove:")
    for limit in limits:
        print(f"  - {limit}")
    print(f"artifact           : {out / 'failure-matrix.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
