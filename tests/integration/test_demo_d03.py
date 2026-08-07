from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_d03_writes_verification_failures_concurrency_and_baseline_evidence(tmp_path):
    completed = subprocess.run(
        [
            sys.executable,
            "demos/d03_compiler_verify/run.py",
            "--out",
            str(tmp_path),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "equivalent           : True" in completed.stdout
    assert "unsupported_gate" in completed.stdout
    assert "distribution_mismatch" in completed.stdout
    assert "byte-equivalent=True" in completed.stdout
    assert "toolchain_drift" in completed.stdout
    assert "behavior_regression" in completed.stdout

    report = read_json(tmp_path / "compiler-report.json")
    failures = read_json(tmp_path / "failure-report.json")
    baseline = read_json(tmp_path / "contract-freeze-baseline.json")
    concurrency = read_json(tmp_path / "concurrency-report.json")

    assert report["schema_version"] == "tisl.compiler-verification/v1"
    assert report["success"] is True
    assert report["equivalent"] is True
    assert report["metrics"]["total_variation"] <= 1e-9
    assert report["metrics"]["bhattacharyya_coefficient"] >= 1.0 - 1e-12
    assert report["supported_gates"]
    assert report["does_not_prove"]
    assert any("lowering correctness" in item for item in report["does_not_prove"])
    assert report["lowered_program_sha256"]
    assert report["reconstructed_program_sha256"]
    assert "abstract_distribution" not in report
    assert report["synthetic"] is True
    assert report["hardware_claim_eligible"] is False

    unsupported, half_angle = failures["reports"]
    assert failures["does_not_prove"]
    assert unsupported["schema_version"] == report["schema_version"]
    assert unsupported["failure"]["kind"] == "unsupported_gate"
    assert unsupported["failure"]["circuit_id"] == "unsupported-toffoli"
    assert half_angle["failure"]["kind"] == "distribution_mismatch"
    assert half_angle["failure"]["circuit_id"] == "rx-pi-reference"
    assert (
        half_angle["failure"]["observed_total_variation"]
        > half_angle["failure"]["allowed_total_variation"]
    )
    assert half_angle["failure"]["operation_index"] == 0

    assert baseline["baseline"]["schema_version"] == "tisl.compiler-baseline/v1"
    assert baseline["does_not_prove"]
    assert [item["verdict"] for item in baseline["comparisons"]] == [
        "match",
        "toolchain_drift",
        "behavior_regression",
    ]
    assert concurrency["schema_version"] == report["schema_version"]
    assert concurrency["byte_equivalent"] is True
    assert concurrency["repeats"] == 16
    assert len(concurrency["unique_report_sha256s"]) == 1
    assert concurrency["does_not_prove"]
