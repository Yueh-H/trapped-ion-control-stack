from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
QASM_SCRIPT = ROOT / "examples" / "control_scripts" / "run_qasm.py"
SCAN_SCRIPT = ROOT / "examples" / "control_scripts" / "run_scan.py"
EVENT_SCHEMA = "tisl.control-event/v1"
SCAN_SCHEMA = "tisl.scan-run/v1"

BELL_QASM = """OPENQASM 3.0;
qubit[2] q;
bit[2] c;
h q[0];
cx q[0], q[1];
measure q -> c;
"""


def _run(
    script: Path,
    stdin: str,
    *arguments: str,
) -> tuple[subprocess.CompletedProcess[str], list[dict]]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src")
    completed = subprocess.run(
        [sys.executable, str(script), *arguments, "-"],
        cwd=ROOT,
        env=env,
        input=stdin,
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )
    records = [json.loads(line) for line in completed.stdout.splitlines()]
    return completed, records


def _assert_complete_event_stream(events: list[dict]) -> None:
    assert events
    assert all(event["schema"] == EVENT_SCHEMA for event in events)
    assert [event["sequence"] for event in events] == list(range(1, len(events) + 1))
    run_ids = {event["run_id"] for event in events}
    assert len(run_ids) == 1 and None not in run_ids
    assert {event["stage"] for event in events} == {"before", "during", "after"}
    assert [event["type"] for event in events[:3]] == [
        "request",
        "backend",
        "admission",
    ]
    assert events[2]["payload"]["passed"] is True
    assert events[-1]["type"] == "result"
    assert events[-1]["payload"]["terminal_state"] == "completed"


def test_qasm_wrapper_has_true_one_shot_input_to_structured_result() -> None:
    completed, events = _run(QASM_SCRIPT, BELL_QASM)

    assert completed.returncode == 0, completed.stderr or completed.stdout
    assert completed.stderr == ""
    _assert_complete_event_stream(events)
    request = events[0]["payload"]
    assert request["program_kind"] == "qasm"
    assert request["mode"] == "one_shot"
    assert request["dimensions"] == 0
    assert request["total_points"] == 1
    point = next(event["payload"] for event in events if event["type"] == "point")
    assert point["coordinates"] == {}
    assert point["readout_qubits"] == [0, 1]
    assert sum(point["counts"]) == point["shots"] == 100
    result = events[-1]["payload"]
    assert result["completed_points"] == result["total_points"] == 1
    assert result["points"][0]["coordinates"] == {}
    assert result["evidence"]["lane"]["adapter"] == "artiq_program"
    assert result["evidence"]["synthetic"] is True
    assert result["evidence"]["hardware_claim_eligible"] is False


def test_scan_wrapper_accepts_nested_linear_contract_and_complete_coordinates() -> None:
    request = {
        "schema": SCAN_SCHEMA,
        "profile_id": "rabi-time-reference",
        "adapter": "artiq_sim",
        "program": {"kind": "none"},
        "axes": [
            {
                "block": "raman",
                "param": "time",
                "linear": {"start": 0.0, "stop": 12.0, "points": 5},
            }
        ],
        "shots": 20,
        "qubits": [0],
        "seed": 7,
        "analysis": "rabi",
        "label": "scan-script-test",
        "extras": {},
    }
    completed, events = _run(SCAN_SCRIPT, json.dumps(request))

    assert completed.returncode == 0, completed.stderr or completed.stdout
    assert completed.stderr == ""
    _assert_complete_event_stream(events)
    points = [event["payload"] for event in events if event["type"] == "point"]
    assert [point["index"] for point in points] == list(range(5))
    assert [point["x"] for point in points] == [0.0, 3.0, 6.0, 9.0, 12.0]
    assert [point["coordinates"] for point in points] == [
        {"raman.time": value} for value in (0.0, 3.0, 6.0, 9.0, 12.0)
    ]


def test_result_mode_emits_one_canonical_result_object() -> None:
    completed, records = _run(QASM_SCRIPT, BELL_QASM, "--output-format", "result")

    assert completed.returncode == 0
    assert len(records) == 1
    [result] = records
    assert result["schema"] == "tisl.control-result/v1"
    assert result["terminal_state"] == "completed"
    assert result["completed_points"] == result["total_points"] == 1
    assert result["points"][0]["coordinates"] == {}
    assert result["preflight"]["passed"] is True
    assert result["preflight"]["checks"]


def test_result_mode_surfaces_nonblocking_preflight_warnings() -> None:
    request = {
        "schema": SCAN_SCHEMA,
        "profile_id": "software-reference",
        "adapter": "sim",
        "program": {"kind": "none"},
        "axes": [
            {
                "block": f"axis-{index}",
                "param": "value",
                "linear": {"start": 0, "stop": 1, "points": 2},
            }
            for index in range(3)
        ],
        "shots": 4,
        "qubits": [0],
        "seed": None,
        "analysis": "snapshot",
        "label": "warning-result",
        "extras": {},
    }
    completed, records = _run(
        SCAN_SCRIPT,
        json.dumps(request),
        "--output-format",
        "result",
    )

    assert completed.returncode == 0, completed.stdout
    [result] = records
    failed_checks = {
        check["check"]: check for check in result["preflight"]["checks"] if check["passed"] is False
    }
    assert failed_checks["dimensionality_tested"]["critical"] is False
    assert failed_checks["seed_present"]["critical"] is False


