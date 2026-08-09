"""Compatibility and dependency guards for the decomposed HTTP boundary."""

from __future__ import annotations

import ast
import itertools
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

import tisl.service as service
from tisl.service import app, http_bootstrap, http_runtime
from tisl.service import (
    http_catalog_routes,
    http_compute_routes,
    http_run_routes,
    http_streaming_routes,
    http_workspace_routes,
)
from tisl.service import hardware, parameter_workspace, persistence, runs


ROOT = Path(__file__).resolve().parents[2]
SERVICE = ROOT / "src" / "tisl" / "service"
HTTP_MODULES = (
    "tisl.service.http_runtime",
    "tisl.service.http_bootstrap",
    "tisl.service.app",
)
ROUTE_MODULES = (
    http_workspace_routes,
    http_catalog_routes,
    http_compute_routes,
    http_run_routes,
    http_streaming_routes,
)
RUNTIME_IDENTITY_EXPORTS = (
    "_BoundedThreadingHTTPServer",
    "_ClientError",
    "_ThreadingHTTPServerV6",
    "_config_from_payload",
    "_is_loopback_server_address",
    "_is_numeric_loopback_address",
    "_reject_json_constant",
)


def _relative_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        node.module or ""
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.level
    }


def test_app_preserves_public_and_runtime_facade_identities() -> None:
    assert service.Handler is app.Handler
    assert service.make_server is app.make_server
    assert service.serve is app.serve
    assert app.HTTP_MAX_WORKERS == http_runtime.HTTP_MAX_WORKERS
    assert app.HTTP_CONNECTION_TIMEOUT_S == http_runtime.HTTP_CONNECTION_TIMEOUT_S
    for name in RUNTIME_IDENTITY_EXPORTS:
        assert getattr(app, name) is getattr(http_runtime, name)


def test_runtime_helpers_preserve_fail_closed_semantics() -> None:
    expected = {
        "127.0.0.1": True,
        "::1": True,
        "::ffff:127.0.0.1": True,
        "0.0.0.0": False,
        "localhost": False,
        "192.0.2." + "1": False,
    }
    assert {
        host: http_runtime._is_numeric_loopback_address(host)
        for host in expected
    } == expected
    with pytest.raises(ValueError, match="non-finite JSON number"):
        http_runtime._reject_json_constant("NaN")
    error = http_runtime._ClientError("conflict", 409)
    assert str(error) == "conflict"
    assert error.status == 409


def test_transport_and_bootstrap_have_no_import_back_edge_to_app() -> None:
    assert "app" not in _relative_imports(SERVICE / "http_runtime.py")
    assert "app" not in _relative_imports(SERVICE / "http_bootstrap.py")
    assert app._compose_server is http_bootstrap.compose_server
    assert app._serve_http_service is http_bootstrap.serve_http_service


def _class_methods(path: Path, class_name: str) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    class_node = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == class_name
    )
    return {
        node.name
        for node in class_node.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def test_app_handler_is_transport_only_and_route_ownership_is_exhaustive() -> None:
    app_methods = _class_methods(SERVICE / "app.py", "Handler")
    assert not {name for name in app_methods if name.startswith("_h_")}
    assert not app_methods & {
        "_automation_plan",
        "_bind_run_workspace",
        "_update_parameter_workspace",
        "_validate_parameter_workspace_reference",
        "_sse",
    }

    route_classes = {
        http_workspace_routes: "WorkspaceRoutes",
        http_catalog_routes: "CatalogRoutes",
        http_compute_routes: "ComputeRoutes",
        http_run_routes: "RunRoutes",
        http_streaming_routes: "StreamingRoutes",
    }
    owners: dict[str, list[str]] = {}
    for module, class_name in route_classes.items():
        path = Path(module.__file__ or "")
        for method in _class_methods(path, class_name):
            if method.startswith("_h_"):
                owners.setdefault(method.removeprefix("_h_"), []).append(
                    module.__name__
                )

    declared = {route.handler for route in service.ROUTES}
    assert set(owners) == declared
    assert all(len(modules) == 1 for modules in owners.values()), owners
    assert all(hasattr(app.Handler, f"_h_{handler}") for handler in declared)


def test_route_families_have_no_back_edge_and_app_has_no_domain_imports() -> None:
    for module in ROUTE_MODULES:
        path = Path(module.__file__ or "")
        assert "app" not in _relative_imports(path), module.__name__

    tree = ast.parse((SERVICE / "app.py").read_text(encoding="utf-8"))
    domain_roots = {
        "automation",
        "calibration",
        "compiler",
        "control_store_ops",
        "devices",
        "optimization",
        "persistence",
        "registry",
        "scan_store",
    }
    offenders = {
        node.module.split(".", 1)[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
        and node.module.split(".", 1)[0] in domain_roots
    }
    assert not offenders


def test_http_modules_import_in_every_order_without_a_cycle() -> None:
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(ROOT / "src"), environment.get("PYTHONPATH", "")) if part
    )
    for import_order in itertools.permutations(HTTP_MODULES):
        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                "; ".join(f"import {module}" for module in import_order),
            ],
            cwd=ROOT,
            env=environment,
            capture_output=True,
            text=True,
            timeout=10,
        )

        assert completed.returncode == 0, (
            f"import order {import_order!r} failed:\n"
            f"{completed.stdout}{completed.stderr}"
        )


