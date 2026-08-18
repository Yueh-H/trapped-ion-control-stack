"""HTTP contract for the declarative AutoCal read routes (status, values)."""

import json
import threading
import urllib.error
import urllib.request

import pytest

from tisl.calibration.repository import SqliteCalibrationRepository
from tisl.contracts import API_PREFIX, DataSource, Proposal
from tisl.service import RunManager, make_server


@pytest.fixture()
def server():
    manager = RunManager(source_commit="0" * 40)
    repository = SqliteCalibrationRepository()
    httpd = make_server(manager, host="127.0.0.1", port=0, calibration_repository=repository)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        yield base, repository
    finally:
        httpd.shutdown()
        httpd.server_close()
        repository.close()


def _get(base: str, path: str):
    with urllib.request.urlopen(base + path, timeout=5) as response:
        return response.status, json.loads(response.read())


def _get_error(base: str, path: str) -> tuple[int, str]:
    with pytest.raises(urllib.error.HTTPError) as info:
        urllib.request.urlopen(base + path, timeout=5)
    return info.value.code, json.loads(info.value.read())["error"]


def test_status_reports_view_scope_summary_and_evidence_limits(server):
    base, _ = server
    status, payload = _get(base, f"{API_PREFIX}/autocalibration/status")
    assert status == 200 and payload["schema_version"] == "tisl.autocal-status/v1"
    assert payload["view"] == "staged" and payload["graph_id"] == "reference"
    assert payload["store"] == {"persistent": False}
    assert payload["summary"] == {"fresh": 0, "stale": 2, "unverified": 5, "check_only": 3}
    assert len(payload["instances"]) == 10 and payload["does_not_prove"]
    status, scoped = _get(base, f"{API_PREFIX}/autocalibration/status?qubit=1&target=rabi_pi_time&view=baseline")
    assert scoped["view"] == "baseline" and scoped["scope"] == {"qubit": 1, "pair": None, "target": "rabi_pi_time"}
    assert [item["instance_id"] for item in scoped["instances"]] == [
        "detection_freq", "doppler_freq", "state_prep_check", "qubit_freq[q1]", "rabi_pi_time[q1]",
    ]
    status, pair = _get(base, f"{API_PREFIX}/autocalibration/status?pair=2,5&target=ms_parity_verify")
    assert pair["scope"]["pair"] == [2, 5] and "ms_gate_time[q2_q5]" in {i["instance_id"] for i in pair["instances"]}


def test_status_reflects_staged_values_from_the_shared_repository(server):
    base, repository = server
    now = 1_800_000_000.0
    repository.propose(
        Proposal("block:detection.freq_mhz", 210.0, DataSource.SOFTWARE_SIM, 24, r_squared=0.99, measured_by_run="r"),
        actor="test", now=now + 10 ** 9,  # far future so the row is fresh regardless of the wall clock
    )
    _, payload = _get(base, f"{API_PREFIX}/autocalibration/status?target=detection_freq")
    assert payload["instances"][0]["state"] == "fresh"
    _, baseline = _get(base, f"{API_PREFIX}/autocalibration/status?target=detection_freq&view=baseline")
    assert baseline["instances"][0]["state"] == "stale"


@pytest.mark.parametrize(("query", "code", "fragment"), [
    ("view=maybe", 400, "view must be"),
    ("qubit=1&pair=0,1", 400, "not both"),
    ("qubit=x", 400, "integer"),
    ("pair=1", 400, "i,j"),
    ("pair=2,2", 400, "distinct"),
    ("qubit=-1", 400, "non-negative"),
    ("colour=blue", 400, "unknown query parameters"),
    ("target=teleport", 404, "unknown calibration node"),
    ("graph=nope", 404, "unknown calibration graph"),
    ("qubit=1&target=ms_gate_time", 400, "cannot be instantiated for a single qubit"),
])
def test_status_rejects_malformed_queries(server, query, code, fragment):
    base, _ = server
    got_code, error = _get_error(base, f"{API_PREFIX}/autocalibration/status?{query}")
    assert got_code == code and fragment in error


def test_values_returns_current_and_history_records(server):
    base, repository = server
    key = "qubit:0.t_pi_us"
    _, empty = _get(base, f"{API_PREFIX}/autocalibration/values?key={key}")
    assert empty == {"schema_version": "tisl.autocal-values/v1", "key": key, "view": "staged",
                     "history": False, "limit": 50, "store": {"persistent": False}, "records": []}
    repository.propose(Proposal(key, 4.3, DataSource.SOFTWARE_SIM, 12, r_squared=0.99, measured_by_run="r1"), actor="t", now=1.0)
    repository.propose(Proposal(key, 4.5, DataSource.SOFTWARE_SIM, 12, r_squared=0.99, measured_by_run="r2"), actor="t", now=2.0)
    _, current = _get(base, f"{API_PREFIX}/autocalibration/values?key={key}")
    assert [r["value"] for r in current["records"]] == [4.5] and current["records"][0]["tier"] == "staged"
    _, history = _get(base, f"{API_PREFIX}/autocalibration/values?key={key}&history=1&limit=10")
    assert [r["tier"] for r in history["records"]] == ["staged", "superseded"]
    assert history["history"] is True and history["limit"] == 10
    assert history["records"][0]["upstream_hashes"] == {}
    _, baseline = _get(base, f"{API_PREFIX}/autocalibration/values?key={key}&view=baseline")
    assert baseline["records"] == []
    for query, fragment in [("", "'key' is required"), (f"key={key}&limit=0", "between 1 and 1000"),
                            (f"key={key}&view=x", "view must be"), (f"key={key}&extra=1", "unknown query parameters")]:
        code, error = _get_error(base, f"{API_PREFIX}/autocalibration/values?{query}")
        assert code == 400 and fragment in error


