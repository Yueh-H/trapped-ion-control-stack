from __future__ import annotations

import io
import ipaddress
import json
import sys
import threading
import time
import urllib.error
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from tisl.adapters.remote_bridge import (
    REMOTE_BRIDGE_CAPABILITY,
    HttpBridgeTransport,
    RemoteBridgeAdapter,
)
from tisl.contracts import ClaimLevel, RunConfig, RunId, ScanAxis
from tisl.contracts.bridge import BRIDGE_PROTOCOL, BridgeLimits, BridgeTransportError
from tisl.core import Fault, FaultKind

RUN_ID = RunId("20260808-120000-bridge-cafe")


def _config(
    *,
    extras: dict[str, object] | None = None,
    axes: tuple[ScanAxis, ...] | None = None,
) -> RunConfig:
    return RunConfig(
        profile_id="remote-test",
        adapter="remote_bridge",
        axes=axes or (ScanAxis("raman", "time", 0.0, 1.0, 2),),
        shots=10,
        qubits=(0,),
        seed=7,
        analysis="linear",
        label="bridge",
        extras=extras or {},
    )


def _point(sequence: int, index: int) -> dict[str, object]:
    bright = 3 + index
    return {
        "type": "point",
        "sequence": sequence,
        "run_id": str(RUN_ID),
        "remote_run_id": "remote-1",
        "point": {
            "index": index,
            "x": float(index),
            "y": bright / 10,
            "shots": 10,
            "counts": [10 - bright, bright],
            "readout_qubits": [0],
            "per_qubit_counts": [[10 - bright, bright]],
        },
    }


def _terminal(
    sequence: int, completed: int, state: str = "completed"
) -> dict[str, object]:
    return {
        "type": "terminal",
        "sequence": sequence,
        "run_id": str(RUN_ID),
        "remote_run_id": "remote-1",
        "state": state,
        "completed_points": completed,
    }


class _State:
    scenario = "happy"
    submitted: dict[str, object] | None = None
    requests: list[tuple[str, str]]
    authorization: list[str | None]
    poll_count: int
    cancelled: bool

    def __init__(self, scenario: str) -> None:
        self.scenario = scenario
        self.submitted = None
        self.requests = []
        self.authorization = []
        self.poll_count = 0
        self.cancelled = False


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def log_message(self, _format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        state = self.server.state
        state.requests.append(("GET", self.path))
        state.authorization.append(self.headers.get("Authorization"))
        parsed = urlsplit(self.path)
        if parsed.path == "/v1/health":
            if state.scenario == "request_timeout":
                time.sleep(0.15)
            if state.scenario == "response_oversize":
                self._json(
                    {
                        "protocol": BRIDGE_PROTOCOL,
                        "status": "ok",
                        "padding": "x" * 2_000,
                    }
                )
                return
            if state.scenario == "redirect":
                self.send_response(302)
                self.send_header("Location", "/redirected")
                self.end_headers()
                return
            self._json(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "status": "ok",
                    "execution_mode": (
                        "physical" if state.scenario == "physical_mode" else "synthetic"
                    ),
                }
            )
            return
        if parsed.path == "/v1/runs/remote-1/events":
            state.poll_count += 1
            assert parse_qs(parsed.query)["after"]
            self._poll()
            return
        self.send_error(404)

    def do_POST(self) -> None:
        state = self.server.state
        state.requests.append(("POST", self.path))
        state.authorization.append(self.headers.get("Authorization"))
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        body = json.loads(raw) if raw else {}
        if self.path == "/v1/runs":
            state.submitted = body
            remote_run_id = (
                "../request-owned"
                if state.scenario == "malformed_remote"
                else "remote-1"
            )
            self._json(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "run_id": body["run_id"],
                    "remote_run_id": remote_run_id,
                    "next_sequence": 0,
                }
            )
            return
        if self.path == "/v1/runs/remote-1/cancel":
            state.cancelled = True
            self._json(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "run_id": body["run_id"],
                    "remote_run_id": "remote-1",
                    "cancelled": True,
                }
            )
            return
        self.send_error(404)

    def _poll(self) -> None:
        state = self.server.state
        if state.scenario in {"happy", "cancel", "redirect"}:
            events = [_point(0, 0), _point(1, 1), _terminal(2, 2)]
            self._envelope(events)
            return
        if state.scenario == "foreign":
            event = _point(0, 0)
            event["run_id"] = "20260808-120000-foreign-dead"
            self._envelope([event])
            return
        if state.scenario == "foreign_remote":
            event = _point(0, 0)
            event["remote_run_id"] = "remote-2"
            self._envelope([event])
            return
        if state.scenario == "replay":
            self._envelope([_point(0, 0)])
            return
        if state.scenario == "malformed":
            self._raw(b'{"protocol":"tisl.remote-execution/v1","protocol":"duplicate"}')
            return
        if state.scenario == "empty":
            self._envelope([])
            return
        if state.scenario == "fault":
            self._envelope(
                [
                    {
                        "type": "fault",
                        "sequence": 0,
                        "run_id": str(RUN_ID),
                        "remote_run_id": "remote-1",
                        "fault": {
                            "kind": "missing_device",
                            "user_message": "DDS is absent.",
                            "suggested_action": "Repair the gateway inventory.",
                        },
                    }
                ]
            )
            return
        if state.scenario == "event_oversize":
            event = _point(0, 0)
            event["padding"] = "x" * 2_000
            self._envelope([event])
            return
        raise AssertionError(state.scenario)

    def _envelope(self, events: list[dict[str, object]]) -> None:
        self._json(
            {
                "protocol": BRIDGE_PROTOCOL,
                "run_id": str(RUN_ID),
                "remote_run_id": "remote-1",
                "events": events,
            }
        )

    def _json(self, payload: object) -> None:
        self._raw(json.dumps(payload, separators=(",", ":")).encode())

    def _raw(self, raw: bytes) -> None:
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except BrokenPipeError:
            pass


