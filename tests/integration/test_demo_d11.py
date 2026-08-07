from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[2]


def test_demo_d11_reports_registry_impact_and_blocks_both_failures() -> None:
    completed = subprocess.run(
        [sys.executable, "demos/d11_schema_impact/run.py"],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout

    lines = completed.stdout.splitlines()
    impact_line = next(
        line for line in lines if line.startswith("IMPACT_REPORT_JSON=")
    )
    migrated_line = next(
        line for line in lines if line.startswith("MIGRATED_OLD_PAYLOAD_JSON=")
    )
    impact = json.loads(impact_line.split("=", 1)[1])
    migrated = json.loads(migrated_line.split("=", 1)[1])

    assert impact["field_path"] == "calibration.valid_until"
    assert impact["producers"]
    assert impact["consumers"]
    assert impact["migrations"]
    assert impact["claim_level"] == "unit_tested"
    assert impact["does_not_prove"]
    assert migrated["schema_version"] == impact["proposed_version"]
    assert "valid_until" in migrated
    assert "FAILURE forgotten_consumer BLOCKED:" in completed.stdout
    assert "FAILURE breaking_change_without_version_bump BLOCKED:" in completed.stdout
