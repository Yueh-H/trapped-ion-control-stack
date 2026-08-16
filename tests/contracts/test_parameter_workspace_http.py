from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from contextlib import closing

import pytest

from tisl.contracts import PARAMETER_WORKSPACE_REFERENCE_FIELD
from tisl.contracts.workspace_keys import WorkspaceValue
from tisl.service import (
    API_PREFIX,
    PARAMETER_WORKSPACE_PATH,
    RunManager,
    make_server,
)


@pytest.fixture()
def server(tmp_path):
    path = tmp_path / "parameter-workspace.json"
    httpd = make_server(
        RunManager(source_commit="workspace-test"),
        host="127.0.0.1",
        port=0,
        parameter_workspace_path=path,
    )
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}", path
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2.0)


def request(base: str, method: str, payload=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        base + PARAMETER_WORKSPACE_PATH,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=5) as response:
        return response.status, json.loads(response.read())


def command(snapshot: dict, **changes) -> dict:
    return {
        "expected_revision": snapshot["revision"],
        "expected_sha256": snapshot["sha256"],
        **changes,
    }


def error(base: str, method: str, payload: dict) -> tuple[int, dict]:
    with pytest.raises(urllib.error.HTTPError) as caught:
        request(base, method, payload)
    with closing(caught.value) as response:
        return response.code, json.loads(response.read())


