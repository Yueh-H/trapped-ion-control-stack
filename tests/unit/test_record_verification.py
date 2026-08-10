from __future__ import annotations

import copy
import json

import pytest

from tisl import records
from tisl.contracts import RunConfig, ScanAxis, sha256_of


def _config() -> RunConfig:
    return RunConfig(
        profile_id="raman-reference",
        adapter="sim",
        axes=(ScanAxis("raman", "time", 1.0, 1.0, 1),),
        shots=4,
        qubits=(0,),
        seed=7,
        analysis="snapshot",
        label="record-verification",
    )


def _record(tmp_path):
    config = _config()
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
            "effective_config_sha256": config.sha256(),
            "profile_id": config.profile_id,
            "profile_sha256": "profile-hash",
            "analysis_version": "1.0.0",
            "seed": config.seed,
            "calibration": [],
            "scheduler_rid": None,
        },
        "terminal_state": "completed",
        "does_not_prove": ["physical behaviour"],
        "acceptance": {
            "rule_id": "reference",
            "rule_version": 1,
            "accepted": True,
            "reasons": [],
        },
        "raw_data": artifact,
        "artifacts": [artifact],
        "synthetic": True,
        "metrics": {"completed_points": 1.0, "total_points": 1.0},
        "hardware_claim_eligible": False,
        "traceable": True,
        "missing_links": [],
    }
    return {
        "schema": records.RECORD_SCHEMA,
        "config": config.to_dict(),
        "result": {
            "terminal_state": "completed",
            "completed_points": 1,
            "total_points": 1,
            "is_partial": False,
            "fit": {},
        },
        "evidence": evidence,
        "evidence_sha256": records.evidence_content_sha256(evidence),
    }


def _rehash_evidence(payload) -> None:
    payload["evidence_sha256"] = records.evidence_content_sha256(payload["evidence"])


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


@pytest.mark.parametrize(
    ("mutation", "reason"),
    [
        (lambda payload: payload.update(schema="wrong"), "record schema must be"),
        (lambda payload: payload.pop("config"), "record config is invalid"),
        (
            lambda payload: payload["config"].update(shots=0),
            "record config is invalid",
        ),
    ],
)
def test_verify_record_rejects_schema_or_unreconstructable_config(
    tmp_path, mutation, reason
) -> None:
    payload = copy.deepcopy(_record(tmp_path))
    mutation(payload)

    verification = records.verify_record(payload, artifact_root=tmp_path)

    assert verification.admitted is False
    assert any(reason in item for item in verification.reasons)


def test_verify_record_rejects_effective_config_hash_mismatch(tmp_path) -> None:
    payload = copy.deepcopy(_record(tmp_path))
    payload["evidence"]["provenance"]["effective_config_sha256"] = "wrong"
    _rehash_evidence(payload)

    verification = records.verify_record(payload, artifact_root=tmp_path)

    assert verification.admitted is False
    assert (
        "record config hash does not match evidence effective_config_sha256" in verification.reasons
    )


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("traceable", False, "evidence traceable flag must be true"),
        (
            "missing_links",
            ["profile_sha256"],
            "evidence declares non-empty missing_links",
        ),
    ],
)
def test_verify_record_rejects_evidence_declared_untraceable(
    tmp_path, field, value, reason
) -> None:
    payload = copy.deepcopy(_record(tmp_path))
    payload["evidence"][field] = value
    _rehash_evidence(payload)

    verification = records.verify_record(payload, artifact_root=tmp_path)

    assert verification.admitted is False
    assert reason in verification.reasons


def test_verify_record_treats_unknown_source_commit_as_missing(tmp_path) -> None:
    payload = copy.deepcopy(_record(tmp_path))
    payload["evidence"]["provenance"]["source_commit"] = "unknown"
    _rehash_evidence(payload)

    verification = records.verify_record(
        payload,
        artifact_root=tmp_path,
        expected_source_commit="expected-commit",
    )

    assert verification.admitted is False
    assert "source_commit" in verification.missing_links
    assert verification.source_commit_actual is None


def test_verify_record_propagates_dirty_source_tree_missing_link(tmp_path) -> None:
    payload = copy.deepcopy(_record(tmp_path))
    payload["evidence"]["provenance"]["dirty"] = True
    payload["evidence"]["traceable"] = False
    payload["evidence"]["missing_links"] = ["source_tree_sha256"]
    _rehash_evidence(payload)

    verification = records.verify_record(payload, artifact_root=tmp_path)

    assert verification.admitted is False
    assert "source_tree_sha256" in verification.missing_links
    assert "evidence declares non-empty missing_links" in verification.reasons


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (
            lambda payload: payload["result"].update(terminal_state="failed"),
            "record result terminal_state does not match evidence",
        ),
        (
            lambda payload: payload["result"].update(total_points=2),
            "record result total_points does not match config",
        ),
        (
            lambda payload: payload["evidence"]["metrics"].update(completed_points=0.0),
            "evidence metric completed_points does not match record result",
        ),
    ],
)
def test_verify_record_rejects_result_and_evidence_inconsistency(tmp_path, mutate, reason) -> None:
    payload = copy.deepcopy(_record(tmp_path))
    mutate(payload)
    _rehash_evidence(payload)

    verification = records.verify_record(payload, artifact_root=tmp_path)

    assert verification.admitted is False
    assert reason in verification.reasons


@pytest.mark.parametrize(
    ("fit", "reason"),
    [
        (
            {"forged_metric": 0.5},
            "record result fit does not exactly match evidence metrics",
        ),
        (
            {"forged_metric": float("nan")},
            "record result fit must be a finite numeric plain object",
        ),
        ([], "record result fit must be a finite numeric plain object"),
        (
            {"forged_metric": True},
            "record result fit must be a finite numeric plain object",
        ),
    ],
)
def test_verify_record_rejects_forged_nonfinite_or_malformed_fit(tmp_path, fit, reason) -> None:
    payload = copy.deepcopy(_record(tmp_path))
    payload["result"]["fit"] = fit

    verification = records.verify_record(payload, artifact_root=tmp_path)

    assert verification.admitted is False
    assert reason in verification.reasons