def _patch_bootstrap_dependencies(monkeypatch, control_type):
    state = {
        "hub_closed": False,
        "control_closed": False,
        "server_closed": False,
    }

    class FakeHub:
        def __init__(self, **_kwargs) -> None:
            pass

        def close(self, *, timeout_s: float) -> bool:
            del timeout_s
            state["hub_closed"] = True
            return True

    class FakeStore:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

    class FakeManager:
        def __init__(self, **_kwargs) -> None:
            pass

    monkeypatch.setattr(http_bootstrap, "ObservabilityHub", FakeHub)
    monkeypatch.setattr(hardware, "HardwareControlPlane", control_type)
    monkeypatch.setattr(hardware, "default_control_store_path", lambda: Path("control.db"))
    monkeypatch.setattr(hardware, "default_lease_path", lambda _path: Path("control.lease"))
    monkeypatch.setattr(persistence, "SqliteControlStore", FakeStore)
    monkeypatch.setattr(runs, "RunManager", FakeManager)
    monkeypatch.setattr(
        parameter_workspace,
        "default_parameter_workspace_path",
        lambda: Path("workspace.json"),
    )
    return state


def test_bootstrap_closes_hub_when_control_construction_fails(monkeypatch) -> None:
    class BrokenControl:
        def __init__(self, *_args, **_kwargs) -> None:
            raise RuntimeError("lease acquisition failed")

    state = _patch_bootstrap_dependencies(monkeypatch, BrokenControl)
    with pytest.raises(RuntimeError, match="lease acquisition failed"):
        http_bootstrap.serve_http_service(lambda *_args, **_kwargs: None)
    assert state["hub_closed"] is True


def test_bootstrap_closes_control_and_hub_when_server_factory_fails(monkeypatch) -> None:
    state = None

    class FakeControl:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def close(self) -> None:
            assert state is not None
            state["control_closed"] = True

    state = _patch_bootstrap_dependencies(monkeypatch, FakeControl)

    def fail_server_factory(*_args, **_kwargs):
        raise OSError("address already in use")

    with pytest.raises(OSError, match="address already in use"):
        http_bootstrap.serve_http_service(fail_server_factory)
    assert state["control_closed"] is True
    assert state["hub_closed"] is True


def test_bootstrap_closes_hub_even_when_control_close_fails(monkeypatch) -> None:
    state = None

    class BrokenCloseControl:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def close(self) -> None:
            assert state is not None
            state["control_closed"] = True
            raise RuntimeError("control close failed")

    class FakeServer:
        server_address = ("::1", 43123, 0, 0)

        def serve_forever(self) -> None:
            return None

        def server_close(self) -> None:
            assert state is not None
            state["server_closed"] = True

    state = _patch_bootstrap_dependencies(monkeypatch, BrokenCloseControl)
    with pytest.raises(RuntimeError, match="control close failed"):
        http_bootstrap.serve_http_service(
            lambda *_args, **_kwargs: FakeServer(),
            host="::1",
            port=0,
        )
    assert state == {
        "hub_closed": True,
        "control_closed": True,
        "server_closed": True,
    }