def post_api(base: str, resource: str, payload: dict) -> tuple[int, dict]:
    http_request = urllib.request.Request(
        base + API_PREFIX + resource,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(http_request, timeout=5) as response:
        return response.status, json.loads(response.read())


def test_descriptor_owns_one_workspace_path_for_get_put_and_patch(server):
    base, _path = server
    with urllib.request.urlopen(base + API_PREFIX, timeout=5) as response:
        descriptor = json.loads(response.read())
    routes = [
        route for route in descriptor["routes"]
        if route["path"] == PARAMETER_WORKSPACE_PATH
    ]
    assert [route["method"] for route in routes] == ["GET", "PUT", "PATCH"]
    assert descriptor["schemas"]["parameter_workspace"] == {
        "schema_version": "tisl.parameter-workspace/v1",
        "path": PARAMETER_WORKSPACE_PATH,
        "reference_field": PARAMETER_WORKSPACE_REFERENCE_FIELD,
        "keys": "namespaced active value/selection identifiers; domain schemas stay in registries",
        "writes": "PUT replaces; PATCH merges; both require expected_revision and expected_sha256",
        "execution_binding": (
            "once initialized, managed execution fields require this reference "
            "and must equal the active snapshot"
        ),
    }


def test_get_put_patch_share_one_active_atomically_persisted_workspace(server):
    base, path = server
    status, initial = request(base, "GET")
    assert status == 200
    assert initial["schema_version"] == "tisl.parameter-workspace/v1"
    assert initial["revision"] == 0

    status, replaced = request(base, "PUT", command(
        initial,
        values={"scan.shots": 100, "scan.axes": [{"start": 0.0, "stop": 1.0}]},
        selection={"workspace.active": "scan", "scan.profile_id": "rabi"},
    ))
    assert status == 200 and replaced["revision"] == 1

    status, patched = request(base, "PATCH", command(
        replaced,
        values={"automation.dc_bias_v": 0.75},
        selection={"workspace.active": "automation"},
    ))
    assert status == 200 and patched["revision"] == 2
    assert patched["values"]["scan.shots"] == 100
    assert patched["values"]["automation.dc_bias_v"] == 0.75
    assert patched["selection"]["scan.profile_id"] == "rabi"
    assert patched["selection"]["workspace.active"] == "automation"
    assert request(base, "GET")[1] == patched
    assert json.loads(path.read_text(encoding="utf-8")) == patched
    assert list(path.parent.glob(".*.tmp")) == []


def test_revision_and_hash_conflicts_return_409_without_mutation(server):
    base, _path = server
    initial = request(base, "GET")[1]
    active = request(base, "PATCH", command(
        initial, values={"scan.shots": 50},
    ))[1]

    code, payload = error(base, "PATCH", command(
        initial, values={"scan.shots": 999},
    ))
    assert code == 409 and "active revision=1" in payload["error"]

    wrong_hash = command(active, values={"scan.shots": 999})
    wrong_hash["expected_sha256"] = "0" * 64
    code, payload = error(base, "PATCH", wrong_hash)
    assert code == 409 and "sha256" in payload["error"]
    assert request(base, "GET")[1] == active


def test_execution_endpoint_rejects_a_stale_workspace_reference(server):
    base, _path = server
    initial = request(base, "GET")[1]
    active = request(base, "PATCH", command(
        initial, values={"scan.shots": 50},
    ))[1]
    stale_reference = {
        "schema_version": initial["schema_version"],
        "revision": initial["revision"],
        "sha256": initial["sha256"],
    }
    payload = {
        "qasm": "qubit[1] q;\nrx(pi) q[0];\n",
        "profile": "magic-reference",
        PARAMETER_WORKSPACE_REFERENCE_FIELD: stale_reference,
    }
    http_request = urllib.request.Request(
        base + API_PREFIX + "/programs/compile",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with pytest.raises(urllib.error.HTTPError) as caught:
        urllib.request.urlopen(http_request, timeout=5)
    with closing(caught.value) as response:
        assert response.code == 409
        error_payload = json.loads(response.read())
    assert f"active revision={active['revision']}" in error_payload["error"]
    assert active["sha256"] in error_payload["error"]


def test_initialized_workspace_rejects_missing_reference_and_mismatched_managed_values(
    server,
):
    base, _path = server
    initial = request(base, "GET")[1]
    active = request(base, "PATCH", command(
        initial,
        values={WorkspaceValue.DEVICE_PROFILE: "magic-reference"},
    ))[1]
    identity = {
        "schema_version": active["schema_version"],
        "revision": active["revision"],
        "sha256": active["sha256"],
    }
    base_payload = {
        "qasm": "qubit[1] q;\nrx(pi) q[0];\n",
        "profile": "raman-reference",
    }

    for payload in (
        base_payload,
        {**base_payload, PARAMETER_WORKSPACE_REFERENCE_FIELD: identity},
    ):
        with pytest.raises(urllib.error.HTTPError) as caught:
            post_api(base, "/programs/compile", payload)
        with closing(caught.value) as response:
            assert response.code == 409

    status, compiled = post_api(base, "/programs/compile", {
        **base_payload,
        "profile": "magic-reference",
        PARAMETER_WORKSPACE_REFERENCE_FIELD: identity,
    })
    assert status == 200
    assert compiled["channels"]


def test_program_run_binds_profile_and_sequence_to_the_active_workspace(server):
    base, _path = server
    initial = request(base, "GET")[1]
    sequence = {"qubits": [0], "blocks": []}
    active = request(base, "PATCH", command(
        initial,
        values={
            WorkspaceValue.DEVICE_PROFILE: "magic-reference",
            WorkspaceValue.SEQUENCE_DOCUMENT: sequence,
        },
    ))[1]
    identity = {
        "schema_version": active["schema_version"],
        "revision": active["revision"],
        "sha256": active["sha256"],
    }
    qasm = "qubit[1] q;\nrx(pi) q[0];\n"
    body = {
        "profile_id": "workspace-program-run",
        "adapter": "artiq_program",
        "analysis": "linear",
        "shots": 1,
        "seed": 7,
        "qubits": [0],
        "axes": [
            {"block": "op:0", "param": "duration_us", "start": 1, "stop": 1, "points": 1},
        ],
        "extras": {
            "qasm": qasm,
            "profile": "magic-reference",
            "sequence": {**sequence, "qasm": qasm},
        },
    }

    rejected = [
        body,
        {
            **body,
            PARAMETER_WORKSPACE_REFERENCE_FIELD: identity,
            "extras": {**body["extras"], "profile": "raman-reference"},
        },
        {
            **body,
            PARAMETER_WORKSPACE_REFERENCE_FIELD: identity,
            "extras": {key: value for key, value in body["extras"].items() if key != "profile"},
        },
        {
            **body,
            PARAMETER_WORKSPACE_REFERENCE_FIELD: identity,
            "extras": {key: value for key, value in body["extras"].items() if key != "sequence"},
        },
        {
            **body,
            PARAMETER_WORKSPACE_REFERENCE_FIELD: identity,
            "extras": {
                **body["extras"],
                "sequence": {**sequence, "blocks": [{"block_id": "different"}]},
            },
        },
    ]
    for payload in rejected:
        with pytest.raises(urllib.error.HTTPError) as caught:
            post_api(base, "/runs", payload)
        with closing(caught.value) as response:
            assert response.code == 409

    status, accepted = post_api(base, "/runs", {
        **body,
        PARAMETER_WORKSPACE_REFERENCE_FIELD: identity,
    })
    assert status == 202
    assert accepted["run_id"]


def test_zero_axis_qasm_run_binds_independent_circuit_shots(server):
    base, _path = server
    initial = request(base, "GET")[1]
    active = request(base, "PATCH", command(
        initial,
        values={
            WorkspaceValue.SCAN_SHOTS: 10,
            WorkspaceValue.CIRCUIT_SHOTS: 37,
        },
    ))[1]
    identity = {
        "schema_version": active["schema_version"],
        "revision": active["revision"],
        "sha256": active["sha256"],
    }
    body = {
        "profile_id": "circuit-one-shot",
        "adapter": "artiq_program",
        "analysis": "snapshot",
        "shots": 10,
        "seed": 7,
        "qubits": [0],
        "axes": [],
        "extras": {
            "qasm": "qubit[1] q;\nmeasure q[0];\n",
            "profile": "magic-reference",
            "sequence": {"qubits": [0], "blocks": []},
        },
        PARAMETER_WORKSPACE_REFERENCE_FIELD: identity,
    }

    with pytest.raises(urllib.error.HTTPError) as caught:
        post_api(base, "/runs", body)
    with closing(caught.value) as response:
        assert response.code == 409
        assert "circuit.shots" in response.read().decode()

    status, accepted = post_api(base, "/runs", {**body, "shots": 37})
    assert status == 202
    assert accepted["run_id"]


@pytest.mark.parametrize(
    "method,payload",
    [
        ("PUT", {}),
        ("PUT", {
            "expected_revision": 0,
            "expected_sha256": "0" * 64,
            "values": {"shots": 100},
            "selection": {},
        }),
        ("PATCH", {
            "expected_revision": 0,
            "expected_sha256": "0" * 64,
            "unknown": True,
        }),
        ("PATCH", {
            "expected_revision": 0,
            "expected_sha256": "0" * 64,
            "values": {"scan.shots": float("nan")},
        }),
    ],
)
def test_invalid_unknown_unnamespaced_and_nonfinite_requests_are_json_400(
    server, method, payload,
):
    base, _path = server
    code, document = error(base, method, payload)
    assert code == 400
    assert isinstance(document["error"], str)