class _Server(ThreadingHTTPServer):
    state: _State


@contextmanager
def _bridge_server(scenario: str) -> Iterator[tuple[str, _State]]:
    state = _State(scenario)
    server = _Server(("127.0.0.1", 0), _Handler)
    server.state = state
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _adapter(
    endpoint: str,
    *,
    request_timeout_s: float = 1.0,
    execution_timeout_s: float = 1.0,
    token: str | None = None,
    max_response_bytes: int = 1_048_576,
    max_event_bytes: int = 262_144,
) -> RemoteBridgeAdapter:
    return RemoteBridgeAdapter(
        endpoint=endpoint,
        bearer_token=token,
        limits=BridgeLimits(
            request_timeout_s=request_timeout_s,
            execution_timeout_s=execution_timeout_s,
            poll_interval_s=0.001,
            max_response_bytes=max_response_bytes,
            max_event_bytes=max_event_bytes,
        ),
    )


def test_loopback_e2e_happy_path_is_sequence_checked_and_bounded() -> None:
    with _bridge_server("happy") as (endpoint, state):
        points = []
        _adapter(endpoint).execute(
            _config(), RUN_ID, lambda point: points.append(point) or True
        )

    assert [point.index for point in points] == [0, 1]
    assert [point.counts for point in points] == [(7, 3), (6, 4)]
    assert state.submitted is not None
    assert state.submitted["protocol"] == BRIDGE_PROTOCOL
    assert state.submitted["run_id"] == str(RUN_ID)
    assert state.submitted["config"]["adapter"] == "remote_bridge"  # type: ignore[index]
    assert state.requests[:3] == [
        ("GET", "/v1/health"),
        ("POST", "/v1/runs"),
        ("GET", "/v1/runs/remote-1/events?after=-1"),
    ]


def test_remote_protocol_requires_coordinates_for_multi_axis_points() -> None:
    cfg = _config(axes=(
        ScanAxis("raman", "time", 0.0, 1.0, 2),
        ScanAxis("raman", "phase", -1.0, 1.0, 2),
    ))
    with (
        _bridge_server("happy") as (endpoint, _state),
        pytest.raises(Fault) as caught,
    ):
        _adapter(endpoint).execute(cfg, RUN_ID, lambda _point: True)

    assert "coordinates is required" in caught.value.detail


def test_sink_false_triggers_remote_cancel() -> None:
    with _bridge_server("cancel") as (endpoint, state):
        seen = []
        _adapter(endpoint).execute(
            _config(), RUN_ID, lambda point: seen.append(point) and False
        )

    assert len(seen) == 1
    assert state.cancelled is True
    assert state.requests[-1] == ("POST", "/v1/runs/remote-1/cancel")


