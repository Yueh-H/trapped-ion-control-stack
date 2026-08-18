"""Transport tests for the PyQt frontend's Qt-independent API client."""

from __future__ import annotations

import io
import json
import threading
import urllib.error
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tisl.gui.api_client import API_PREFIX, ApiClient, ApiError
from tisl.service import RunManager, make_server


@pytest.fixture()
def api_server():
    server = make_server(RunManager(source_commit="gui-test"), host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=2)


@pytest.fixture()
def redirect_origins():
    observed: dict[str, list[str | None]] = {"source_auth": [], "target_auth": []}

    class TargetHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            observed["target_auth"].append(self.headers.get("Authorization"))
            body = b'{}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format, *_args):
            return

    target = ThreadingHTTPServer(("127.0.0.1", 0), TargetHandler)
    target_url = f"http://127.0.0.1:{target.server_address[1]}/capture"

    class RedirectHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            observed["source_auth"].append(self.headers.get("Authorization"))
            self.send_response(302)
            self.send_header("Location", target_url)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, _format, *_args):
            return

    source = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
    threads = [
        threading.Thread(target=server.serve_forever, daemon=True)
        for server in (source, target)
    ]
    for thread in threads:
        thread.start()
    try:
        yield f"http://127.0.0.1:{source.server_address[1]}", observed
    finally:
        for server in (source, target):
            server.shutdown()
            server.server_close()
        for thread in threads:
            thread.join(timeout=2)


def test_client_normalizes_a_url_that_already_contains_the_api_prefix(api_server):
    client = ApiClient(api_server + API_PREFIX)
    assert client.base_url == api_server
    assert client.get("/health")["status"] == "ok"


def test_bootstrap_loads_every_registry_needed_by_the_two_desktop_tabs(api_server):
    payload = ApiClient(api_server).bootstrap()
    assert payload["descriptor"]["api_version"] == "v1"
    assert payload["lanes"] and payload["profiles"] and payload["scans"]
    assert payload["plugins"]["schema_version"] == "tisl.plugin-catalog/v1"
    assert payload["plugins"]["plugins"]
    assert payload["blocks"] and payload["devices"]["devices"]
    assert payload["control_optimizers"]
    assert payload["parameter_workspace"]["schema_version"] == "tisl.parameter-workspace/v1"
    assert payload["parameter_workspace"]["revision"] == 0
    assert len(payload["parameter_workspace"]["sha256"]) == 64
    assert set(payload["profile_details"]) == {
        profile["device_id"] for profile in payload["profiles"]
    }
    assert payload["profile_details"]["magic-reference"]["qubits"]
    # The derived AutoCal status is not a bootstrap dependency (a status failure must not
    # take the whole desktop offline); the workspace requests it separately.
    assert "autocalibration_status" not in payload


def test_autocalibration_read_helpers_encode_scope_and_history_queries(api_server):
    client = ApiClient(api_server)
    status = client.autocalibration_status(view="baseline", pair=(0, 1), target="ms_gate_time")
    assert status["view"] == "baseline"
    assert status["scope"] == {"qubit": None, "pair": [0, 1], "target": "ms_gate_time"}
    instance_ids = [item["instance_id"] for item in status["instances"]]
    assert instance_ids[-1] == "ms_gate_time[q0_q1]"  # target chain, pair-scoped
    assert "ms_parity_verify[q0_q1]" not in instance_ids  # downstream of the target

    single = client.autocalibration_status(qubit=2)
    assert single["scope"]["qubit"] == 2
    assert single["skipped_pair_nodes"]

    key = status["instances"][0]["keys"][0]
    latest = client.autocalibration_values(key)
    history = client.autocalibration_values(key, view="baseline", history=True, limit=5)
    assert latest["key"] == history["key"] == key
    assert latest["view"] == "staged" and history["view"] == "baseline"
    assert latest["records"] == [] and history["records"] == []
    assert (latest["history"], latest["limit"]) == (False, 50)
    assert (history["history"], history["limit"]) == (True, 5)
    with pytest.raises(ApiError, match="limit must be between 1 and 1000") as too_many:
        client.autocalibration_values(key, history=True, limit=1001)
    assert too_many.value.status == 400

    with pytest.raises(ValueError, match="key is required"):
        client.autocalibration_values("")
    with pytest.raises(ApiError, match="view must be") as exc:
        client.autocalibration_status(view="bogus")
    assert exc.value.status == 400
    with pytest.raises(ApiError, match="unknown calibration node") as missing:
        client.autocalibration_status(target="not-a-node")
    assert missing.value.status == 404


def test_client_exposes_json_api_errors_without_html_or_transport_details(api_server):
    with pytest.raises(ApiError, match="unknown control optimizer") as exc:
        ApiClient(api_server).post("/control-optimizations", {
            "optimizer_id": "not-registered", "profile": "magic-reference",
        })
    assert exc.value.status == 400


@pytest.mark.parametrize("transport", ["json", "sse"])
def test_http_error_responses_are_closed(monkeypatch, transport):
    body = io.BytesIO(b'{"error":"service unavailable"}')
    error = urllib.error.HTTPError(
        "https://control.invalid/v1/resource",
        503,
        "Service Unavailable",
        {},
        body,
    )

    def urlopen(_request, *, timeout):
        del timeout
        raise error

    monkeypatch.setattr("tisl.gui.api_client._NO_REDIRECT_OPENER.open", urlopen)
    client = ApiClient("https://control.invalid")

    with pytest.raises(ApiError) as exc:
        if transport == "json":
            client.get("/health")
        else:
            list(client.stream_run("missing-run", threading.Event()))

    assert exc.value.status == 503
    assert body.closed is True


