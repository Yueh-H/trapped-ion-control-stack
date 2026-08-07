"""Demo 4 — Scan -> AutoCal preview -> fail-closed writeback.

Run from the repository root::

    python demos/d04_scan_autocal/run.py
    python demos/d04_scan_autocal/run.py --out /tmp/tisl-d04

The scan and preview cross the real HTTP boundary.  The attempted writeback is
deliberately untrusted: claiming ``data_source=real`` in a request must not grant
authority, and the bundled service therefore rejects it with HTTP 409.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from tisl.calibration.autocal import DEFAULT_GRAPH, preview  # noqa: E402
from tisl.calibration.graph import CalibrationState  # noqa: E402
from tisl.calibration.store import CalibrationStore  # noqa: E402
from tisl.contracts import (  # noqa: E402
    CalibrationEntry,
    CalibrationRejected,
    DataSource,
)
from tisl.core import Fault, FaultKind, RetryPolicy  # noqa: E402
from tisl.service import API_PREFIX, RunManager, make_server  # noqa: E402


RUN_REQUEST = {
    "profile_id": "rabi_time_scan",
    "adapter": "sim",
    "label": "demo4",
    "shots": 200,
    "seed": 20260806,
    "analysis": "rabi",
    "axes": [
        {"block": "raman", "param": "time", "start": 0, "stop": 12, "points": 25}
    ],
}


def get_json(base: str, path: str) -> dict[str, Any]:
    with urllib.request.urlopen(base + path, timeout=5) as response:
        return json.loads(response.read())


def post_json(base: str, path: str, payload: dict[str, Any]) -> dict[str, Any]:
    request = urllib.request.Request(
        base + path,
        data=json.dumps(payload, allow_nan=False).encode(),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read())


def write_json(path: Path, payload: Any) -> None:
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False),
        encoding="utf-8",
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="directory for JSON evidence artifacts")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    out = args.out or Path(tempfile.mkdtemp(prefix="tisl-d04-"))
    out.mkdir(parents=True, exist_ok=True)

    manager = RunManager(source_commit="demo-d04")
    server = make_server(manager, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    try:
        submitted = post_json(base, f"{API_PREFIX}/runs", RUN_REQUEST)
        run_id = submitted["run_id"]
        for _ in range(100):
            run = get_json(base, f"{API_PREFIX}/runs/{run_id}")
            if run["done"]:
                break
            time.sleep(0.05)
        else:
            raise RuntimeError("scan did not finish within five seconds")
        if "error" in run:
            raise RuntimeError(run["error"])

        # The malicious fit is intentionally attractive.  The server must ignore it
        # and derive the candidate only from the completed server-side run.
        candidate = post_json(
            base,
            f"{API_PREFIX}/autocalibration/previews",
            {
                "recipe_id": "rabi_pi_time",
                "run_id": run_id,
                "fit": {"value": 999999.0, "r_squared": 1.0},
            },
        )
        assert math.isclose(candidate["value"], run["fit"]["t_pi"], abs_tol=1e-12)
        assert candidate["value"] != 999999.0
        assert candidate["provenance"]["data_source"] == "software_sim"
        assert candidate["commit_eligible"] is False
        assert candidate["does_not_prove"]

        commit_payload = {"candidate": candidate, "data_source": "real"}
        try:
            post_json(base, f"{API_PREFIX}/autocalibration/commits", commit_payload)
        except urllib.error.HTTPError as exc:
            rejection_status = exc.code
            rejection_body = json.loads(exc.read())
        else:
            raise AssertionError("an untrusted request was allowed to commit a calibration")
        assert rejection_status == 409
        assert "request payloads cannot grant" in rejection_body["error"]
    finally:
        server.shutdown()
        server.server_close()

    # Exercise the persistence gate as well: the rejected proposal remains useful
    # history, while the baseline itself remains empty.
    store = CalibrationStore()
    entry = CalibrationEntry(
        key=candidate["key"],
        value=float(candidate["value"]),
        data_source=DataSource.SOFTWARE_SIM,
        r_squared=float(candidate["quality"]["r_squared"]),
        measured_by_run=run_id,
        valid_hours=float(candidate["valid_hours"]),
    )
    try:
        store.propose(entry)
    except CalibrationRejected as exc:
        persistence_rejection = str(exc)
    else:
        raise AssertionError("a synthetic calibration entered the baseline")
    assert store.values == {}
    assert store.history[-1]["accepted"] is False

    # Low quality is not retryable; a transient infrastructure fault is, but only
    # inside the production RetryPolicy bound.
    low_quality = preview(
        "rabi_pi_time", {"value": 4.2, "r_squared": 0.2},
        run_id="synthetic-low-quality", content_hash="not-hardware",
    )
    assert low_quality.quality.accepted is False
    retry = RetryPolicy(max_attempts=2)
    quality_fault = Fault(
        FaultKind.QUALITY_LOW,
        "Fit quality is below the calibration threshold.",
        "Collect new data instead of fitting the same data again.",
    )
    infra_fault = Fault(
        FaultKind.INFRA,
        "The submission transport failed transiently.",
        "Retry within the configured bound.",
    )
    retry_decisions = {
        "quality_low_attempt_1": retry.should_retry(quality_fault, 1),
        "infra_attempt_1": retry.should_retry(infra_fault, 1),
        "infra_attempt_2": retry.should_retry(infra_fault, 2),
    }
    assert retry_decisions == {
        "quality_low_attempt_1": False,
        "infra_attempt_1": True,
        "infra_attempt_2": False,
    }

    # A changed upstream hash makes the dependent MS calibration stale.
    rabi_key, ms_key = DEFAULT_GRAPH.topological_order
    states = {
        rabi_key: CalibrationState("rabi-new", recorded_at_h=0.0),
        ms_key: CalibrationState(
            "ms-old", recorded_at_h=0.0,
            upstream_hashes=((rabi_key, "rabi-old"),),
        ),
    }
    graph = DEFAULT_GRAPH.to_dict(states, now_h=1.0)
    assert graph["recalibration_plan"] == [ms_key]
    assert f"upstream_hash_changed:{rabi_key}" in graph["nodes"][1]["stale_reasons"]

    evidence = run["evidence"]
    assert evidence["synthetic"] is True
    assert evidence["hardware_claim_eligible"] is False
    assert evidence["does_not_prove"]

    write_json(out / "autocal-candidate.json", candidate)
    write_json(out / "scan-evidence.json", evidence)
    write_json(out / "calibration-graph.json", graph)
    write_json(out / "calibration-history.json", store.history)
    write_json(
        out / "commit-rejection.json",
        {
            "source_schema_version": candidate["schema_version"],
            "http_status": rejection_status,
            "error": rejection_body["error"],
            "persistence_error": persistence_rejection,
            "retry_decisions": retry_decisions,
            "does_not_prove": candidate["does_not_prove"],
        },
    )

    print(f"scan terminal      : {run['terminal_state']} ({run['completed_points']} points)")
    print(f"server fit         : t_pi={run['fit']['t_pi']:.6g}, R2={run['fit']['r_squared']:.6g}")
    print(f"candidate source   : {candidate['provenance']['data_source']}")
    print(f"untrusted commit   : REJECTED HTTP {rejection_status}")
    print(f"baseline entries   : {len(store.values)}")
    print(f"stale plan         : {graph['recalibration_plan']}")
    print(f"claim level        : {evidence['claim_level']}")
    print("does not prove:")
    for limit in candidate["does_not_prove"]:
        print(f"  - {limit}")
    print("  - real-hardware writeback or rollback (this service has no trusted-real provider)")
    print(f"artifacts           : {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