def test_cancellation_probe_stops_an_empty_remote_run() -> None:
    class EmptyTransport:
        def __init__(self) -> None:
            self.polls = 0
            self.cancelled = False

        def health(self):
            return {
                "protocol": BRIDGE_PROTOCOL,
                "status": "ok",
                "execution_mode": "synthetic",
            }

        def submit(self, request):
            return {
                "protocol": BRIDGE_PROTOCOL,
                "run_id": request["run_id"],
                "remote_run_id": "remote-1",
                "next_sequence": 0,
            }

        def poll(self, remote_run_id, *, after_sequence):
            self.polls += 1
            return {
                "protocol": BRIDGE_PROTOCOL,
                "run_id": str(RUN_ID),
                "remote_run_id": remote_run_id,
                "events": [],
            }

        def cancel(self, remote_run_id, request):
            self.cancelled = True
            return {
                "protocol": BRIDGE_PROTOCOL,
                "run_id": request["run_id"],
                "remote_run_id": remote_run_id,
                "cancelled": True,
            }

    class ProbeSink:
        def __init__(self) -> None:
            self.probes = 0

        def __call__(self, _point):
            return True

        def cancelled(self):
            self.probes += 1
            return self.probes >= 3

    transport = EmptyTransport()
    adapter = RemoteBridgeAdapter(
        transport=transport,
        limits=BridgeLimits(
            execution_timeout_s=1.0,
            poll_interval_s=0.001,
        ),
    )
    adapter.execute(_config(), RUN_ID, ProbeSink())

    assert transport.polls == 1
    assert transport.cancelled is True


@pytest.mark.parametrize(
    "scenario,detail",
    [
        ("malformed", "strict JSON"),
        ("malformed_remote", "malformed remote run id"),
        ("foreign", "event.run_id"),
        ("foreign_remote", "event.remote_run_id"),
        ("replay", "replayed"),
    ],
)
def test_malformed_foreign_and_replayed_events_fail_closed(
    scenario: str, detail: str
) -> None:
    with (
        _bridge_server(scenario) as (endpoint, _state),
        pytest.raises(Fault) as excinfo,
    ):
        _adapter(endpoint).execute(_config(), RUN_ID, lambda _point: True)

    assert excinfo.value.kind in {FaultKind.INFRA, FaultKind.INVALID_MAPPING}
    assert detail in excinfo.value.detail


def test_request_timeout_maps_to_typed_timeout_fault() -> None:
    with (
        _bridge_server("request_timeout") as (endpoint, _state),
        pytest.raises(Fault) as excinfo,
    ):
        _adapter(endpoint, request_timeout_s=0.02).execute(
            _config(),
            RUN_ID,
            lambda _point: True,
        )

    assert excinfo.value.kind is FaultKind.TIMEOUT
    assert excinfo.value.retryable is True


def test_execution_timeout_is_bounded_even_when_poll_responses_are_empty() -> None:
    with (
        _bridge_server("empty") as (endpoint, state),
        pytest.raises(Fault) as excinfo,
    ):
        _adapter(endpoint, execution_timeout_s=0.05).execute(
            _config(),
            RUN_ID,
            lambda _point: True,
        )

    assert excinfo.value.kind is FaultKind.TIMEOUT
    assert state.poll_count > 0


@pytest.mark.parametrize(
    ("scenario", "kwargs", "detail"),
    [
        ("response_oversize", {"max_response_bytes": 1_024}, "response exceeds"),
        ("event_oversize", {"max_event_bytes": 1_024}, "events[0] exceeds"),
    ],
)
def test_response_and_individual_event_bytes_are_enforced(
    scenario: str, kwargs: dict[str, int], detail: str
) -> None:
    with (
        _bridge_server(scenario) as (endpoint, _state),
        pytest.raises(Fault) as excinfo,
    ):
        _adapter(endpoint, **kwargs).execute(_config(), RUN_ID, lambda _point: True)

    assert detail in excinfo.value.detail


def test_remote_fault_maps_to_existing_fault_without_hardware_claim() -> None:
    with _bridge_server("fault") as (endpoint, _state):
        adapter = _adapter(endpoint)
        with pytest.raises(Fault) as excinfo:
            adapter.execute(_config(), RUN_ID, lambda _point: True)

    assert excinfo.value.kind is FaultKind.MISSING_DEVICE
    assert adapter.capability is REMOTE_BRIDGE_CAPABILITY
    assert adapter.capability.max_claim_level is ClaimLevel.INTEGRATION_TESTED
    assert adapter.capability.synthetic is True
    assert not hasattr(adapter, "hardware_preflight")