def test_authenticated_hardware_helpers_use_the_versioned_api(monkeypatch):
    requests = []

    class Response:
        def __init__(self, body: object) -> None:
            self._body = json.dumps(body).encode()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self) -> bytes:
            return self._body

    def urlopen(request, *, timeout):
        assert timeout == 3.0
        requests.append(request)
        body = [] if "/runs/run%2F1/events?" in request.full_url else {}
        return Response(body)

    monkeypatch.setattr("tisl.gui.api_client._NO_REDIRECT_OPENER.open", urlopen)
    client = ApiClient("https://control.invalid", timeout_s=3.0, bearer_token="operator-token")

    client.hardware_status()
    client.prepare_hardware_run({"adapter": "physical"})
    client.start_hardware_run(
        plan_sha256="a" * 64,
        approval_id="approval-1",
        idempotency_key="start-1",
    )
    client.latch_software_inhibit("operator requested stop")
    assert client.run_events("run/1") == []

    assert [request.method for request in requests] == ["GET", "POST", "POST", "POST", "GET"]
    assert all(request.get_header("Authorization") == "Bearer operator-token" for request in requests)
    assert requests[0].full_url.endswith(f"{API_PREFIX}/hardware/status")
    assert json.loads(requests[2].data) == {
        "plan_sha256": "a" * 64,
        "approval_id": "approval-1",
        "idempotency_key": "start-1",
    }
    assert requests[4].full_url.endswith(
        f"{API_PREFIX}/runs/run%2F1/events?after_sequence=0&limit=1000"
    )


def test_run_events_reads_every_page_and_validates_contiguous_sequence(monkeypatch):
    requested_after: list[int] = []

    class Response:
        def __init__(self, body: object) -> None:
            self._body = json.dumps(body).encode()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self) -> bytes:
            return self._body

    def urlopen(request, *, timeout):
        del timeout
        query = urllib.parse.parse_qs(urllib.parse.urlparse(request.full_url).query)
        after = int(query["after_sequence"][0])
        requested_after.append(after)
        stop = 1000 if after == 0 else 1005
        return Response([
            {"sequence": sequence, "event_type": "point", "payload": {}}
            for sequence in range(after + 1, stop + 1)
        ])

    monkeypatch.setattr("tisl.gui.api_client._NO_REDIRECT_OPENER.open", urlopen)
    events = ApiClient("https://control.invalid").run_events("large-run")
    assert len(events) == 1005
    assert events[-1]["sequence"] == 1005
    assert requested_after == [0, 1000]


@pytest.mark.parametrize("transport", ["json", "sse"])
def test_authenticated_transports_reject_cross_origin_redirect_without_token_leak(
    redirect_origins, transport,
):
    source_url, observed = redirect_origins
    client = ApiClient(source_url, bearer_token="operator-token")

    with pytest.raises(ApiError) as exc:
        if transport == "json":
            client.get("/health")
        else:
            list(client.stream_run("20260808-000000-missing-dead", threading.Event()))

    assert exc.value.status == 302
    assert observed["source_auth"] == ["Bearer operator-token"]
    assert observed["target_auth"] == []


def test_stream_preserves_http_error_status(api_server):
    client = ApiClient(api_server)

    with pytest.raises(ApiError, match="HTTP Error 404") as exc:
        list(client.stream_run("20260808-000000-missing-dead", threading.Event()))

    assert exc.value.status == 404


@pytest.mark.parametrize("url", ["", "127.0.0.1:8420", "file:///tmp/backend"])
def test_client_rejects_non_http_backend_addresses(url):
    with pytest.raises(ValueError, match="invalid API base URL"):
        ApiClient(url)


@pytest.mark.parametrize("token", ["", "line\nbreak", "carriage\rreturn"])
def test_client_rejects_invalid_bearer_tokens(token):
    with pytest.raises(ValueError, match="bearer_token"):
        ApiClient("http://127.0.0.1:8420", bearer_token=token)


def test_client_never_sends_a_bearer_token_over_remote_plain_http():
    with pytest.raises(ValueError, match="requires HTTPS"):
        ApiClient("http://control.example:8420", bearer_token="operator-token")

    assert ApiClient(
        "http://127.0.0.1:8420", bearer_token="operator-token",
    ).base_url == "http://127.0.0.1:8420"
    assert ApiClient(
        "https://control.example", bearer_token="operator-token",
    ).base_url == "https://control.example"


def test_physical_helpers_refuse_remote_plain_http_before_network_io(monkeypatch):
    def unexpected_network(*_args, **_kwargs):
        raise AssertionError("physical helper attempted remote plain-HTTP network I/O")

    monkeypatch.setattr(
        "tisl.gui.api_client._NO_REDIRECT_OPENER.open", unexpected_network,
    )
    client = ApiClient("http://control.example:8420")

    operations = (
        client.hardware_status,
        lambda: client.prepare_hardware_run({"adapter": "physical"}),
        lambda: client.start_hardware_run(
            plan_sha256="a" * 64,
            approval_id="approval-1",
            idempotency_key="start-1",
        ),
        lambda: client.latch_software_inhibit("operator requested stop"),
    )
    for operation in operations:
        with pytest.raises(ApiError, match="require HTTPS or a loopback tunnel"):
            operation()
