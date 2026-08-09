"""End-to-end correlation from HTTP through run execution, SQLite, and SSE."""

from __future__ import annotations

import io
import http.client
import json
import socket
import threading
import time
import urllib.error
import urllib.request
from contextlib import closing

import pytest

from tisl.core import StreamCapacityLimits
from tisl.observability import ObservabilityHub
from tisl.service import (
    API_PREFIX,
    RunManager,
    RunWorkLimits,
    SqliteControlStore,
    make_server,
)


RUN_BODY = {
    "profile_id": "observability-http",
    "adapter": "sim",
    "label": "observed",
    "shots": 20,
    "seed": 11,
    "analysis": "rabi",
    "axes": [
        {
            "block": "raman",
            "param": "time",
            "start": 0.0,
            "stop": 6.0,
            "points": 6,
        }
    ],
}


def _request(base: str, path: str, *, payload=None, headers=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        base + path,
        data=data,
        method="POST" if payload is not None else "GET",
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.status, response.headers, json.loads(response.read())


def test_http_access_logs_metrics_capacity_and_trace_are_end_to_end(tmp_path) -> None:
    log = io.StringIO()
    hub = ObservabilityHub(log_stream=log)
    store = SqliteControlStore(tmp_path / "control.sqlite3", observability=hub)
    manager = RunManager(
        source_commit="0" * 40,
        store=store,
        observability=hub,
    )
    server = make_server(
        manager,
        host="127.0.0.1",
        port=0,
        observability=hub,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        status, headers, submitted = _request(
            base,
            f"{API_PREFIX}/runs",
            payload=RUN_BODY,
            headers={"Authorization": "Bearer must-not-appear"},
        )
        assert status == 202
        assert headers["X-Request-ID"] == submitted["request_id"]
        assert headers["X-Trace-ID"] == submitted["trace_id"]

        handle = manager.get(submitted["run_id"])
        assert handle is not None and handle.thread is not None
        handle.thread.join(timeout=5)
        assert handle.result is not None

        with urllib.request.urlopen(
            base + f"{API_PREFIX}/runs/{submitted['run_id']}/stream",
            timeout=5,
        ) as response:
            stream = response.read().decode("utf-8")
            assert response.headers["X-Trace-ID"] == submitted["trace_id"]
        assert "event: terminal" in stream

        status, _headers, public = _request(base, f"{API_PREFIX}/observability")
        assert status == 200
        assert public["schema_version"] == "tisl.observability-snapshot/v1"
        assert public["capacity"]["run_manager"]["limits"]["max_active_runs"] == 32
        assert public["capacity"]["stream_broker"]["capacity"]["subscriber_queue"] == 1024
        assert public["capacity"]["http_server"]["limits"] == {
            "max_workers": 64,
            "connection_timeout_s": 10.0,
        }
        assert "path" not in public["capacity"]["control_store"]

        correlated = [
            event
            for event in hub.snapshot()["recent_events"]
            if event["trace_id"] == submitted["trace_id"]
        ]
        components = {event["component"] for event in correlated}
        assert {"http", "pipeline", "adapter", "persistence", "run", "sse"} <= components
        run_events = [event for event in correlated if event["run_id"] == submitted["run_id"]]
        assert {event["component"] for event in run_events} >= {
            "pipeline", "adapter", "persistence", "run", "sse",
        }

        access = [
            event for event in correlated
            if event["event_name"] == "http.access"
            and event["operation"] == "submit_run"
        ]
        assert len(access) == 1
        assert access[0]["attributes"]["status"] == 202
        assert access[0]["duration_s"] is not None
        assert "Bearer must-not-appear" not in log.getvalue()
    finally:
        server.shutdown()
        server.server_close()


def test_observability_endpoint_exposes_fixed_route_ids_not_raw_query_values(tmp_path) -> None:
    hub = ObservabilityHub()
    manager = RunManager(
        source_commit="0" * 40,
        store=SqliteControlStore(tmp_path / "fixed.sqlite3"),
        observability=hub,
    )
    server = make_server(manager, host="127.0.0.1", port=0, observability=hub)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        _request(base, f"{API_PREFIX}/health?secret-query-value")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            events = hub.snapshot()["recent_events"]
            if any(event["event_name"] == "http.access" for event in events):
                break
            time.sleep(0.01)
        encoded = json.dumps(events)
        assert "secret-query-value" not in encoded
        assert any(
            event["event_name"] == "http.access"
            and event["operation"] == "health"
            for event in events
        )
    finally:
        server.shutdown()
        server.server_close()


def test_unsupported_http_methods_keep_access_and_correlation_contract() -> None:
    hub = ObservabilityHub()
    manager = RunManager(source_commit="0" * 40, observability=hub)
    server = make_server(
        manager, host="127.0.0.1", port=0, observability=hub,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        expected = {"HEAD": 405, "OPTIONS": 405, "DELETE": 405, "BREW": 501}
        response_lengths: dict[str, int] = {}
        for method, expected_status in expected.items():
            connection = http.client.HTTPConnection(
                "127.0.0.1", server.server_address[1], timeout=2,
            )
            connection.request(method, f"{API_PREFIX}/health")
            response = connection.getresponse()
            assert response.status == expected_status
            assert len(response.getheader("X-Request-ID") or "") == 16
            assert len(response.getheader("X-Trace-ID") or "") == 32
            response_lengths[method] = len(response.read())
            connection.close()

        # The response body can reach the client just before the server-side
        # request-finally block appends its access event.  Wait on that bounded
        # asynchronous boundary instead of making thread scheduling part of
        # the contract.
        deadline = time.monotonic() + 2.0
        access = []
        while time.monotonic() < deadline:
            access = [
                event for event in hub.snapshot()["recent_events"]
                if event["event_name"] == "http.access"
                and event["operation"] == "method_not_allowed"
            ]
            if len(access) == 4:
                break
            time.sleep(0.01)
        assert len(access) == 4
        assert {event["attributes"]["status"] for event in access} == {405, 501}
        assert {event["attributes"]["method"] for event in access} == {
            "HEAD", "OPTIONS", "DELETE", "OTHER",
        }
        observed_bytes = {
            event["attributes"]["method"]: event["attributes"]["response_bytes"]
            for event in access
        }
        assert observed_bytes == {
            "HEAD": response_lengths["HEAD"],
            "OPTIONS": response_lengths["OPTIONS"],
            "DELETE": response_lengths["DELETE"],
            "OTHER": response_lengths["BREW"],
        }
    finally:
        server.shutdown()
        server.server_close()


def test_storeless_http_run_work_budget_rejects_before_adapter_resolution() -> None:
    resolved: list[str] = []

    def resolver(adapter_id: str):
        resolved.append(adapter_id)
        raise AssertionError("oversized request must not resolve an adapter")

    manager = RunManager(
        source_commit="0" * 40,
        adapter_resolver=resolver,
        work_limits=RunWorkLimits(
            max_points_per_run=5,
            max_points_in_flight=5,
        ),
    )
    server = make_server(manager, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    oversized = {
        **RUN_BODY,
        "adapter": "must-not-resolve",
        "axes": [{**RUN_BODY["axes"][0], "points": 6}],
    }
    try:
        request = urllib.request.Request(
            base + f"{API_PREFIX}/runs",
            data=json.dumps(oversized).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(request, timeout=2)
        with closing(exc.value) as response:
            assert response.code == 400
            assert "point budget" in json.loads(response.read())["error"]
        assert resolved == []
        assert manager.list_runs() == []
    finally:
        server.shutdown()
        server.server_close()


def test_sse_capacity_is_rejected_with_429_before_stream_headers() -> None:
    manager = RunManager(
        source_commit="0" * 40,
        stream_capacity=StreamCapacityLimits(max_subscribers=1),
    )
    server = make_server(manager, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}{API_PREFIX}/stream"
    first = urllib.request.urlopen(url, timeout=2)
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(url, timeout=2)
        with closing(exc.value) as response:
            assert response.code == 429
            payload = json.loads(response.read())
        assert "subscriber capacity" in payload["error"]
        assert manager.broker.stats()["subscribers"] == 1
        observability = manager.observability
        assert observability is not None
        assert observability.metrics.value(
            "tisl_sse_connections_total",
            labels={"mode": "follow", "outcome": "capacity"},
        ) == 1.0
    finally:
        first.close()
        server.shutdown()
        server.server_close()


def test_http_worker_capacity_bounds_idle_connections_and_recovers() -> None:
    hub = ObservabilityHub()
    manager = RunManager(source_commit="0" * 40, observability=hub)
    server = make_server(
        manager,
        host="127.0.0.1",
        port=0,
        observability=hub,
        http_max_workers=2,
        http_connection_timeout_s=1.0,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    address = ("127.0.0.1", server.server_address[1])
    idle: list[socket.socket] = []
    try:
        idle = [socket.create_connection(address, timeout=1) for _ in range(2)]
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if server.capacity_status()["active_workers"] == 2:
                break
            time.sleep(0.01)
        assert server.capacity_status()["active_workers"] == 2

        excess = socket.create_connection(address, timeout=1)
        idle.append(excess)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if server.capacity_status()["rejected_connections_total"] >= 1:
                break
            time.sleep(0.01)
        status = server.capacity_status()
        assert status["active_workers"] <= 2
        assert status["rejected_connections_total"] >= 1
        assert status["limits"] == {
            "max_workers": 2,
            "connection_timeout_s": 1.0,
        }

        for connection in idle:
            connection.close()
        idle = []
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if server.capacity_status()["active_workers"] == 0:
                break
            time.sleep(0.01)
        assert server.capacity_status()["active_workers"] == 0

        base = f"http://127.0.0.1:{server.server_address[1]}"
        status_code, _headers, payload = _request(base, f"{API_PREFIX}/health")
        assert status_code == 200 and payload["status"] == "ok"
        snapshot = hub.snapshot()
        metrics = snapshot["metrics"]["series"]
        assert any(
            metric["name"] == "tisl_http_connections_rejected_total"
            and metric["value"] >= 1
            for metric in metrics
        )
        assert any(
            alert["rule_id"] == "http_connection_capacity"
            and alert["severity"] == "P1"
            for alert in snapshot["alerts"]["active"]
        )
    finally:
        for connection in idle:
            connection.close()
        server.shutdown()
        server.server_close()


def test_durable_event_endpoint_never_silently_truncates_legacy_history() -> None:
    manager = RunManager(source_commit="0" * 40)
    history = [
        {"sequence": sequence, "event_type": "point", "payload": {}, "occurred_at_s": 0.0}
        for sequence in range(1, 1002)
    ]

    def durable_events(_run_id, *, after_sequence=0, limit=1000):
        return [
            event for event in history if event["sequence"] > after_sequence
        ][:limit]

    manager.durable_events = durable_events  # type: ignore[method-assign]
    server = make_server(manager, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}{API_PREFIX}/runs/run-1/events"
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(base, timeout=2)
        with closing(exc.value) as response:
            assert response.code == 409
            assert "pagination" in json.loads(response.read())["error"]

        with urllib.request.urlopen(
            base + "?after_sequence=0&limit=1000", timeout=2,
        ) as response:
            first = json.loads(response.read())
            assert response.headers["X-Has-More"] == "true"
            assert response.headers["X-Next-Sequence"] == "1000"
        assert len(first) == 1000
        with urllib.request.urlopen(
            base + "?after_sequence=1000&limit=1000", timeout=2,
        ) as response:
            second = json.loads(response.read())
            assert response.headers["X-Has-More"] == "false"
        assert [event["sequence"] for event in second] == [1001]
    finally:
        server.shutdown()
        server.server_close()
