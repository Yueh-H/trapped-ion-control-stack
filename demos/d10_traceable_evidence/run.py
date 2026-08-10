"""D10 — ten-link trace report with missing-link and tamper detection."""

from __future__ import annotations

import argparse
import copy
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from tisl import records, registry  # noqa: E402
from tisl.analysis import get as get_fitter  # noqa: E402
from tisl.contracts import RunConfig, ScanAxis, TerminalState, sha256_of  # noqa: E402
from tisl.core import Pipeline  # noqa: E402


CFG = RunConfig(
    profile_id="traceable-rabi",
    adapter="sim",
    axes=(ScanAxis("raman", "time", 0.0, 12.0, 9),),
    shots=64,
    qubits=(0,),
    seed=20260807,
    analysis="rabi",
    label="demo10",
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="directory for record and trace report")
    return parser.parse_args()


def write_json(path: Path, payload: Any) -> None:
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False),
        encoding="utf-8",
    )


def main() -> int:
    args = parse_args()
    out = args.out or Path(tempfile.mkdtemp(prefix="tisl-d10-"))
    out.mkdir(parents=True, exist_ok=True)

    result = Pipeline(
        registry.get("sim"),
        now=lambda: "20260807-100000",
        analyzer=get_fitter("rabi"),
        analysis_version="1.0.0",
        source_commit="demo-d10",
        profile_sha256=sha256_of(
            {"profile_id": CFG.profile_id, "fixture": "D10 synthetic reference"}
        ),
        raw_writer=records.raw_writer(out),
    ).run(CFG)
    if result.terminal_state is not TerminalState.COMPLETED:
        raise AssertionError("traceable reference run did not complete")
    record_path = records.save(CFG, result, out)
    payload = records.load(record_path)

    normal_verification = records.verify_record(
        payload,
        artifact_root=out,
        expected_source_commit="demo-d10",
    )
    links = records.trace(payload)
    missing = list(normal_verification.missing_links)
    if len(links) != len(records.TRACE_LINKS):
        raise AssertionError("normal record does not expose all declared trace links")
    if not normal_verification.admitted:
        raise AssertionError(
            f"production record verifier rejected the normal record: "
            f"{normal_verification.reasons}"
        )

    raw_ref = payload["evidence"]["raw_data"]
    raw_path = out / raw_ref["path"]
    raw_payload = json.loads(raw_path.read_text(encoding="utf-8"))
    tampered_payload = copy.deepcopy(raw_payload)
    tampered_rows = records.raw_point_rows(tampered_payload)
    if not tampered_rows:
        raise AssertionError("traceable reference run produced no raw points")
    tampered_rows[0]["y"] = float(tampered_rows[0]["y"]) + 0.125
    tampered_path = out / "demo10.tampered.points.json"
    write_json(tampered_path, tampered_payload)
    tampered_record = copy.deepcopy(payload)
    tampered_record["evidence"]["raw_data"]["path"] = tampered_path.name
    tampered_verification = records.verify_record(
        tampered_record,
        artifact_root=out,
        expected_source_commit="demo-d10",
    )
    raw_tamper_detected = (
        not tampered_verification.admitted
        and tampered_verification.raw_artifact_status == "MISMATCH"
    )
    if not raw_tamper_detected:
        raise AssertionError("raw artifact tamper was not detected")

    missing_payload = copy.deepcopy(payload)
    missing_payload["evidence"]["provenance"]["effective_config_sha256"] = ""
    missing_verification = records.verify_record(
        missing_payload,
        artifact_root=out,
        expected_source_commit="demo-d10",
    )
    missing_link_detected = "effective_config_sha256" in missing_verification.missing_links
    if not missing_link_detected:
        raise AssertionError("empty trace link was not marked MISSING")

    stale_verification = records.verify_record(
        payload,
        artifact_root=out,
        expected_source_commit="deployed-demo-d09",
    )
    stale_deployment_detected = (
        not stale_verification.admitted
        and stale_verification.source_commit_match is False
    )
    if not stale_deployment_detected:
        raise AssertionError("stale deployment source was not rejected")

    report = {
        "demo": "D10",
        "record_path": str(record_path),
        "normal_trace": {
            "link_count": len(links),
            "links": links,
            "missing_links": missing,
            "traceable": not missing,
            "evidence_hash_match": normal_verification.evidence_hash_match,
            "verification": normal_verification.to_dict(),
        },
        "missing_link_injection": {
            "field": "effective_config_sha256",
            "detected": missing_link_detected,
            "missing_links": list(missing_verification.missing_links),
            "traceable": not missing_verification.missing_links,
            "verification": missing_verification.to_dict(),
        },
        "raw_tamper_injection": {
            "original_path": str(raw_path),
            "tampered_path": str(tampered_path),
            "expected_sha256": raw_ref["sha256"],
            "original_sha256": normal_verification.raw_sha256_actual,
            "tampered_sha256": tampered_verification.raw_sha256_actual,
            "detected": raw_tamper_detected,
            "admitted": tampered_verification.admitted,
            "verification": tampered_verification.to_dict(),
        },
        "stale_deployment_injection": {
            "recorded_source_commit": result.evidence.provenance.source_commit,
            "deployed_source_commit": "deployed-demo-d09",
            "detected": stale_deployment_detected,
            "admitted": stale_verification.admitted,
            "verification": stale_verification.to_dict(),
        },
        "claim_level": result.evidence.claim_level.value,
        "synthetic": result.evidence.synthetic,
        "hardware_claim_eligible": result.evidence.hardware_claim_eligible,
        "does_not_prove": list(result.evidence.does_not_prove),
    }
    artifact = out / "d10-trace-report.json"
    write_json(artifact, report)

    for link in links:
        print(f"{link['link']:<28}: {link['status']}")
    print(f"normal missing links          : {missing}")
    print(f"missing-link injection caught : {missing_link_detected}")
    print(f"raw tamper caught             : {raw_tamper_detected}")
    print(f"stale deployment caught       : {stale_deployment_detected}")
    print("boundary                      : synthetic evidence; not physical validation")
    print(f"RECORD: {record_path}")
    print(f"ARTIFACT: {artifact}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
