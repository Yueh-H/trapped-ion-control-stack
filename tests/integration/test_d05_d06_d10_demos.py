from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tisl import records
from tisl.contracts import sha256_of


ROOT = Path(__file__).resolve().parents[2]
DEMOS = {
    "D5": ROOT / "demos/d05_extensible_backend/run.py",
    "D6": ROOT / "demos/d06_photon_readout/run.py",
    "D10": ROOT / "demos/d10_traceable_evidence/run.py",
}


@pytest.fixture(scope="module")
def demo_runs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, dict[str, object]]:
    root = tmp_path_factory.mktemp("d05-d06-d10")
    runs: dict[str, dict[str, object]] = {}
    for demo_id, entrypoint in DEMOS.items():
        out = root / demo_id.lower()
        process = subprocess.run(
            [sys.executable, str(entrypoint), "--out", str(out)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert process.returncode == 0, process.stdout + process.stderr
        artifact_line = next(
            line for line in process.stdout.splitlines() if line.startswith("ARTIFACT: ")
        )
        artifact = Path(artifact_line.removeprefix("ARTIFACT: "))
        runs[demo_id] = {
            "stdout": process.stdout,
            "artifact": artifact,
            "payload": json.loads(artifact.read_text(encoding="utf-8")),
        }
    return runs


def test_d5_auto_discovers_adapter_and_rejects_incomplete_contracts(
    demo_runs: dict[str, dict[str, object]],
) -> None:
    payload = demo_runs["D5"]["payload"]
    assert isinstance(payload, dict)
    extension = payload["extension"]
    assert extension["auto_discovered"] is True
    assert extension["registry_core_mentions_backend"] is False
    assert extension["core_registration_edit_required"] is False
    assert extension["zero_edit_ci_contract"].endswith(
        "test_adding_a_lane_modifies_zero_existing_files"
        )
    assert extension["dispatched_parameter_state"] == {
        "logical:awg.frequency_hz": 8_600_000_000.0,
        "logical:awg.amplitude": 0.42,
    }
    assert payload["shared_pipeline"]["terminal_state"] == "completed"
    assert set(payload["failure_injections"]) == {
        "duplicate_param_code",
        "unsupported_capability",
        "missing_dispatch_branch",
    }
    assert all(row["detected"] for row in payload["failure_injections"].values())
    assert "frequency_hz" in payload["failure_injections"]["duplicate_param_code"]["message"]
    assert "amplitude" in payload["failure_injections"]["duplicate_param_code"]["message"]
    assert payload["synthetic"] is True
    assert payload["hardware_claim_eligible"] is False
    assert payload["does_not_prove"]


def test_d6_emits_typed_readout_and_blocks_invalid_data_without_fidelity(
    demo_runs: dict[str, dict[str, object]],
) -> None:
    payload = demo_runs["D6"]["payload"]
    assert isinstance(payload, dict)
    readout = payload["readout"]
    assert readout["count_sum_valid"] is True
    assert len(readout["event"]["counts"]) == 4
    assert len(readout["event"]["per_qubit"]) == 2
    assert all(
        "histogram" in item and "photon_histogram" in item for item in readout["event"]["per_qubit"]
    )
    assert all(total == readout["event"]["shots"] for total in readout["marginal_sums"].values())
    assert all(
        total == readout["event"]["shots"] for total in readout["photon_histogram_sums"].values()
    )
    assert -1.0 <= readout["computational_basis_parity"] <= 1.0
    assert set(payload["failure_injections"]) == {
        "all_dark",
        "count_sum_mismatch",
        "stale_readback",
        "wrong_pmt_map",
    }
    assert all(row["detected"] for row in payload["failure_injections"].values())
    assert all(not row["fidelity_present"] for row in payload["failure_injections"].values())
    assert "not independent hardware validators" in payload["fault_injection_boundary"]
    assert (
        "no independent hardware freshness validator"
        in (payload["failure_injections"]["stale_readback"]["verification_scope"])
    )
    assert (
        "no physical qubit-to-PMT mapping validator"
        in (payload["failure_injections"]["wrong_pmt_map"]["verification_scope"])
    )
    assert payload["fidelity_present"] is False
    assert payload["synthetic"] is True
    assert payload["hardware_claim_eligible"] is False
    assert payload["does_not_prove"]


def test_d10_recomputes_trace_and_detects_missing_tampered_and_stale_evidence(
    demo_runs: dict[str, dict[str, object]],
) -> None:
    payload = demo_runs["D10"]["payload"]
    assert isinstance(payload, dict)
    normal = payload["normal_trace"]
    assert normal["link_count"] == len(records.TRACE_LINKS) == 11
    assert normal["missing_links"] == []
    assert normal["traceable"] is True
    assert normal["evidence_hash_match"] is True
    assert normal["verification"]["admitted"] is True
    assert normal["verification"]["raw_artifact"]["status"] == records.STATUS_OK

    record = records.load(Path(payload["record_path"]))
    assert records.missing_links(records.trace(record)) == []
    production_verification = records.verify_record(
        record,
        artifact_root=Path(payload["record_path"]).parent,
        expected_source_commit="demo-d10",
    )
    assert production_verification.admitted is True
    raw = payload["raw_tamper_injection"]
    tampered_payload = json.loads(Path(raw["tampered_path"]).read_text(encoding="utf-8"))
    assert tampered_payload["schema"] == records.RAW_POINTS_SCHEMA
    assert len(records.raw_point_rows(tampered_payload)) == 9
    assert sha256_of(tampered_payload) == raw["tampered_sha256"]
    assert sha256_of(tampered_payload) != raw["expected_sha256"]
    assert raw["detected"] is True
    assert raw["admitted"] is False
    assert raw["verification"]["raw_artifact"]["status"] == "MISMATCH"
    assert "raw artifact content hash mismatch" in raw["verification"]["reasons"]

    assert payload["missing_link_injection"]["detected"] is True
    assert payload["missing_link_injection"]["traceable"] is False
    assert "effective_config_sha256" in payload["missing_link_injection"]["missing_links"]
    stale = payload["stale_deployment_injection"]
    assert stale["detected"] is True
    assert stale["admitted"] is False
    assert stale["verification"]["source_commit"]["match"] is False
    assert stale["verification"]["evidence"]["match"] is True
    assert (
        "record source commit does not match deployed source commit"
        in (stale["verification"]["reasons"])
    )
    assert payload["synthetic"] is True
    assert payload["hardware_claim_eligible"] is False
    assert payload["does_not_prove"]
