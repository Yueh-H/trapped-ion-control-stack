from __future__ import annotations

import json
import threading

import pytest

from tisl.contracts import (
    PARAMETER_WORKSPACE_SCHEMA,
    ParameterWorkspace,
    ParameterWorkspaceContractError,
    ParameterWorkspaceUpdate,
)
from tisl.core import (
    ParameterWorkspaceConflict,
    ParameterWorkspaceStore,
    ParameterWorkspaceStoreError,
)
from tisl.service.parameter_workspace import (
    default_parameter_workspace_path,
    persistent_parameter_workspace_store,
)


def update(
    workspace: ParameterWorkspace,
    *,
    values=None,
    selection=None,
    partial: bool,
) -> ParameterWorkspaceUpdate:
    return ParameterWorkspaceUpdate(
        expected_revision=workspace.revision,
        expected_sha256=workspace.sha256(),
        values=values,
        selection=selection,
        partial=partial,
    )


def test_snapshot_is_versioned_hashed_namespaced_and_json_safe():
    workspace = ParameterWorkspace(
        revision=4,
        values={
            "scan.shots": 100,
            "automation.segments": [{"duration_us": 2.5}],
        },
        selection={"workspace.active": "scan", "scan.profile_id": "rabi"},
    )

    payload = workspace.to_dict()

    assert payload["schema_version"] == PARAMETER_WORKSPACE_SCHEMA
    assert payload["revision"] == 4
    assert len(payload["sha256"]) == 64
    assert ParameterWorkspace.from_dict(payload).to_dict() == payload
    json.dumps(payload, allow_nan=False)


@pytest.mark.parametrize(
    "constructor",
    [
        lambda: ParameterWorkspace(values={"shots": 10}),
        lambda: ParameterWorkspace(values={"scan.shots": float("nan")}),
        lambda: ParameterWorkspace(selection={"workspace.active": float("inf")}),
        lambda: ParameterWorkspace(revision=True),
        lambda: ParameterWorkspaceUpdate.from_dict({
            "expected_revision": 0,
            "expected_sha256": "0" * 64,
            "values": {},
            "selection": {},
            "unknown": True,
        }, partial=False),
    ],
)
def test_unknown_unnamespaced_and_nonfinite_values_fail_closed(constructor):
    with pytest.raises(ParameterWorkspaceContractError):
        constructor()


def test_workspace_document_rejects_unknown_fields_and_hash_tampering():
    payload = ParameterWorkspace(values={"scan.shots": 10}).to_dict()
    payload["unknown"] = True
    with pytest.raises(ParameterWorkspaceContractError, match="unknown"):
        ParameterWorkspace.from_dict(payload)

    payload.pop("unknown")
    payload["values"]["scan.shots"] = 11
    with pytest.raises(ParameterWorkspaceContractError, match="does not match"):
        ParameterWorkspace.from_dict(payload)


def test_put_replaces_patch_merges_and_optimistic_checks_are_atomic():
    store = ParameterWorkspaceStore()
    initial = store.snapshot()
    replaced = store.apply(update(
        initial,
        values={"scan.shots": 50},
        selection={"workspace.active": "scan"},
        partial=False,
    ))
    assert replaced.revision == 1
    assert replaced.values == {"scan.shots": 50}

    patched = store.apply(update(
        replaced,
        values={"automation.dc_bias_v": 0.75},
        selection={"automation.profile_id": "segmented-awg-reference"},
        partial=True,
    ))
    assert patched.revision == 2
    assert patched.values == {
        "scan.shots": 50,
        "automation.dc_bias_v": 0.75,
    }
    assert patched.selection == {
        "workspace.active": "scan",
        "automation.profile_id": "segmented-awg-reference",
    }

    with pytest.raises(ParameterWorkspaceConflict):
        store.apply(update(
            replaced,
            values={"scan.shots": 999},
            partial=True,
        ))
    wrong_hash = ParameterWorkspaceUpdate(
        expected_revision=patched.revision,
        expected_sha256="0" * 64,
        values={"scan.shots": 999},
        selection=None,
        partial=True,
    )
    with pytest.raises(ParameterWorkspaceConflict):
        store.apply(wrong_hash)
    assert store.snapshot().to_dict() == patched.to_dict()