def test_large_result_requires_or_persists_a_complete_artifact(tmp_path) -> None:
    request = {
        "schema": SCAN_SCHEMA,
        "profile_id": "rabi-time-reference",
        "adapter": "artiq_sim",
        "program": {"kind": "none"},
        "axes": [
            {
                "block": "raman",
                "param": "time",
                "linear": {"start": 0, "stop": 19, "points": 20},
            }
        ],
        "shots": 4,
        "qubits": [0],
        "seed": 3,
        "analysis": "snapshot",
        "label": "persist-large-result",
        "extras": {},
    }

    rejected, rejection = _run(
        SCAN_SCRIPT,
        json.dumps(request),
        "--output-format",
        "result",
    )
    assert rejected.returncode == 2
    assert rejection[0]["terminal_state"] == "rejected"
    assert "requires --output-dir" in rejection[0]["message"]

    completed, records = _run(
        SCAN_SCRIPT,
        json.dumps(request),
        "--output-format",
        "result",
        "--output-dir",
        str(tmp_path),
    )
    assert completed.returncode == 0, completed.stdout
    [result] = records
    assert result["completed_points"] == 20
    assert len(result["points"]) == 16
    assert result["points_truncated"] == 4
    assert result["record_path"]
    assert (tmp_path / result["record_path"]).is_file()
    raw_ref = result["evidence"]["raw_data"]
    raw = json.loads((tmp_path / raw_ref["path"]).read_text(encoding="utf-8"))
    assert raw["schema"] == "tisl.raw-points/v2"
    assert len(raw["points"]) == 20
    assert raw["points"][0]["readout_qubits"] == [0]
    assert raw["points"][0]["per_qubit"]


def test_parameter_only_adapter_rejects_qasm_before_any_point() -> None:
    completed, events = _run(QASM_SCRIPT, BELL_QASM, "--adapter", "sim")

    assert completed.returncode == 2
    assert completed.stderr == ""
    assert [event["type"] for event in events] == [
        "request",
        "backend",
        "admission",
        "rejection",
    ]
    assert events[2]["payload"]["passed"] is False
    assert events[-1]["payload"]["terminal_state"] == "rejected"


def test_qasm_cli_rejects_a_readout_reservation_missing_measured_qubits() -> None:
    completed, events = _run(QASM_SCRIPT, BELL_QASM, "--qubits", "0")

    assert completed.returncode == 2
    assert [event["type"] for event in events] == ["rejection"]
    assert "reserve every QASM-measured qubit" in events[0]["payload"]["message"]


def test_qasm_cli_rejects_multi_qubit_edge_counter_without_fake_success() -> None:
    completed, events = _run(
        QASM_SCRIPT,
        BELL_QASM,
        "--extras-json",
        '{"readout_source":"edge_counter"}',
    )

    assert completed.returncode != 0
    assert not [event for event in events if event["type"] == "point"]
    terminal = events[-1]
    assert terminal["type"] == "result"
    assert terminal["payload"]["terminal_state"] == "failed"
    assert terminal["payload"]["completed_points"] == 0


def test_qasm_cli_rejects_a_ghost_register_before_backend_execution() -> None:
    qasm = "OPENQASM 3.0; qubit[1] q; x ghost[0]; measure q[0];"
    completed, events = _run(QASM_SCRIPT, qasm)

    assert completed.returncode == 2
    assert completed.stderr == ""
    assert [event["type"] for event in events] == ["rejection"]
    assert events[0]["stage"] == "after"
    assert events[0]["run_id"] is None
    assert events[0]["payload"]["error_type"] == "CircuitParseError"
    assert "ghost[0]" in events[0]["payload"]["message"]


def test_qasm_cli_rejects_mid_circuit_measurement_before_backend_execution() -> None:
    qasm = "qubit[1] q; bit[1] c; h q[0]; measure q[0] -> c[0]; h q[0]; measure q[0] -> c[0];"
    completed, events = _run(QASM_SCRIPT, qasm)

    assert completed.returncode == 2
    assert [event["type"] for event in events] == ["rejection"]
    assert "after measurement" in events[0]["payload"]["message"]


def test_scan_rejects_duplicate_json_and_client_owned_connection_values() -> None:
    duplicate = (
        '{"schema":"tisl.scan-run/v1","profile_id":"a","profile_id":"b",'
        '"adapter":"artiq_sim","program":{"kind":"none"},"axes":[]}'
    )
    completed, events = _run(SCAN_SCRIPT, duplicate)
    assert completed.returncode == 2
    assert events[-1]["type"] == "rejection"
    assert "duplicate JSON key" in events[-1]["payload"]["message"]

    request = {
        "schema": SCAN_SCHEMA,
        "profile_id": "p",
        "adapter": "artiq_sim",
        "program": {"kind": "none"},
        "axes": [
            {
                "block": "raman",
                "param": "time",
                "linear": {"start": 0, "stop": 1, "points": 2},
            }
        ],
        "extras": {"metadata": {"target": "https://lab.invalid"}},
    }
    completed, events = _run(SCAN_SCRIPT, json.dumps(request))
    assert completed.returncode == 2
    assert events[-1]["payload"]["terminal_state"] == "rejected"
    assert "server-owned" in events[-1]["payload"]["message"]
