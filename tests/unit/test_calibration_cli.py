"""``tisl autocal`` end to end against a file-backed store."""

import json

import pytest

from tisl.cli import main


@pytest.fixture
def store(tmp_path):
    return str(tmp_path / "cal.sqlite3")


def _run(capsys, *argv):
    code = main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_graph_plan_maintain_status_values_round_trip(capsys, store, monkeypatch):
    monkeypatch.setattr("sys.stdin", type("Tty", (), {"isatty": staticmethod(lambda: False)})())
    code, out, _ = _run(capsys, "autocal", "graph", "--store", store)
    assert code == 0 and "reference profile=raman-reference" in out
    code, out, _ = _run(capsys, "autocal", "plan", "rabi_pi_time", "--qubit", "0", "--store", store)
    assert code == 0 and "5 node(s)" in out
    code, out, _ = _run(capsys, "autocal", "maintain", "rabi_pi_time", "--qubit", "0", "--store", store)
    assert code == 2 and "needs --yes" in out
    code, out, _ = _run(capsys, "autocal", "maintain", "rabi_pi_time", "--qubit", "0", "--store", store, "--yes", "--dry-run")
    assert code == 0 and "(dry run)" in out and "evidence grade : planned_only" in out
    code, out, _ = _run(capsys, "autocal", "maintain", "rabi_pi_time", "--qubit", "0", "--store", store, "--yes")
    assert code == 0 and "completed runs=5" in out and "evidence grade : software_simulated" in out
    assert "does not prove" in out
    code, out, _ = _run(capsys, "autocal", "maintain", "rabi_pi_time", "--qubit", "0", "--store", store, "--yes")
    assert code == 0 and "nothing to do" in out
    code, out, _ = _run(capsys, "autocal", "status", "--qubit", "0", "--store", store, "--json")
    payload = json.loads(out)
    assert payload["summary"]["stale"] == 0 and payload["summary"]["fresh"] == 4
    code, out, _ = _run(capsys, "autocal", "values", "qubit:0.t_pi_us", "--store", store, "--history")
    records = json.loads(out)
    assert records and records[0]["tier"] == "staged" and records[0]["procedure_kind"] == "scan_fit"


def test_seed_accept_export_import_verify_backup(capsys, store, tmp_path):
    code, out, _ = _run(capsys, "autocal", "seed", "global.xx_gate_us", "200", "--store", store, "--note", "bench notebook")
    assert code == 0 and "tier=staged" in out and "unverified" in out
    code, _, err = _run(capsys, "autocal", "accept", "global.xx_gate_us", "--run-id", "r", "--store", store)
    assert code == 1 and "no trusted-real measurement provider" in err
    export_path = tmp_path / "export.json"
    code, out, _ = _run(capsys, "autocal", "export", str(export_path), "--store", store)
    assert code == 0 and "exported 1 value" in out
    other = str(tmp_path / "other.sqlite3")
    code, out, _ = _run(capsys, "autocal", "import", str(export_path), "--store", other)
    assert code == 0 and "imported 1" in out
    code, _, err = _run(capsys, "autocal", "import", str(export_path), "--store", other)
    assert code == 1 and "empty" in err
    code, out, _ = _run(capsys, "autocal", "store-verify", "--store", store)
    assert code == 0 and json.loads(out)["ok"] is True
    backup = tmp_path / "backup.sqlite3"
    code, out, _ = _run(capsys, "autocal", "store-backup", str(backup), "--store", store)
    assert code == 0 and backup.exists()
    code, _, err = _run(capsys, "autocal", "plan", "ms_gate_time", "--qubit", "0", "--store", store)
    assert code == 2 and "per_pair" in err


def test_status_default_marks_scoped_nodes_and_pair_scope_works(capsys, store):
    code, out, _ = _run(capsys, "autocal", "status", "--store", store)
    assert code == 0 and "scope_required" in out
    code, out, _ = _run(capsys, "autocal", "status", "--pair", "0,1", "--target", "ms_gate_time", "--store", store, "--json")
    assert code == 0 and any(i["instance_id"] == "ms_gate_time[q0_q1]" for i in json.loads(out)["instances"])
    with pytest.raises(SystemExit):
        _run(capsys, "autocal", "status", "--pair", "x", "--store", store)


def test_maintain_json_mode_prints_a_single_json_document(capsys, store):
    code, out, _ = _run(capsys, "autocal", "maintain", "detection_freq", "--store", store, "--yes", "--json")
    payload = json.loads(out)  # would raise if the text plan leaked into stdout
    assert code == 0 and payload["message"] == "completed" and payload["report"]["runs_used"] == 1
    code, out, _ = _run(capsys, "autocal", "maintain", "detection_freq", "--store", store, "--yes", "--json")
    assert code == 0 and json.loads(out)["message"] == "nothing to do"


def test_accept_can_only_succeed_through_a_composed_trusted_provider(capsys, store, monkeypatch):
    import argparse

    from tisl.calibration import cli as autocal_cli
    from tisl.calibration.autocal import TrustedEvidence
    from tisl.calibration.repository import SqliteCalibrationRepository
    from tisl.contracts import DataSource, Proposal

    repo = SqliteCalibrationRepository(store)
    staged = repo.propose(Proposal("global.xx_gate_us", 200.0, DataSource.REAL, 8.0, r_squared=0.99, measured_by_run="real-1"),
                          actor="t", now=1.0)
    repo.close()
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    autocal_cli.add_autocal_parser(
        sub, submit_factory=lambda: (lambda cfg: None),
        trusted_evidence=lambda key, run_id: TrustedEvidence(run_id, staged.content_hash) if run_id == "real-1" else None,
    )
    args = parser.parse_args(["autocal", "accept", "global.xx_gate_us", "--run-id", "real-1", "--store", store])
    assert args.fn(args) == 0
    assert "accepted" in capsys.readouterr().out
    args = parser.parse_args(["autocal", "accept", "global.xx_gate_us", "--run-id", "forged", "--store", store])
    assert args.fn(args) == 1 and "does not vouch" in capsys.readouterr().err
