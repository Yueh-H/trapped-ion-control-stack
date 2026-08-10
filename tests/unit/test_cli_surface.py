"""In-process coverage for the supported CLI composition surface."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from tisl import cli
from tisl.contracts import AdapterCapability, ClaimLevel


def test_read_only_catalog_commands_are_callable_in_process(capsys, monkeypatch) -> None:
    monkeypatch.delenv("TISL_PROFILE_DIR", raising=False)

    assert cli.main(["devices"]) == 0
    assert "max_claim=" in capsys.readouterr().out
    assert cli.main(["profiles", "--verbose"]) == 0
    assert "magic-reference" in capsys.readouterr().out
    assert cli.main(["faultlab", "--failure", "timeout"]) == 0
    assert "timeout" in capsys.readouterr().out


def test_run_replay_and_trace_share_the_in_process_pipeline(tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.setattr(cli, "_source_commit", lambda: ("a" * 40, False))
    assert (
        cli.main(
            [
                "run",
                "--seed",
                "20260809",
                "--points",
                "5",
                "--shots",
                "20",
                "--out",
                str(tmp_path),
            ]
        )
        == 0
    )
    run_output = capsys.readouterr().out
    assert "terminal" in run_output
    records = [path for path in tmp_path.glob("*.json") if not path.name.endswith(".points.json")]
    assert len(records) == 1

    assert cli.main(["replay", str(records[0])]) == 0
    assert "MATCH" in capsys.readouterr().out
    assert cli.main(["trace", str(records[0])]) == 0
    assert "fully traceable" in capsys.readouterr().out


def test_serve_and_gui_commands_delegate_to_their_composition_roots(
    monkeypatch,
    capsys,
) -> None:
    import tisl.gui.app as gui_app
    import tisl.service as service

    served: dict[str, object] = {}

    def fake_serve(*, host: str, port: int, source_commit: str) -> None:
        served.update(host=host, port=port, source_commit=source_commit)

    monkeypatch.setattr(service, "serve", fake_serve)
    monkeypatch.setattr(cli, "_source_commit", lambda: ("a" * 40, False))
    assert cli.main(["serve", "--host", "::1", "--port", "9000"]) == 0
    assert served == {"host": "::1", "port": 9000, "source_commit": "a" * 40}

    launched: dict[str, object] = {}

    def fake_gui(**kwargs) -> int:
        launched.update(kwargs)
        return 7

    monkeypatch.setattr(gui_app, "run_gui", fake_gui)
    assert cli.main(["gui", "--api-url", "http://127.0.0.1:8420"]) == 7
    assert launched["api_url"] == "http://127.0.0.1:8420"

    def fail_gui(**_kwargs) -> int:
        raise OSError("occupied")

    monkeypatch.setattr(gui_app, "run_gui", fail_gui)
    assert cli.main(["gui", "--start-server"]) == 2
    assert "cannot start desktop API server" in capsys.readouterr().err


def test_source_commit_and_device_database_fail_closed(monkeypatch, tmp_path, capsys) -> None:
    def fail_subprocess(*_args, **_kwargs):
        raise OSError("git unavailable")

    monkeypatch.setattr(cli.subprocess, "run", fail_subprocess)
    assert cli._source_commit() == ("", True)

    missing = Path(tmp_path) / "missing.json"
    assert cli.main(["device-db", "validate", "--path", str(missing)]) == 2
    assert '"valid": false' in capsys.readouterr().err


def test_source_commit_is_resolved_from_package_repository_not_caller_cwd(
    monkeypatch, tmp_path
) -> None:
    calls: list[list[str]] = []

    def fake_subprocess(command, **_kwargs):
        calls.append(command)
        if command[-2:] == ["rev-parse", "--show-toplevel"]:
            output = str(cli._PACKAGE_REPOSITORY_ROOT)
        elif command[-2:] == ["rev-parse", "HEAD"]:
            output = "a" * 40
        else:
            output = ""
        return SimpleNamespace(stdout=output)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.subprocess, "run", fake_subprocess)

    assert cli._source_commit() == ("a" * 40, False)
    assert len(calls) == 4
    assert all(command[:3] == ["git", "-C", str(cli._PACKAGE_REPOSITORY_ROOT)] for command in calls)


def test_noneditable_direct_url_cannot_forge_source_commit(monkeypatch, tmp_path) -> None:
    forged_root = tmp_path / "forged-clean-repository"
    installed_module = forged_root / "site-packages" / "tisl" / "cli.py"
    installed_module.parent.mkdir(parents=True)
    installed_module.write_text("# forged installed module\n", encoding="utf-8")
    direct_url = forged_root / "site-packages" / "tisl-0.3.0.dist-info" / "direct_url.json"
    direct_url.parent.mkdir(parents=True)
    direct_url.write_text(
        json.dumps({"url": forged_root.as_uri(), "dir_info": {}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(cli, "_PACKAGE_MODULE_PATH", installed_module)
    monkeypatch.setattr(cli, "_PACKAGE_REPOSITORY_ROOT", forged_root)
    calls: list[list[str]] = []

    def fake_subprocess(command, **_kwargs):
        calls.append(command)
        if command[-2:] == ["rev-parse", "--show-toplevel"]:
            return SimpleNamespace(stdout=str(forged_root))
        if "ls-files" not in command:
            return SimpleNamespace(stdout="b" * 40)
        raise OSError("executing module is not tracked by the forged repository")

    monkeypatch.setattr(cli.subprocess, "run", fake_subprocess)

    assert cli._source_commit() == ("", True)
    assert len(calls) == 2
    assert calls[0][-2:] == ["rev-parse", "--show-toplevel"]
    assert "ls-files" in calls[1]


def test_replay_reconstructs_with_the_admitted_source_provenance(
    tmp_path, capsys, monkeypatch
) -> None:
    commit = "c" * 40
    source_states = iter(((commit, False), (commit, False), ("", True)))
    source_state_calls = 0

    def source_state() -> tuple[str, bool]:
        nonlocal source_state_calls
        source_state_calls += 1
        return next(source_states)

    monkeypatch.setattr(cli, "_source_commit", source_state)
    assert cli.main(["run", "--seed", "7", "--points", "1", "--out", str(tmp_path)]) == 0
    capsys.readouterr()
    record_path = next(
        path for path in tmp_path.glob("*.json") if not path.name.endswith(".points.json")
    )

    assert cli.main(["replay", str(record_path)]) == 0
    assert "MATCH" in capsys.readouterr().out
    assert source_state_calls == 2


def test_trace_reports_dirty_source_tree_as_untraceable(tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.setattr(cli, "_source_commit", lambda: ("a" * 40, True))
    assert cli.main(["run", "--seed", "7", "--points", "1", "--out", str(tmp_path)]) == 0
    capsys.readouterr()
    record_path = next(
        path for path in tmp_path.glob("*.json") if not path.name.endswith(".points.json")
    )

    assert cli.main(["trace", str(record_path)]) == 1
    output = capsys.readouterr().out
    assert "NOT TRACEABLE" in output
    assert "source_tree_sha256" in output


def test_replay_rejects_mutated_record_before_adapter_factory(
    tmp_path, capsys, monkeypatch
) -> None:
    monkeypatch.setattr(cli, "_source_commit", lambda: ("a" * 40, False))
    assert cli.main(["run", "--seed", "7", "--points", "1", "--out", str(tmp_path)]) == 0
    capsys.readouterr()
    record_path = next(
        path for path in tmp_path.glob("*.json") if not path.name.endswith(".points.json")
    )
    payload = json.loads(record_path.read_text(encoding="utf-8"))
    payload["result"]["terminal_state"] = (
        "failed" if payload["evidence"]["terminal_state"] == "completed" else "completed"
    )
    record_path.write_text(json.dumps(payload), encoding="utf-8")
    factory_calls = 0

    def forbidden_factory(*_args, **_kwargs):
        nonlocal factory_calls
        factory_calls += 1
        raise AssertionError("adapter factory must not run for a rejected record")

    monkeypatch.setattr(cli.registry, "get", forbidden_factory)

    assert cli.main(["replay", str(record_path)]) == 2
    assert factory_calls == 0
    assert '"admitted": false' in capsys.readouterr().out


def test_replay_rejects_dirty_deployed_tree_before_adapter_factory(
    tmp_path, capsys, monkeypatch
) -> None:
    source_state = {"dirty": False}
    monkeypatch.setattr(
        cli,
        "_source_commit",
        lambda: ("a" * 40, source_state["dirty"]),
    )
    assert cli.main(["run", "--seed", "7", "--points", "1", "--out", str(tmp_path)]) == 0
    capsys.readouterr()
    record_path = next(
        path for path in tmp_path.glob("*.json") if not path.name.endswith(".points.json")
    )
    source_state["dirty"] = True
    factory_calls = 0

    def forbidden_factory(*_args, **_kwargs):
        nonlocal factory_calls
        factory_calls += 1
        raise AssertionError("adapter factory must not run from a dirty deployed tree")

    monkeypatch.setattr(cli.registry, "get", forbidden_factory)

    assert cli.main(["replay", str(record_path)]) == 2
    assert factory_calls == 0
    output = capsys.readouterr().out
    assert '"admitted": false' in output
    assert "clean deployed source tree" in output


@pytest.mark.parametrize(
    "adapter",
    ["remote_bridge", "artiq_bridge", "reference_awg", "trusted_subprocess"],
)
def test_replay_rejects_non_allowlisted_adapter_before_factory(
    tmp_path, capsys, monkeypatch, adapter
) -> None:
    monkeypatch.setattr(cli, "_source_commit", lambda: ("a" * 40, False))
    assert cli.main(["run", "--seed", "7", "--points", "1", "--out", str(tmp_path)]) == 0
    capsys.readouterr()
    record_path = next(
        path for path in tmp_path.glob("*.json") if not path.name.endswith(".points.json")
    )
    payload = json.loads(record_path.read_text(encoding="utf-8"))
    verification = cli.records.verify_record(
        payload,
        artifact_root=record_path.parent,
        expected_source_commit="a" * 40,
    )
    assert verification.admitted is True
    unsafe_cfg = replace(cli.records.config_from_record(payload), adapter=adapter)
    monkeypatch.setattr(cli.records, "verify_record", lambda *_args, **_kwargs: verification)
    monkeypatch.setattr(
        cli.records,
        "config_from_record",
        lambda _payload: unsafe_cfg,
    )
    factory_calls = 0

    def forbidden_factory(*_args, **_kwargs):
        nonlocal factory_calls
        factory_calls += 1
        raise AssertionError("adapter factory must not run outside the replay allowlist")

    monkeypatch.setattr(cli.registry, "get", forbidden_factory)

    assert cli.main(["replay", str(record_path)]) == 2
    assert factory_calls == 0
    output = capsys.readouterr().out
    assert "not replay-safe" in output
    assert "allowlist" in output


@pytest.mark.parametrize(("synthetic", "requires_human_approval"), [(False, False), (True, True)])
def test_replay_rejects_unsafe_lane_before_adapter_factory(
    tmp_path, capsys, monkeypatch, synthetic, requires_human_approval
) -> None:
    monkeypatch.setattr(cli, "_source_commit", lambda: ("a" * 40, False))
    assert cli.main(["run", "--seed", "7", "--points", "1", "--out", str(tmp_path)]) == 0
    capsys.readouterr()
    record_path = next(
        path for path in tmp_path.glob("*.json") if not path.name.endswith(".points.json")
    )
    physical_capability = AdapterCapability(
        adapter="sim",
        max_claim_level=ClaimLevel.IMPLEMENTED,
        requires_human_approval=requires_human_approval,
        synthetic=synthetic,
    )
    monkeypatch.setattr(
        cli.registry,
        "all_descriptors",
        lambda: {"sim": SimpleNamespace(capability=physical_capability)},
    )
    factory_calls = 0

    def forbidden_factory(*_args, **_kwargs):
        nonlocal factory_calls
        factory_calls += 1
        raise AssertionError("adapter factory must not run for a side-effect lane")

    monkeypatch.setattr(cli.registry, "get", forbidden_factory)

    assert cli.main(["replay", str(record_path)]) == 2
    assert factory_calls == 0
    assert "not replay-safe" in capsys.readouterr().out
