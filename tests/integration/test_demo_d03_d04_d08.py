from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def run_demo(path: str, out: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, path, "--out", str(out)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_d04_scan_to_autocal_ignores_client_fit_and_rejects_untrusted_commit(tmp_path):
    completed = run_demo("demos/d04_scan_autocal/run.py", tmp_path)

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "untrusted commit   : REJECTED HTTP 409" in completed.stdout
    assert "baseline entries   : 0" in completed.stdout
    assert "Rabi AutoCal       : completed" in completed.stdout
    assert "MS-gate AutoCal    : completed" in completed.stdout
    assert "dual baselines     : 0 entries" in completed.stdout

    candidate = read_json(tmp_path / "autocal-candidate.json")
    evidence = read_json(tmp_path / "scan-evidence.json")
    graph = read_json(tmp_path / "calibration-graph.json")
    history = read_json(tmp_path / "calibration-history.json")
    rejection = read_json(tmp_path / "commit-rejection.json")

    assert candidate["schema_version"] == "tisl.autocal/v1"
    assert candidate["provenance"]["data_source"] == "software_sim"
    assert candidate["commit_eligible"] is False
    assert candidate["does_not_prove"]
    assert candidate["value"] != 999999.0
    assert evidence["schema"] == "tisl.evidence/v1"
    assert evidence["synthetic"] is True
    assert evidence["hardware_claim_eligible"] is False
    assert evidence["does_not_prove"]
    assert graph["schema_version"] == "tisl.calibration-graph/v1"
    # Dependency preview on the bundled declarative graph: the dependent node whose
    # upstream hash changed is stale, and the reason names the upstream node.
    assert "rabi_pi_time" in graph["recalibration_plan"]
    dependent = next(node for node in graph["nodes"] if node["key"] == "rabi_pi_time")
    assert "upstream_hash_changed:qubit_freq" in dependent["stale_reasons"]
    maintain = read_json(tmp_path / "maintain-report.json")
    assert maintain["outcome"] == "completed" and maintain["claim_level"] == "software_simulated"
    assert read_json(tmp_path / "maintain-second-plan.json")["planned"] == []
    ms_maintain = read_json(tmp_path / "ms-maintain-report.json")
    assert ms_maintain["outcome"] == "completed" and ms_maintain["claim_level"] == "software_simulated"
    assert len(ms_maintain["records"]) == 11 and ms_maintain["runs_used"] == 10
    parity = next(record for record in ms_maintain["records"] if record["node_id"] == "ms_parity_verify")
    assert parity["quantities"]["amplitude"] >= 0.85
    assert parity["quantities"]["r_squared"] >= 0.5
    ms_second = read_json(tmp_path / "ms-maintain-second-plan.json")
    assert [item["instance_id"] for item in ms_second["planned"]] == ["ms_parity_verify[q0_q1]"]
    dual = read_json(tmp_path / "dual-lane-summary.json")
    assert dual["schema_version"] == "tisl.autocal-dual-lane/v1"
    assert dual["claim_level"] == "software_simulated" and dual["baseline_entries"] == 0
    assert dual["lanes"]["rabi"]["second_plan"] == []
    assert 4.3 < dual["lanes"]["rabi"]["t_pi_us"] < 4.5
    assert dual["lanes"]["ms_gate"]["gate_time_us"] == 200.0
    assert dual["lanes"]["ms_gate"]["second_plan"] == ["ms_parity_verify[q0_q1]"]
    assert dual["does_not_prove"]
    drift = read_json(tmp_path / "drift-injection.json")
    assert drift["small_drift"]["outcome"] == "completed" and "drift" in drift["small_drift"]["staged_reason"]
    assert drift["large_jump"]["outcome"] == "failed" and drift["large_jump"]["fault_kind"] == "failed_acceptance"
    assert history and history[-1]["accepted"] is False
    assert rejection["http_status"] == 409
    assert rejection["retry_decisions"] == {
        "infra_attempt_1": True,
        "infra_attempt_2": False,
        "quality_low_attempt_1": False,
    }
    assert rejection["does_not_prove"]


def test_d08_executes_all_nine_failures_without_silent_success(tmp_path):
    completed = run_demo("demos/d08_failure_lab/run.py", tmp_path)

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "executed failures  : 9" in completed.stdout
    assert "silent degradation : 0" in completed.stdout

    artifact = read_json(tmp_path / "failure-matrix.json")
    assert len(artifact["catalog"]) == len(set(artifact["catalog"])) == 9
    assert len(artifact["runs"]) == 9
    assert artifact["silent_degradation_count"] == 0
    assert artifact["does_not_prove"]
    for row in artifact["runs"]:
        assert row["terminal_state"] in {"failed", "interrupted"}
        assert row["fault"]["user_message"]
        assert row["fault"]["suggested_action"]
        assert row["terminal_event"]["phase"] == "finalized"
        evidence = row["evidence"]
        assert evidence["schema"] == "tisl.evidence/v1"
        assert evidence["synthetic"] is True
        assert evidence["hardware_claim_eligible"] is False
        assert evidence["does_not_prove"]
        assert evidence["acceptance"]["accepted"] is False
        assert evidence["acceptance"]["reasons"]