def test_qubit_only_status_skips_pair_nodes_and_history_flag_is_strict(server):
    base, _ = server
    _, payload = _get(base, f"{API_PREFIX}/autocalibration/status?qubit=1")
    assert payload["skipped_pair_nodes"] == ["ms_sideband_freq", "ms_detuning", "ms_gate_time", "ms_parity_verify"]
    assert {i["instance_id"] for i in payload["instances"]} == {
        "detection_freq", "doppler_freq", "state_prep_check", "qubit_freq[q1]", "rabi_pi_time[q1]", "readout_check[q1]",
    }
    code, error = _get_error(base, f"{API_PREFIX}/autocalibration/values?key=k&history=treu")
    assert code == 400 and "history must be one of" in error


def test_default_repository_is_closed_with_the_server():
    import gc
    import warnings

    from tisl.service import RunManager, make_server

    gc.collect()
    manager = RunManager(source_commit="0" * 40)
    httpd = make_server(manager, host="127.0.0.1", port=0)
    owned = httpd.RequestHandlerClass.calibration_repository
    httpd.server_close()
    assert owned._memory is None  # noqa: SLF001 - proving the lifetime contract
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        del httpd, owned
        gc.collect()
    assert not [w for w in caught if issubclass(w.category, ResourceWarning) and "database" in str(w.message)]


def _post(base: str, path: str, payload: dict):
    req = urllib.request.Request(base + path, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as response:
        return response.status, json.loads(response.read())


def _post_error(base: str, path: str, payload: dict) -> tuple[int, str]:
    req = urllib.request.Request(base + path, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with pytest.raises(urllib.error.HTTPError) as info:
        urllib.request.urlopen(req, timeout=5)
    return info.value.code, json.loads(info.value.read())["error"]


def test_plans_route_derives_the_chain_without_side_effects(server):
    base, repository = server
    status, plan = _post(base, f"{API_PREFIX}/autocalibration/plans", {"target": "rabi_pi_time", "qubit": 0})
    assert status == 200 and plan["schema_version"] == "tisl.autocal-plan/v1"
    assert [item["instance_id"] for item in plan["planned"]] == [
        "detection_freq", "doppler_freq", "state_prep_check", "qubit_freq[q0]", "rabi_pi_time[q0]",
    ]
    assert plan["estimated_runs"] == 9 and plan["summary_lines"] and plan["does_not_prove"]
    assert repository.verify()["counts"]["parameter_values"] == 0 and repository.maintain_runs() == ()
    _, pair_plan = _post(base, f"{API_PREFIX}/autocalibration/plans", {"target": "ms_gate_time", "pair": [1, 0], "view": "baseline"})
    assert pair_plan["scope_label"] == "q0_q1" and pair_plan["view"] == "baseline"
    for payload, code, fragment in [
        ({}, 400, "'target' is required"),
        ({"target": "teleport"}, 404, "unknown calibration node"),
        ({"target": "ms_gate_time", "qubit": 0}, 400, "per_pair"),
        ({"target": "rabi_pi_time", "qubit": 0, "budget_runs": 2}, 409, "over the budget"),
        ({"target": "rabi_pi_time", "qubit": 0, "pair": [0, 1]}, 400, "not both"),
        ({"target": "rabi_pi_time", "qubit": 0, "force": "yes"}, 400, "force must be a boolean"),
        ({"target": "rabi_pi_time", "qubit": 0, "graph": "nope"}, 404, "unknown calibration graph"),
        ({"target": "rabi_pi_time", "qubit": 0, "extra": 1}, 400, "unknown fields"),
    ]:
        got, error = _post_error(base, f"{API_PREFIX}/autocalibration/plans", payload)
        assert (got, fragment in error) == (code, True), (payload, got, error)


def test_preview_refuses_a_workspace_that_selects_a_retired_recipe(server):
    from tisl.contracts import PARAMETER_WORKSPACE_PATH
    from tisl.contracts.workspace_keys import WorkspaceSelection

    base, _ = server
    _, snapshot = _get(base, PARAMETER_WORKSPACE_PATH)
    req = urllib.request.Request(
        base + PARAMETER_WORKSPACE_PATH, method="PATCH",
        data=json.dumps({"expected_revision": snapshot["revision"], "expected_sha256": snapshot["sha256"],
                         "selection": {WorkspaceSelection.AUTOCAL_RECIPE: "ms_gate_angle_phase"}}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=5):
        pass
    _, current = _get(base, PARAMETER_WORKSPACE_PATH)
    assert current["selection"][WorkspaceSelection.AUTOCAL_RECIPE] == "ms_gate_angle_phase"
    code, error = _post_error(base, f"{API_PREFIX}/autocalibration/previews", {
        "recipe_id": "ms_gate_angle_phase", "run_id": "nope",
        "parameter_workspace": {"schema_version": current["schema_version"], "revision": current["revision"],
                                "sha256": current["sha256"]},
    })
    assert code == 409 and "no longer in the catalog" in error
