"""In-process coverage for the supported CLI composition surface."""

from __future__ import annotations

from pathlib import Path

from tisl import cli


def test_read_only_catalog_commands_are_callable_in_process(capsys, monkeypatch) -> None:
    monkeypatch.delenv("TISL_PROFILE_DIR", raising=False)

    assert cli.main(["devices"]) == 0
    assert "max_claim=" in capsys.readouterr().out
    assert cli.main(["profiles", "--verbose"]) == 0
    assert "magic-reference" in capsys.readouterr().out
    assert cli.main(["faultlab", "--failure", "timeout"]) == 0
    assert "timeout" in capsys.readouterr().out


def test_run_replay_and_trace_share_the_in_process_pipeline(tmp_path, capsys) -> None:
    assert cli.main([
        "run",
        "--seed", "20260809",
        "--points", "5",
        "--shots", "20",
        "--out", str(tmp_path),
    ]) == 0
    run_output = capsys.readouterr().out
    assert "terminal" in run_output
    records = [
        path for path in tmp_path.glob("*.json")
        if not path.name.endswith(".points.json")
    ]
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
    assert cli._source_commit() == ("unknown", True)

    missing = Path(tmp_path) / "missing.json"
    assert cli.main(["device-db", "validate", "--path", str(missing)]) == 2
    assert '"valid": false' in capsys.readouterr().err
