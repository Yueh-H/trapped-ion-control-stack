"""Demo 4 — Scan -> AutoCal preview -> fail-closed writeback -> closed maintain loop.

Run from the repository root::

    python demos/d04_scan_autocal/run.py
    python demos/d04_scan_autocal/run.py --out /tmp/tisl-d04

Part one crosses the real HTTP boundary: a scan, a server-owned fit, an AutoCal
preview, and an attempted writeback that is deliberately untrusted — claiming
``data_source=real`` in a request must not grant authority, so the bundled
service rejects it with HTTP 409.

Part two runs two explicit declarative calibration lanes on software simulation:

* Rabi for qubit 0: detection/cooling/preparation -> qubit frequency -> pi-time.
* MS gate for pair (0, 1): both qubits' Rabi prerequisites -> motional sideband ->
  detuning -> derived gate time -> parity-fringe verification.

The producing nodes become fresh in the staged tier.  Rabi's second plan is
empty; the MS producing chain is also fresh while its check-only parity target is
intentionally scheduled whenever verification is requested.  Two Rabi drift
injections then exercise the bounded update path.  Everything stays
``software_simulated``; both baseline tiers remain empty because no trusted-real
provider exists here.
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

from tisl import registry  # noqa: E402
from tisl.analysis import get as get_fitter  # noqa: E402
from tisl.calibration import dag, planner, staleness  # noqa: E402
from tisl.calibration.autocal import DEFAULT_GRAPH, preview  # noqa: E402
from tisl.calibration.graph import CalibrationState  # noqa: E402
from tisl.calibration.procedures import SubmitFailure  # noqa: E402
from tisl.calibration.repository import SqliteCalibrationRepository  # noqa: E402
from tisl.calibration.runner import MaintainRunner  # noqa: E402
from tisl.calibration.store import CalibrationStore  # noqa: E402
from tisl.core import Pipeline  # noqa: E402
from tisl.contracts import (  # noqa: E402
    CalibrationEntry,
    CalibrationRejected,
    DataSource,
    Tier,
    View,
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


def submit_on_the_sim_lane(cfg: Any) -> Any:
    """The maintain runner's submit port: one RunConfig -> one completed RunResult."""
    pipeline = Pipeline(
        registry.get(cfg.adapter), now=lambda: time.strftime("%Y%m%d-%H%M%S"),
        analyzer=get_fitter(cfg.analysis), analysis_version="1.0.0", source_commit="demo-d04",
        dirty=False, profile_sha256="", analyzer_supports_nd=(cfg.analysis == "snapshot"),
    )
    result = pipeline.run(cfg)
    if result.terminal_state.value != "completed":
        raise SubmitFailure("incomplete_data", f"run ended {result.terminal_state.value}")
    return result


