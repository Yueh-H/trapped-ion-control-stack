"""The API descriptor exposes complete data-only JSON Schema contracts."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from contextlib import closing
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from tisl.service import API_PREFIX, ROUTES, RunManager, make_server
from tisl.service.api import descriptor
from tisl.service.api_schemas import (
    API_CONTRACT_VERSION,
    API_SCHEMA_CATALOG_VERSION,
    JSON_SCHEMA_DIALECT,
)


@pytest.fixture()
def schema_server():
    manager = RunManager(source_commit="0" * 40)
    httpd = make_server(manager, host="127.0.0.1", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()


def _schema(document: dict[str, Any], handler: str, kind: str) -> dict[str, Any]:
    owner = next(item for item in ROUTES if item.handler == handler)
    route = next(
        item for item in document["routes"]
        if item["method"] == owner.method and item["path"] == owner.path
    )
    reference = route["contracts"][kind]["$ref"]
    return document["schema_catalog"]["schemas"][reference]


def _assert_json_schema_subset(value: Any, schema: dict[str, Any], path: str = "$") -> None:
    """Validate with the standards implementation used by the quality gate."""

    errors = sorted(
        Draft202012Validator(schema).iter_errors(value),
        key=lambda error: tuple(str(item) for item in error.absolute_path),
    )
    assert not errors, f"{path}: " + "; ".join(error.message for error in errors)


def test_every_route_binds_unique_versioned_request_response_and_error_schemas():
    document = descriptor()
    catalog = document["schema_catalog"]
    assert catalog["schema_version"] == API_SCHEMA_CATALOG_VERSION
    assert catalog["contract_version"] == API_CONTRACT_VERSION
    assert catalog["dialect"] == JSON_SCHEMA_DIALECT
    assert len(catalog["schemas"]) == len(ROUTES) * 3
    assert set(catalog["schemas"]) == {
        contract["$ref"]
        for route in document["routes"]
        for contract in route["contracts"].values()
    }

    references: list[str] = []
    for route in document["routes"]:
        assert set(route["contracts"]) == {"request", "response", "error"}
        for contract in route["contracts"].values():
            identity = contract["$ref"]
            references.append(identity)
            schema = catalog["schemas"][identity]
            assert schema["$id"] == identity
            assert schema["$schema"] == JSON_SCHEMA_DIALECT
            assert schema["x-tisl-contract-version"] == API_CONTRACT_VERSION
            Draft202012Validator.check_schema(schema)
    assert len(references) == len(set(references))


def test_schema_catalog_is_json_safe_data_only_and_contains_no_python_callable():
    catalog = descriptor()["schema_catalog"]

    def inspect(value: Any) -> None:
        assert not callable(value)
        if isinstance(value, dict):
            assert all(type(key) is str for key in value)
            for child in value.values():
                inspect(child)
        elif isinstance(value, list):
            for child in value:
                inspect(child)

    inspect(catalog)
    encoded = json.dumps(catalog, allow_nan=False).encode("utf-8")
    assert len(encoded) <= 262_144


def test_request_contract_covers_path_query_body_and_typed_run_fields():
    document = descriptor()
    request_schema = _schema(document, "submit_run", "request")
    valid = {
        "path": {},
        "query": {},
        "headers": {},
        "body": {
            "profile_id": "rabi_time_scan",
            "adapter": "sim",
            "axes": [{
                "block": "raman", "param": "time",
                "start": 0.0, "stop": 12.0, "points": 8,
            }],
            "shots": 50,
            "qubits": [0],
        },
    }
    _assert_json_schema_subset(valid, request_schema)
    zero_axis = deepcopy_json(valid)
    zero_axis["body"]["axes"] = []
    _assert_json_schema_subset(zero_axis, request_schema)
    compact_explicit = deepcopy_json(valid)
    compact_explicit["body"]["axes"] = [{
        "block": "raman",
        "param": "amplitude",
        "explicit_values": [0.1, 0.4, 0.9],
    }]
    _assert_json_schema_subset(compact_explicit, request_schema)
    canonical_explicit = deepcopy_json(compact_explicit)
    canonical_explicit["body"]["axes"][0].update({
        "start": 0.1,
        "stop": 0.9,
        "points": 3,
    })
    _assert_json_schema_subset(canonical_explicit, request_schema)
    partial_explicit = deepcopy_json(compact_explicit)
    partial_explicit["body"]["axes"][0]["start"] = 0.1
    with pytest.raises(AssertionError, match="not valid under any"):
        _assert_json_schema_subset(partial_explicit, request_schema)
    invalid = deepcopy_json(valid)
    invalid["body"]["shots"] = "50"
    with pytest.raises(AssertionError, match="not of type 'integer'"):
        _assert_json_schema_subset(invalid, request_schema)


def deepcopy_json(value: Any) -> Any:
    """Keep fixtures JSON-only, matching what crosses the HTTP boundary."""

    return json.loads(json.dumps(value))


def _post_json(base: str, path: str, payload: dict[str, Any]):
    request = urllib.request.Request(
        f"{base}{API_PREFIX}{path}",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    return urllib.request.urlopen(request, timeout=5)


def _sse_data_frames(stream: str) -> list[dict[str, Any]]:
    """Decode the JSON ``data`` lines from a complete SSE response."""

    return [
        json.loads(line.removeprefix("data: "))
        for line in stream.splitlines()
        if line.startswith("data: ")
    ]


def test_route_specific_requests_reject_values_the_runtime_rejects():
    document = descriptor()
    optimize = _schema(document, "optimize_program", "request")
    invalid_optimize = {
        "path": {}, "query": {}, "headers": {},
        "body": {"qasm": "qubit[1] q;", "seed": None},
    }
    with pytest.raises(AssertionError, match="not of type 'integer'"):
        _assert_json_schema_subset(invalid_optimize, optimize)

    runs = _schema(document, "list_runs", "request")
    overflow = {
        "path": {},
        "query": {"offset": "9223372036854775808"},
        "headers": {},
        "body": None,
    }
    with pytest.raises(AssertionError, match="does not match"):
        _assert_json_schema_subset(overflow, runs)

    prepare = _schema(document, "prepare_hardware_run", "request")
    body = prepare["properties"]["body"]
    assert {"seed", "label"} <= set(body["properties"])
    assert body["additionalProperties"] is False
    valid_prepare = {
        "path": {},
        "query": {},
        "headers": {"authorization": "Bearer test-deployment-token"},
        "body": {
            "adapter": "physical-adapter",
            "axes": [{
                "block": "raman", "param": "time",
                "start": 0.0, "stop": 1.0, "points": 2,
            }],
            "seed": 7,
            "label": "physical-run",
        },
    }
    _assert_json_schema_subset(valid_prepare, prepare)
    invalid_prepare = deepcopy_json(valid_prepare)
    invalid_prepare["body"]["shost"] = 10
    with pytest.raises(AssertionError, match="Additional properties"):
        _assert_json_schema_subset(invalid_prepare, prepare)


def test_every_request_is_closed_at_the_route_boundary_except_disabled_commit():
    document = descriptor()
    for route in ROUTES:
        request_schema = _schema(document, route.handler, "request")
        assert request_schema["required"] == ["path", "query", "headers", "body"]
        assert request_schema["additionalProperties"] is False
        assert request_schema["properties"]["path"]["additionalProperties"] is False
        assert request_schema["properties"]["query"]["additionalProperties"] is False
        assert request_schema["properties"]["headers"]["additionalProperties"] is False
        body = request_schema["properties"]["body"]
        if route.method == "GET":
            assert body["type"] == "null"
        else:
            assert body["additionalProperties"] is (
                route.handler == "commit_autocalibration"
            )


def test_error_statuses_are_route_specific_and_405_models_the_empty_body(schema_server):
    document = descriptor()
    health_error = _schema(document, "health", "error")
    hardware_error = _schema(document, "hardware_status", "error")
    assert health_error["x-tisl-http-statuses"] == [405, 500]
    assert {401, 403, 503} <= set(hardware_error["x-tisl-http-statuses"])
    assert 415 not in hardware_error["x-tisl-http-statuses"]

    request = urllib.request.Request(
        f"{schema_server}{API_PREFIX}/lanes",
        data=b"{}",
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with pytest.raises(urllib.error.HTTPError) as caught:
        urllib.request.urlopen(request, timeout=5)
    with closing(caught.value) as response:
        assert response.code == 405
        assert response.read() == b""
    lanes_error = _schema(document, "lanes", "error")
    assert lanes_error["x-tisl-empty-body-statuses"] == [405]
    _assert_json_schema_subset(None, lanes_error)


def test_zero_pulse_compile_and_real_sse_frames_match_their_contracts(schema_server):
    document = descriptor()
    with _post_json(
        schema_server,
        "/programs/compile",
        {"qasm": "qubit[1] q;\n", "profile": "magic-reference"},
    ) as response:
        compiled = json.loads(response.read())
    assert compiled["pulses"] == 0
    _assert_json_schema_subset(compiled, _schema(document, "compile_program", "response"))

    run_body = {
        "profile_id": "rabi_time_scan",
        "adapter": "sim",
        "label": "schema-sse",
        "shots": 10,
        "seed": 7,
        "analysis": "rabi",
        "axes": [{
            "block": "raman", "param": "time",
            "start": 0, "stop": 2, "points": 2,
        }],
    }
    with _post_json(schema_server, "/runs", run_body) as response:
        submitted = json.loads(response.read())
    run_id = submitted["run_id"]
    for _ in range(100):
        with urllib.request.urlopen(
            f"{schema_server}{API_PREFIX}/runs/{run_id}", timeout=5,
        ) as response:
            run = json.loads(response.read())
        if run["done"]:
            break
        time.sleep(0.02)
    else:
        pytest.fail("run did not complete before SSE contract validation")
    _assert_json_schema_subset(run, _schema(document, "get_run", "response"))

    with urllib.request.urlopen(
        f"{schema_server}{API_PREFIX}/runs/{run_id}/stream", timeout=5,
    ) as response:
        assert response.headers["Content-Type"].startswith("text/event-stream")
        stream = response.read().decode("utf-8")
    assert "event: terminal\n" in stream
    sse_schema = _schema(document, "stream_run", "response")
    _assert_json_schema_subset(stream, sse_schema)
    event_data_schema = sse_schema["x-tisl-sse"]["event_data_schema"]
    normal_events = _sse_data_frames(stream)
    assert normal_events
    for event in normal_events:
        _assert_json_schema_subset(event, event_data_schema)

    gap = {
        "type": "gap",
        "reason": "subscriber_queue_overflow",
        "dropped_events": 3,
        "resume_required": True,
    }
    gap_stream = f"event: gap\ndata: {json.dumps(gap)}\n\n"
    _assert_json_schema_subset(gap_stream, sse_schema)
    [gap_event] = _sse_data_frames(gap_stream)
    _assert_json_schema_subset(gap_event, event_data_schema)
    with pytest.raises(AssertionError, match="not valid under any"):
        _assert_json_schema_subset({**gap, "run_id": run_id}, event_data_schema)
    with pytest.raises(AssertionError, match="does not match"):
        _assert_json_schema_subset("not an SSE frame", sse_schema)


def test_live_success_and_error_payloads_validate_against_route_contracts(schema_server):
    with urllib.request.urlopen(f"{schema_server}{API_PREFIX}", timeout=5) as response:
        document = json.loads(response.read())

    with urllib.request.urlopen(f"{schema_server}{API_PREFIX}/health", timeout=5) as response:
        health = json.loads(response.read())
    _assert_json_schema_subset(health, _schema(document, "health", "response"))

    for path, handler in (
        ("/plugins", "plugins"),
        ("/parameters/workspace", "parameter_workspace"),
        ("/autocalibration/status?pair=0,1&target=ms_gate_time", "autocalibration_status"),
        ("/autocalibration/values?key=qubit:0.t_pi_us&history=1&limit=7", "autocalibration_values"),
    ):
        with urllib.request.urlopen(f"{schema_server}{API_PREFIX}{path}", timeout=5) as response:
            payload = json.loads(response.read())
        _assert_json_schema_subset(payload, _schema(document, handler, "response"))
    # The values response declares its paging echo, so schema-driven clients can tell a
    # complete history from a page that hit ``limit``.
    values_schema = _schema(document, "autocalibration_values", "response")
    assert {"history", "limit"} <= set(values_schema["required"])
    assert values_schema["properties"]["limit"] == {"type": "integer", "minimum": 1, "maximum": 1000}

    body = json.dumps({
        "profile_id": "rabi_time_scan",
        "adapter": "sim",
        "label": "schema-contract",
        "shots": 10,
        "seed": 7,
        "analysis": "rabi",
        "axes": [{
            "block": "raman", "param": "time",
            "start": 0, "stop": 2, "points": 2,
        }],
    }).encode()
    request = urllib.request.Request(
        f"{schema_server}{API_PREFIX}/runs",
        data=body,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        assert response.status == 202
        submitted = json.loads(response.read())
    _assert_json_schema_subset(submitted, _schema(document, "submit_run", "response"))

    with pytest.raises(urllib.error.HTTPError) as caught:
        urllib.request.urlopen(
            f"{schema_server}{API_PREFIX}/runs/not-a-real-run", timeout=5,
        )
    with closing(caught.value) as response:
        assert response.code == 404
        error = json.loads(response.read())
    _assert_json_schema_subset(error, _schema(document, "get_run", "error"))
