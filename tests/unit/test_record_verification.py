from __future__ import annotations

import copy
import json

from tisl import records
from tisl.contracts import sha256_of


def _record(tmp_path):
    raw = [{"index": 0, "x": 1.0, "y": 0.5, "shots": 4, "counts": [2, 2]}]
    (tmp_path / "points.json").write_text(json.dumps(raw), encoding="utf-8")
    artifact = {"path": "points.json", "sha256": sha256_of(raw), "kind": "raw_points"}
    evidence = {
        "schema": "tisl.evidence/v1",
        "run_id": "20260807-000000-test-0001",
        "claim_level": "software_simulated",
        "lane": {"adapter": "sim", "max_claim_level": "software_simulated"},
        "provenance": {
            "source_commit": "expected-commit",
            "dirty": False,
            "effective_config_sha256": "config-hash",
            "profile_id": "profile",
            "profile_sha256": "profile-hash",
            "analysis_version": "1.0.0",
            "seed": 1,
            "calibration": [],
            "scheduler_rid": None,
        },
        "terminal_state": "completed",
        "does_not_prove": ["physical behaviour"],
        "acceptance": {"rule_id": "reference", "rule_version": 1, "accepted": True, "reasons": []},
        "raw_data": artifact,
        "artifacts": [artifact],
        "synthetic": True,
        "metrics": {},
        "hardware_claim_eligible": False,
        "traceable": True,
        "missing_links": [],
    }
    return {
        "schema": records.RECORD_SCHEMA,
        "result": {"completed_points": 1},
        "evidence": evidence,
        "evidence_sha256": records.evidence_content_sha256(evidence),
    }


def test_verify_record_admits_complete_untampered_record(tmp_path) -> None:
    verification = records.verify_record(
        _record(tmp_path),
        artifact_root=tmp_path,
        expected_source_commit="expected-commit",
    )

    assert verification.admitted is True
    assert verification.raw_artifact_status == records.STATUS_OK
    assert verification.evidence_hash_match is True
    assert verification.source_commit_match is True


def test_verify_record_rejects_raw_path_escape_and_stale_deployment(tmp_path) -> None:
    payload = copy.deepcopy(_record(tmp_path))
    payload["evidence"]["raw_data"]["path"] = "../outside.json"

    verification = records.verify_record(
        payload,
        artifact_root=tmp_path,
        expected_source_commit="different-deployment",
    )

    assert verification.admitted is False
    assert verification.raw_artifact_status == "invalid_path"
    assert verification.source_commit_match is False
    assert "raw artifact path escapes artifact_root" in verification.reasons
    assert "record source commit does not match deployed source commit" in verification.reasons