def test_two_writers_from_one_snapshot_cannot_both_commit():
    store = ParameterWorkspaceStore()
    initial = store.snapshot()
    barrier = threading.Barrier(3)
    committed: list[ParameterWorkspace] = []
    conflicts: list[ParameterWorkspaceConflict] = []

    def writer(key: str) -> None:
        command = update(initial, values={key: True}, partial=True)
        barrier.wait()
        try:
            committed.append(store.apply(command))
        except ParameterWorkspaceConflict as exc:
            conflicts.append(exc)

    threads = [
        threading.Thread(target=writer, args=("scan.enabled",)),
        threading.Thread(target=writer, args=("automation.enabled",)),
    ]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=2.0)

    assert all(not thread.is_alive() for thread in threads)
    assert len(committed) == 1
    assert len(conflicts) == 1
    assert store.snapshot().revision == 1


def test_injected_path_is_atomically_persisted_and_reloaded(tmp_path):
    path = tmp_path / "state" / "parameter-workspace.json"
    store = persistent_parameter_workspace_store(path)
    initial = store.snapshot()
    saved = store.apply(update(
        initial,
        values={"fullstack.cool_us": 200.0},
        selection={"workspace.active": "fullstack"},
        partial=False,
    ))

    assert path.is_file()
    assert json.loads(path.read_text(encoding="utf-8")) == saved.to_dict()
    assert list(path.parent.glob(".*.tmp")) == []
    assert persistent_parameter_workspace_store(path).snapshot().to_dict() == saved.to_dict()

    corrupted = saved.to_dict()
    corrupted["revision"] += 1
    path.write_text(json.dumps(corrupted), encoding="utf-8")
    with pytest.raises(ParameterWorkspaceStoreError, match="does not match"):
        persistent_parameter_workspace_store(path)


def test_operator_workspace_path_defaults_to_home_and_supports_env_override(
    monkeypatch, tmp_path,
):
    monkeypatch.delenv("TISL_PARAMETER_WORKSPACE_PATH", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert default_parameter_workspace_path() == tmp_path / ".tisl" / "parameter-workspace.json"

    override = tmp_path / "operator" / "active.json"
    monkeypatch.setenv("TISL_PARAMETER_WORKSPACE_PATH", str(override))
    assert default_parameter_workspace_path() == override

    monkeypatch.setenv("TISL_PARAMETER_WORKSPACE_PATH", "   ")
    with pytest.raises(ValueError, match="must not be empty"):
        default_parameter_workspace_path()


def test_make_server_without_workspace_path_stays_in_memory(monkeypatch, tmp_path):
    from tisl.service import RunManager, make_server

    monkeypatch.delenv("TISL_PARAMETER_WORKSPACE_PATH", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    server = make_server(RunManager(source_commit="test"), host="127.0.0.1", port=0)
    try:
        assert not (tmp_path / ".tisl" / "parameter-workspace.json").exists()
    finally:
        server.server_close()


def test_serve_and_embedded_gui_server_share_operator_workspace_path(
    monkeypatch, tmp_path, capsys,
):
    import tisl.gui.app as gui_app
    import tisl.service as service_package
    import tisl.service.app as service_app

    workspace_path = tmp_path / "restart" / "workspace.json"
    monkeypatch.setenv("TISL_PARAMETER_WORKSPACE_PATH", str(workspace_path))
    captured: list[object] = []

    class FakeServer:
        def serve_forever(self):
            return None

        def shutdown(self):
            return None

        def server_close(self):
            return None

    def fake_make_server(_manager, **kwargs):
        captured.append(kwargs.get("parameter_workspace_path"))
        return FakeServer()

    monkeypatch.setattr(service_app, "make_server", fake_make_server)
    service_app.serve(port=0, source_commit="test")
    startup_output = capsys.readouterr()
    jsonl = [line for line in startup_output.out.splitlines() if line]
    assert jsonl
    assert all(json.loads(line)["schema_version"] == "tisl.observation/v1" for line in jsonl)
    assert "tisl service on" in startup_output.err
    assert "desktop" in startup_output.err

    class FakeApplication:
        def __init__(self, _argv):
            pass

        def setStyle(self, _style):
            pass

        def setApplicationName(self, _name):
            pass

        def setOrganizationName(self, _name):
            pass

        def setStyleSheet(self, _style):
            pass

        def exec(self):
            return 0

    class FakeWindow:
        def __init__(self, _client):
            pass

        def show(self):
            pass

    monkeypatch.setattr(service_package, "make_server", fake_make_server)
    monkeypatch.setattr(gui_app, "QApplication", FakeApplication)
    monkeypatch.setattr(gui_app, "ControlStudio", FakeWindow)
    assert gui_app.run_gui(api_url="http://127.0.0.1:1", start_server=True) == 0
    assert captured == [workspace_path, workspace_path]


def test_returned_snapshot_cannot_mutate_the_store():
    store = ParameterWorkspaceStore()
    snapshot = store.snapshot()
    snapshot.values["scan.shots"] = 999
    assert store.snapshot().values == {}
