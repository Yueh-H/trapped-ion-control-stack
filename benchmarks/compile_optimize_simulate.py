#!/usr/bin/env python3
"""Small reproducible benchmark for the reference optimization vertical slice."""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY / "src"))

from tisl.compiler.profile_store import load  # noqa: E402
from tisl.optimization import compile_optimize_simulate  # noqa: E402

REFERENCE_QASM = """
OPENQASM 3.0;
qubit[2] q;
bit[2] c;
rx(pi/4) q[0];
rx(-pi/4) q[0];
h q[0];
cx q[0], q[1];
measure q -> c;
"""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", default="magic-reference")
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--seed", type=int, default=20260806)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    return args


def main() -> int:
    args = parse_args()
    profile = load(args.profile)
    runs = [
        compile_optimize_simulate(REFERENCE_QASM, profile, seed=args.seed).to_dict()
        for _ in range(args.repeats)
    ]
    payload = {
        "benchmark": "compile_optimize_simulate",
        "schema_version": runs[0]["schema_version"],
        "profile_id": runs[0]["profile_id"],
        "profile_hash": runs[0]["profile_hash"],
        "seed": args.seed,
        "repeats": args.repeats,
        "summary": {
            "operations_before": runs[0]["before"]["operations"],
            "operations_after": runs[0]["after"]["operations"],
            "pulses_before": runs[0]["before"]["pulses"],
            "pulses_after": runs[0]["after"]["pulses"],
            "duration_us_before": runs[0]["before"]["duration_us"],
            "duration_us_after": runs[0]["after"]["duration_us"],
            "fidelity": runs[0]["fidelity"],
            "mean_compile_ms": statistics.fmean(
                run["before"]["compile_latency_ms"] + run["after"]["compile_latency_ms"]
                for run in runs
            ),
            "mean_optimize_ms": statistics.fmean(run["optimize_latency_ms"] for run in runs),
            "mean_simulate_ms": statistics.fmean(
                run["before"]["simulate_latency_ms"] + run["after"]["simulate_latency_ms"]
                for run in runs
            ),
        },
        "runs": runs,
    }
    rendered = json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False)
    if args.json:
        print(rendered)
    else:
        summary = payload["summary"]
        print(
            f"{payload['profile_id']}: operations "
            f"{summary['operations_before']} -> {summary['operations_after']}, "
            f"pulses {summary['pulses_before']} -> {summary['pulses_after']}, "
            f"fidelity={summary['fidelity']:.12f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