def closed_loop(out: Path) -> dict[str, Any]:
    """Run independent Rabi and MS-gate lanes, then exercise Rabi drift guards."""
    loaded = dag.load()
    repository = SqliteCalibrationRepository()  # ephemeral: the demo never touches a real store
    now = time.time
    plan = planner.plan_maintain(loaded, "rabi_pi_time", repository, view=View.STAGED, now=now(), qubit=0)
    runner = MaintainRunner(loaded, repository, submit_on_the_sim_lane, clock=now, actor="demo-d04")
    report = runner.run(plan)
    assert report.outcome == "completed", report.to_dict()
    assert report.claim_level == "software_simulated"
    assert all(record.status == "succeeded" for record in report.records)
    instantiated = loaded.graph.instantiate(("rabi_pi_time",), qubit=0)
    status = staleness.evaluate(instantiated, repository, view=View.STAGED, now=now())
    summary = staleness.summarize(status)
    assert summary["stale"] == 0
    second = planner.plan_maintain(loaded, "rabi_pi_time", repository, view=View.STAGED, now=now(), qubit=0)
    assert second.is_empty
    staged = repository.latest("qubit:0.t_pi_us", view=View.STAGED)
    assert staged is not None and staged.tier is Tier.STAGED
    rabi_nominal_value = staged.value
    # The baseline tier is untouched: nothing measured on the sim lane can be promoted.
    assert repository.latest("qubit:0.t_pi_us", view=View.BASELINE) is None

    # Independent cold-start MS lane.  Keeping a separate repository makes the
    # artifact self-contained: its plan proves that both qubits' Rabi prerequisites
    # are part of the pair calibration instead of inheriting hidden state from above.
    ms_repository = SqliteCalibrationRepository()
    ms_plan = planner.plan_maintain(
        loaded, "ms_parity_verify", ms_repository, view=View.STAGED, now=now(), pair=(0, 1),
    )
    ms_report = MaintainRunner(
        loaded, ms_repository, submit_on_the_sim_lane, clock=now, actor="demo-d04-ms",
    ).run(ms_plan)
    assert ms_report.outcome == "completed", ms_report.to_dict()
    assert ms_report.claim_level == "software_simulated"
    assert all(record.status == "succeeded" for record in ms_report.records)
    ms_instantiated = loaded.graph.instantiate(("ms_parity_verify",), pair=(0, 1))
    ms_status = staleness.evaluate(ms_instantiated, ms_repository, view=View.STAGED, now=now())
    ms_summary = staleness.summarize(ms_status)
    assert ms_summary["stale"] == 0
    ms_second = planner.plan_maintain(
        loaded, "ms_parity_verify", ms_repository, view=View.STAGED, now=now(), pair=(0, 1),
    )
    assert [item.instance_id for item in ms_second.planned] == ["ms_parity_verify[q0_q1]"]
    sideband = ms_repository.latest("global.motional_mode_khz.q0_q1", view=View.STAGED)
    detuning = ms_repository.latest("global.ms_detuning_khz.q0_q1", view=View.STAGED)
    gate_time = ms_repository.latest("global.xx_gate_us.q0_q1", view=View.STAGED)
    assert sideband is not None and detuning is not None and gate_time is not None
    parity = next(record for record in ms_report.records if record.node_id == "ms_parity_verify")
    assert parity.quantities["amplitude"] >= 0.85
    assert ms_repository.latest("global.xx_gate_us.q0_q1", view=View.BASELINE) is None

    # Drift injection 1: the "world" moved by 0.6 us -> staged, with a drift note.
    drifted = json.loads(files_reference())
    for node in drifted["nodes"]:
        if node["node_id"] == "rabi_pi_time":
            node["procedure"]["synthetic_truth"]["t_pi"] = 5.0
    drifted_graph = dag.parse_graph(drifted)
    forced = planner.plan_maintain(drifted_graph, "rabi_pi_time", repository, view=View.STAGED, now=now(), qubit=0, force=True)
    forced_plan = [item.instance_id for item in forced.planned]
    small = MaintainRunner(drifted_graph, repository, submit_on_the_sim_lane, clock=now, actor="demo-d04").run(forced)
    after_small = repository.latest("qubit:0.t_pi_us", view=View.STAGED)
    assert small.outcome == "completed" and after_small is not None and "drift" in after_small.reason
    # Drift injection 2: a jump of ~3.6 us exceeds max_delta -> rejected, node fails, store unchanged.
    for node in drifted["nodes"]:
        if node["node_id"] == "rabi_pi_time":
            node["procedure"]["synthetic_truth"]["t_pi"] = 8.0
    jumped_graph = dag.parse_graph(drifted)
    forced_again = planner.plan_maintain(jumped_graph, "rabi_pi_time", repository, view=View.STAGED, now=now(), qubit=0, force=True)
    big = MaintainRunner(jumped_graph, repository, submit_on_the_sim_lane, clock=now, actor="demo-d04").run(forced_again)
    rabi_record = next(r for r in big.records if r.node_id == "rabi_pi_time")
    assert big.outcome == "failed" and rabi_record.fault_kind == "failed_acceptance"
    assert repository.latest("qubit:0.t_pi_us", view=View.STAGED).value_id == after_small.value_id
    history_tiers = [record.tier.value for record in repository.history("qubit:0.t_pi_us")]
    baseline_entries = [
        value for value in repository.export_json()["values"] if value["tier"] == Tier.BASELINE.value
    ]
    ms_baseline_entries = [
        value for value in ms_repository.export_json()["values"] if value["tier"] == Tier.BASELINE.value
    ]
    repository.close()
    ms_repository.close()

    write_json(out / "maintain-plan.json", plan.to_dict())
    write_json(out / "maintain-report.json", report.to_dict())
    write_json(out / "autocal-status.json", {"view": "staged", "summary": summary,
                                            "instances": [status[i.instance_id].to_dict() for i in instantiated.instances]})
    write_json(out / "maintain-second-plan.json", second.to_dict())
    write_json(out / "ms-maintain-plan.json", ms_plan.to_dict())
    write_json(out / "ms-maintain-report.json", ms_report.to_dict())
    write_json(out / "ms-autocal-status.json", {
        "view": "staged",
        "summary": ms_summary,
        "instances": [ms_status[item.instance_id].to_dict() for item in ms_instantiated.instances],
    })
    write_json(out / "ms-maintain-second-plan.json", ms_second.to_dict())
    write_json(out / "drift-injection.json", {
        "small_drift": {"truth_t_pi_us": 5.0, "outcome": small.outcome, "staged_reason": after_small.reason,
                        "value": after_small.value, "forced_plan": forced_plan},
        "large_jump": {"truth_t_pi_us": 8.0, "outcome": big.outcome, "fault_kind": rabi_record.fault_kind,
                       "rejected": list(big.rejected)},
        "history_tiers": history_tiers,
        "does_not_prove": list(report.does_not_prove),
    })
    lanes = {
        "schema_version": "tisl.autocal-dual-lane/v1",
        "claim_level": "software_simulated",
        "lanes": {
            "rabi": {
                "target": "rabi_pi_time",
                "scope": "q0",
                "outcome": report.outcome,
                "nodes": len(report.records),
                "runs": report.runs_used,
                "shots": report.shots_used,
                "t_pi_us": rabi_nominal_value,
                "second_plan": [item.instance_id for item in second.planned],
            },
            "ms_gate": {
                "target": "ms_parity_verify",
                "scope": "q0_q1",
                "outcome": ms_report.outcome,
                "nodes": len(ms_report.records),
                "runs": ms_report.runs_used,
                "shots": ms_report.shots_used,
                "motional_mode_khz": sideband.value,
                "detuning_khz": detuning.value,
                "gate_time_us": gate_time.value,
                "parity_amplitude": parity.quantities["amplitude"],
                "parity_phase_rad": parity.quantities["phase_rad"],
                "parity_r_squared": parity.quantities["r_squared"],
                "second_plan": [item.instance_id for item in ms_second.planned],
                "second_plan_reason": "check-only parity verification runs on every request",
            },
        },
        "baseline_entries": len(baseline_entries) + len(ms_baseline_entries),
        "does_not_prove": list(ms_report.does_not_prove),
    }
    write_json(out / "dual-lane-summary.json", lanes)
    return {
        "rabi": {
            "outcome": report.outcome, "claim_level": report.claim_level, "runs": report.runs_used,
            "shots": report.shots_used, "nodes": len(report.records), "summary": summary,
            "second_plan": [item.instance_id for item in second.planned],
            "t_pi_us": rabi_nominal_value,
            "small_drift_value": after_small.value, "small_drift_reason": after_small.reason,
            "large_jump": big.outcome, "history_tiers": history_tiers,
        },
        "ms_gate": lanes["lanes"]["ms_gate"],
        "baseline_entries": lanes["baseline_entries"],
    }


