"""Transport tests for the PyQt frontend's Qt-independent API client."""

from __future__ import annotations

import threading
import urllib.error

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


def test_client_normalizes_a_url_that_already_contains_the_api_prefix(api_server):
    client = ApiClient(api_server + API_PREFIX)
    assert client.base_url == api_server
    assert client.get("/health")["status"] == "ok"


def test_bootstrap_loads_every_registry_needed_by_the_two_desktop_tabs(api_server):
    payload = ApiClient(api_server).bootstrap()
    assert payload["descriptor"]["api_version"] == "v1"
    assert payload["lanes"] and payload["profiles"] and payload["scans"]
    assert payload["blocks"] and payload["devices"]["devices"]
    assert payload["control_optimizers"]
    assert payload["parameter_workspace"]["schema_version"] == "tisl.parameter-workspace/v1"
    assert payload["parameter_workspace"]["revision"] == 0
    assert len(payload["parameter_workspace"]["sha256"]) == 64
    assert set(payload["profile_details"]) == {
        profile["device_id"] for profile in payload["profiles"]
    }
    assert payload["profile_details"]["magic-reference"]["qubits"]


def test_client_exposes_json_api_errors_without_html_or_transport_details(api_server):
    with pytest.raises(ApiError, match="unknown control optimizer") as exc:
        ApiClient(api_server).post("/control-optimizations", {
            "optimizer_id": "not-registered", "profile": "magic-reference",
        })
    assert exc.value.status == 400


@pytest.mark.parametrize("url", ["", "127.0.0.1:8420", "file:///tmp/backend"])
def test_client_rejects_non_http_backend_addresses(url):
    with pytest.raises(ValueError, match="invalid API base URL"):
        ApiClient(url)