def test_ordinary_remote_bridge_refuses_a_physical_gateway_mode() -> None:
    with (
        _bridge_server("physical_mode") as (endpoint, state),
        pytest.raises(Fault) as excinfo,
    ):
        _adapter(endpoint).execute(_config(), RUN_ID, lambda _point: True)

    assert excinfo.value.kind is FaultKind.INVALID_MAPPING
    assert "health.execution_mode" in excinfo.value.detail
    assert not any(method == "POST" for method, _path in state.requests)


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://localhost:8420",
        f"http://{ipaddress.ip_address(3221225994)}:8420",
        "ftp://127.0.0.1:8420",
        "http://user:" + "secret@127.0.0.1:8420",
        "http://127.0.0.1:8420?endpoint=http://evil.invalid",
    ],
)
def test_endpoint_gate_accepts_only_https_or_numeric_loopback(endpoint: str) -> None:
    with pytest.raises(ValueError):
        HttpBridgeTransport(endpoint)


def test_https_and_numeric_ipv6_loopback_pass_url_gate_without_connecting() -> None:
    assert HttpBridgeTransport(
        "https://gateway.example.invalid/base"
    ).endpoint.startswith("https://")
    assert HttpBridgeTransport("http://[::1]:8420").endpoint == "http://[::1]:8420"


def test_bearer_auth_is_bounded_and_sent_only_from_server_configuration() -> None:
    with _bridge_server("happy") as (endpoint, state):
        _adapter(endpoint, token="server-token").execute(
            _config(),
            RUN_ID,
            lambda _point: True,
        )

    assert state.authorization
    assert set(state.authorization) == {"Bearer server-token"}
    with pytest.raises(ValueError, match="whitespace"):
        HttpBridgeTransport("https://gateway.example.invalid", bearer_token="bad token")


def test_run_request_cannot_override_endpoint_or_credentials() -> None:
    with (
        _bridge_server("happy") as (endpoint, state),
        pytest.raises(Fault) as excinfo,
    ):
        _adapter(endpoint).execute(
            _config(extras={"bridge_url": "https://evil.invalid"}),
            RUN_ID,
            lambda _point: True,
        )

    assert excinfo.value.kind is FaultKind.CONFIG
    assert state.requests == []


def test_redirect_is_refused_not_followed() -> None:
    with (
        _bridge_server("redirect") as (endpoint, state),
        pytest.raises(Fault) as excinfo,
    ):
        _adapter(endpoint).execute(_config(), RUN_ID, lambda _point: True)

    assert excinfo.value.kind is FaultKind.INFRA
    assert "redirect refused" in excinfo.value.detail
    assert state.requests == [("GET", "/v1/health")]


@pytest.mark.parametrize(
    ("status", "message"),
    [(302, "redirect refused"), (503, "returned HTTP 503")],
)
def test_transport_closes_http_error_responses(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    message: str,
) -> None:
    body = io.BytesIO(b"upstream error")
    error = urllib.error.HTTPError(
        "http://127.0.0.1:9/v1/health",
        status,
        "upstream error",
        {},
        body,
    )
    transport = HttpBridgeTransport("http://127.0.0.1:9")

    def urlopen(_request: object, *, timeout: float) -> object:
        del timeout
        raise error

    monkeypatch.setattr(transport._opener, "open", urlopen)

    with pytest.raises(BridgeTransportError, match=message):
        transport.health()

    assert body.closed is True


@pytest.mark.parametrize(
    "kwargs",
    [
        {"request_timeout_s": 0.001},
        {"execution_timeout_s": 100_000.0},
        {"poll_interval_s": 0.0},
        {"max_response_bytes": 100},
        {"max_event_bytes": 100},
        {"max_events_per_poll": 1001},
    ],
)
def test_transport_and_poll_limits_are_server_owned_and_bounded(
    kwargs: dict[str, object],
) -> None:
    with pytest.raises(ValueError):
        BridgeLimits(**kwargs)  # type: ignore[arg-type]


def test_artiq_client_plugin_is_separate_and_has_no_vendor_runtime_imports() -> None:
    root = Path(__file__).resolve().parents[2] / "plugins" / "tisl-artiq-bridge"
    source = (root / "src" / "tisl_artiq_bridge" / "adapter.py").read_text()
    assert "import artiq" not in source
    assert "import dax" not in source
    assert "separately deployed" in source

    sys.path.insert(0, str(root / "src"))
    try:
        from tisl_artiq_bridge.adapter import DESCRIPTOR

        assert DESCRIPTOR.plugin_id == "artiq_bridge"
        assert DESCRIPTOR.capability.max_claim_level is ClaimLevel.INTEGRATION_TESTED
        assert DESCRIPTOR.capability.synthetic is True
    finally:
        sys.path.remove(str(root / "src"))