def files_reference() -> str:
    from importlib.resources import files

    return files(dag.BUNDLED_PACKAGE).joinpath("reference.json").read_text(encoding="utf-8")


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

    # A changed upstream hash makes the dependent calibration stale (dependency preview on
    # the bundled declarative graph; every other node is simply missing).
    upstream_key, dependent_key = "qubit_freq", "rabi_pi_time"
    states = {
        upstream_key: CalibrationState("qubit-freq-new", recorded_at_h=0.0),
        dependent_key: CalibrationState(
            "rabi-old", recorded_at_h=0.0,
            upstream_hashes=((upstream_key, "qubit-freq-old"),),
        ),
    }
    graph = DEFAULT_GRAPH.to_dict(states, now_h=1.0)
    assert dependent_key in graph["recalibration_plan"]
    dependent = next(node for node in graph["nodes"] if node["key"] == dependent_key)
    assert f"upstream_hash_changed:{upstream_key}" in dependent["stale_reasons"]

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

    loop = closed_loop(out)

    print(f"scan terminal      : {run['terminal_state']} ({run['completed_points']} points)")
    print(f"server fit         : t_pi={run['fit']['t_pi']:.6g}, R2={run['fit']['r_squared']:.6g}")
    print(f"candidate source   : {candidate['provenance']['data_source']}")
    print(f"untrusted commit   : REJECTED HTTP {rejection_status}")
    print(f"baseline entries   : {len(store.values)}")
    print(f"stale plan         : {len(graph['recalibration_plan'])} of {len(graph['nodes'])} nodes (dependency preview)")
    print(f"claim level        : {evidence['claim_level']}")
    print("does not prove:")
    for limit in candidate["does_not_prove"]:
        print(f"  - {limit}")
    print("  - real-hardware writeback or rollback (this service has no trusted-real provider)")
    rabi = loop["rabi"]
    ms_gate = loop["ms_gate"]
    print(f"Rabi AutoCal       : {rabi['outcome']} ({rabi['nodes']} nodes, {rabi['runs']} runs, "
          f"{rabi['shots']} shots, t_pi={rabi['t_pi_us']:.4g} us)")
    print(f"Rabi status        : fresh={rabi['summary']['fresh']} stale={rabi['summary']['stale']} "
          f"check_only={rabi['summary']['check_only']}")
    print(f"Rabi second plan   : {rabi['second_plan']} (empty = producing chain converged)")
    print(f"MS-gate AutoCal    : {ms_gate['outcome']} ({ms_gate['nodes']} nodes, {ms_gate['runs']} runs, "
          f"{ms_gate['shots']} shots)")
    print(f"MS fitted/derived  : mode={ms_gate['motional_mode_khz']:.4g} kHz, "
          f"detuning={ms_gate['detuning_khz']:.4g} kHz, gate={ms_gate['gate_time_us']:.4g} us")
    print(f"MS parity verify   : amplitude={ms_gate['parity_amplitude']:.4f}, "
          f"R2={ms_gate['parity_r_squared']:.4f}, phase={ms_gate['parity_phase_rad']:.4f} rad")
    print(f"MS second plan     : {ms_gate['second_plan']} (check-only target intentionally re-runs)")
    print(f"drift 4.4->5.0 us  : staged {rabi['small_drift_value']:.3g} ({rabi['small_drift_reason']})")
    print(f"jump 4.4->8.0 us   : {rabi['large_jump'].upper()} (rejected by max_delta; store unchanged)")
    print(f"value history      : {rabi['history_tiers']}")
    print(f"dual baselines     : {loop['baseline_entries']} entries")
    print(f"artifacts           : {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