def test_bootstrap_closes_control_and_hub_even_when_server_close_fails(
    monkeypatch,
) -> None:
    state = None

    class FakeControl:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def close(self) -> None:
            assert state is not None
            state["control_closed"] = True

    class BrokenCloseServer:
        server_address = ("127.0.0.1", 43123)

        def serve_forever(self) -> None:
            return None

        def server_close(self) -> None:
            assert state is not None
            state["server_closed"] = True
            raise RuntimeError("server close failed")

    state = _patch_bootstrap_dependencies(monkeypatch, FakeControl)
    with pytest.raises(RuntimeError, match="server close failed"):
        http_bootstrap.serve_http_service(
            lambda *_args, **_kwargs: BrokenCloseServer(),
        )
    assert state == {
        "hub_closed": True,
        "control_closed": True,
        "server_closed": True,
    }


def test_bootstrap_reports_the_bracketed_bound_ipv6_address(
    monkeypatch, capsys,
) -> None:
    state = None

    class FakeControl:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def close(self) -> None:
            assert state is not None
            state["control_closed"] = True

    class FakeServer:
        server_address = ("::1", 43123, 0, 0)

        def serve_forever(self) -> None:
            return None

        def server_close(self) -> None:
            assert state is not None
            state["server_closed"] = True

    state = _patch_bootstrap_dependencies(monkeypatch, FakeControl)
    http_bootstrap.serve_http_service(
        lambda *_args, **_kwargs: FakeServer(),
        host="::1",
        port=0,
    )
    stderr = capsys.readouterr().err
    assert "http://[::1]:43123" in stderr
    assert "http://::1" not in stderr
    assert ":0" not in stderr


@pytest.mark.parametrize(
    "initial_chunk",
    [
        b"G",
        (
            b"POST /api/v1/runs HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Type: application/json\r\n"
            b"Content-Length: 1000\r\n\r\n{"
        ),
    ],
    ids=("headers", "body"),
)
def test_absolute_request_read_deadline_releases_a_slow_drip_worker(
    initial_chunk: bytes,
) -> None:
    manager = service.RunManager(source_commit="absolute-deadline-test")
    server = service.make_server(
        manager,
        host="127.0.0.1",
        port=0,
        http_max_workers=1,
        http_connection_timeout_s=0.2,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    address = ("127.0.0.1", server.server_address[1])
    slow = socket.create_connection(address, timeout=1)
    try:
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            if server.capacity_status()["active_workers"] == 1:
                break
            time.sleep(0.01)
        assert server.capacity_status()["active_workers"] == 1

        started = time.monotonic()
        slow.sendall(initial_chunk)
        while time.monotonic() - started < 0.7:
            try:
                slow.sendall(b"G")
            except OSError:
                break
            time.sleep(0.05)
            if server.capacity_status()["active_workers"] == 0:
                break

        release_deadline = time.monotonic() + 1.0
        while time.monotonic() < release_deadline:
            if server.capacity_status()["active_workers"] == 0:
                break
            time.sleep(0.01)
        assert server.capacity_status()["active_workers"] == 0
        assert time.monotonic() - started < 1.5

        with urllib.request.urlopen(
            f"http://{address[0]}:{address[1]}{service.API_PREFIX}/health",
            timeout=2,
        ) as response:
            assert response.status == 200
    finally:
        slow.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_request_read_deadline_is_disarmed_before_a_long_sse_response() -> None:
    manager = service.RunManager(source_commit="sse-deadline-test")
    server = service.make_server(
        manager,
        host="127.0.0.1",
        port=0,
        http_connection_timeout_s=0.1,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    address = ("127.0.0.1", server.server_address[1])
    response = None
    try:
        response = urllib.request.urlopen(
            f"http://{address[0]}:{address[1]}{service.API_PREFIX}/stream",
            timeout=2,
        )
        assert response.status == 200
        assert response.headers["Content-Type"].startswith("text/event-stream")
        first_keepalive = response.readline()
        assert first_keepalive == b": keepalive\n"
        time.sleep(0.35)
        buffered = b"".join(response.readline() for _ in range(4))
        assert b": keepalive\n" in buffered
    finally:
        if response is not None:
            response.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
