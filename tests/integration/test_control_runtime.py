from __future__ import annotations

import io
import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from tisl import records, registry
from tisl.control import (
    ArtiqDatasetTransport,
    ControlProgramAdmissionError,
    ControlEventStream,
    ControlRunner,
    ControlWorkAdmissionError,
    JsonlTransport,
    MemoryTransport,
)
from tisl.control import runtime as control_runtime
from tisl.control.runtime import _repository_state
from tisl.contracts import RunConfig, ScanAxis, TerminalState, sha256_of_bytes
from tisl.contracts.control_event import ControlEventError, ControlStage
from tisl.kernels import harness

pytestmark = pytest.mark.daxsim

BELL_QASM = """OPENQASM 3.0;
qubit[2] q;
bit[2] c;
h q[0];
cx q[0], q[1];
measure q -> c;
"""


class FakeDatasetWriter:
    def __init__(self) -> None:
        self.datasets: dict[str, object] = {}

    def set_dataset(
        self,
        key: str,
        value: object,
        *,
        broadcast: bool = False,
    ) -> None:
        assert broadcast is True
        self.datasets[key] = value


class FailOnceOnKindTransport:
    def __init__(self, kind: str) -> None:
        self._kind = kind
        self._failed = False
        self.events = []

    def publish(self, event) -> None:
        if event.kind == self._kind and not self._failed:
            self._failed = True
            raise OSError(f"injected {self._kind} transport failure")
        self.events.append(event)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        return None


@pytest.fixture(autouse=True)
def require_dax_sim() -> None:
    try:
        harness.require_dax_sim()
    except harness.DaxSimUnavailable as exc:
        pytest.skip(str(exc))


def runner(now: str) -> ControlRunner:
    return ControlRunner(
        source_commit="test-control-runtime",
        dirty=False,
        now=lambda: now,
    )


def config(*, axes: tuple[ScanAxis, ...], label: str) -> RunConfig:
    return RunConfig(
        profile_id="magic-reference",
        adapter="artiq_program",
        axes=axes,
        shots=40,
        qubits=(0, 1),
        seed=7,
        analysis="snapshot",
        label=label,
        extras={
            "qasm": BELL_QASM,
            "profile": "magic-reference",
            "control_request_schema": ("tisl.qasm-run/v1" if not axes else "tisl.scan-run/v1"),
            "control_program_kind": "qasm",
        },
    )


def test_true_one_shot_bell_qasm_has_complete_control_lifecycle() -> None:
    cfg = config(axes=(), label="bell-one-shot")
    memory = MemoryTransport()
    stream = ControlEventStream(None, memory, wall_clock=lambda: 100.0)

    report = runner("20260810-010101").run(cfg, stream)

    result = report.run_result
    assert cfg.axes == ()
    assert cfg.total_points == 1
    assert result.terminal_state is TerminalState.COMPLETED
    assert result.completed_points == result.total_points == 1
    assert result.evidence.lane.adapter == "artiq_program"
    assert result.evidence.synthetic is True
    assert result.evidence.hardware_claim_eligible is False

    events = memory.events
    assert [item.sequence for item in events] == list(range(1, len(events) + 1))
    assert all(item.run_id == str(result.run_id) for item in events)
    assert {item.stage for item in events} == {
        ControlStage.BEFORE,
        ControlStage.DURING,
        ControlStage.AFTER,
    }
    assert [(item.kind, item.stage) for item in events[:2]] == [
        ("request", ControlStage.BEFORE),
        ("backend", ControlStage.BEFORE),
    ]
    request = events[0].payload
    assert request["mode"] == "one_shot"
    assert request["dimensions"] == 0
    assert request["total_points"] == 1
    assert request["program_sha256"] == sha256_of_bytes(BELL_QASM.encode("utf-8"))
    assert request["program_kind"] == "qasm"

    lifecycle = [item for item in events if item.kind == "lifecycle"]
    assert [item.payload["phase"] for item in lifecycle] == [
        "created",
        "preparing",
        "prepared",
        "running",
        "finalizing",
        "finalized",
    ]
    assert [item.stage for item in lifecycle] == [
        ControlStage.BEFORE,
        ControlStage.BEFORE,
        ControlStage.BEFORE,
        ControlStage.DURING,
        ControlStage.AFTER,
        ControlStage.AFTER,
    ]
    assert [item.payload["state_rev"] for item in lifecycle] == [1, 2, 3, 4, 5, 6]

    points = [item for item in events if item.kind == "point"]
    assert len(points) == 1
    assert points[0].stage is ControlStage.DURING
    assert points[0].payload["index"] == 0
    assert points[0].payload["coordinates"] == {}
    assert points[0].payload["readout_qubits"] == [0, 1]
    assert sum(points[0].payload["counts"]) == points[0].payload["shots"] == 40

    observations = [item for item in events if item.kind == "observation"]
    minimum_observation_stages = {
        "preflight": ControlStage.BEFORE,
        "admission": ControlStage.BEFORE,
        "execute": ControlStage.DURING,
        "analyze": ControlStage.AFTER,
        "evidence": ControlStage.AFTER,
    }
    stage_order = {
        ControlStage.BEFORE: 0,
        ControlStage.DURING: 1,
        ControlStage.AFTER: 2,
    }
    for operation, minimum_stage in minimum_observation_stages.items():
        matching = [item for item in observations if item.payload["operation"] == operation]
        assert matching, operation
        assert all(stage_order[item.stage] >= stage_order[minimum_stage] for item in matching), (
            operation
        )

    assert [stage_order[item.stage] for item in events] == sorted(
        stage_order[item.stage] for item in events
    )
    preflight = [item for item in events if item.kind == "preflight"]
    assert len(preflight) == 1
    assert preflight[0].stage is ControlStage.BEFORE
    assert preflight[0].payload["checks"]

    summaries = [item for item in events if item.kind == "observability_summary"]
    assert len(summaries) == 1
    assert summaries[0].stage is ControlStage.AFTER
    assert summaries[0].payload["trace_id"] == report.trace_id
    assert summaries[0].payload["recent_event_count"] >= len(observations)

    terminal = events[-1]
    assert terminal.kind == "result"
    assert terminal.stage is ControlStage.AFTER
    assert terminal.payload["terminal_state"] == "completed"
    assert terminal.payload["completed_points"] == terminal.payload["total_points"] == 1
    assert terminal.payload["effective_config_sha256"] == cfg.sha256()
    assert terminal.payload["trace_id"] == report.trace_id


def test_two_dimensional_scan_preserves_complete_coordinate_product_order() -> None:
    axes = (
        ScanAxis("op:0", "duration_us", 1.0, 2.0, 2),
        ScanAxis("gate:xxphase", "pm_depth", 0.5, 1.0, 3),
    )
    cfg = config(axes=axes, label="bell-two-dimensional")
    memory = MemoryTransport()

    report = runner("20260810-020202").run(
        cfg,
        ControlEventStream(None, memory, wall_clock=lambda: 200.0),
    )

    assert report.run_result.terminal_state is TerminalState.COMPLETED
    assert report.run_result.completed_points == report.run_result.total_points == 6
    points = [item.payload for item in memory.events if item.kind == "point"]
    assert [point["index"] for point in points] == list(range(6))
    assert [point["coordinates"] for point in points] == [
        {"op:0.duration_us": 1.0, "gate:xxphase.pm_depth": 0.5},
        {"op:0.duration_us": 1.0, "gate:xxphase.pm_depth": 0.75},
        {"op:0.duration_us": 1.0, "gate:xxphase.pm_depth": 1.0},
        {"op:0.duration_us": 2.0, "gate:xxphase.pm_depth": 0.5},
        {"op:0.duration_us": 2.0, "gate:xxphase.pm_depth": 0.75},
        {"op:0.duration_us": 2.0, "gate:xxphase.pm_depth": 1.0},
    ]
    assert all(
        set(point["coordinates"])
        == {
            "op:0.duration_us",
            "gate:xxphase.pm_depth",
        }
        for point in points
    )


def test_qasm_cannot_be_silently_ignored_by_parameter_only_adapter() -> None:
    cfg = RunConfig(
        profile_id="software-reference",
        adapter="sim",
        axes=(),
        shots=10,
        qubits=(0, 1),
        seed=7,
        analysis="snapshot",
        label="reject-ignored-qasm",
        extras={
            "qasm": BELL_QASM,
            "control_program_kind": "qasm",
            "control_request_schema": "tisl.qasm-run/v1",
        },
    )
    memory = MemoryTransport()

    stream = ControlEventStream(None, memory, wall_clock=lambda: 250.0)
    with pytest.raises(ControlProgramAdmissionError, match="does not accept"):
        runner("20260810-025959").run(
            cfg,
            stream,
        )

    assert not [event for event in memory.events if event.kind == "point"]
    admission = [event for event in memory.events if event.kind == "admission"]
    assert len(admission) == 1
    assert admission[0].payload["passed"] is False
    assert admission[0].payload["program_kind"] == "qasm"
    terminal = [event for event in memory.events if event.kind in {"result", "rejection"}]
    assert len(terminal) == 1
    assert terminal[0] is memory.events[-1]
    assert terminal[0].kind == "rejection"
    assert terminal[0].stage is ControlStage.AFTER
    assert terminal[0].payload["terminal_state"] == "rejected"
    assert terminal[0].payload["error_type"] == "ControlProgramAdmissionError"
    assert stream.terminal is True


def test_dataset_capacity_rejects_before_any_point_and_still_writes_terminal() -> None:
    cfg = config(axes=(), label="reject-dataset-capacity")
    memory = MemoryTransport()
    writer = FakeDatasetWriter()
    stream = ControlEventStream(
        None,
        memory,
        ArtiqDatasetTransport(writer, max_events=64),
        wall_clock=lambda: 275.0,
    )

    with pytest.raises(ControlEventError, match="requires up to 65 dataset events"):
        runner("20260810-030000").run(cfg, stream)

    assert [event.kind for event in memory.events] == ["rejection"]
    assert memory.events[0].stage is ControlStage.AFTER
    assert memory.events[0].payload["error_type"] == "ControlEventError"
    assert stream.terminal is True

    run_id = stream.run_id
    assert run_id is not None
    base = f"tisl.control.{run_id}"
    stored_rejection = json.loads(str(writer.datasets[f"{base}.result"]))
    manifest = json.loads(str(writer.datasets[f"{base}.manifest"]))
    assert stored_rejection == memory.events[0].to_dict()
    assert stored_rejection["type"] == "rejection"
    assert not any(".points." in key for key in writer.datasets)
    assert manifest == {
        "schema": "tisl.control-event/v1",
        "run_id": run_id,
        "event_count": 1,
        "terminal": True,
    }


def test_control_runner_jsonl_and_dataset_transports_are_event_equivalent() -> None:
    cfg = config(axes=(), label="bell-transport-equivalence")
    memory = MemoryTransport()
    output = io.StringIO()
    writer = FakeDatasetWriter()
    stream = ControlEventStream(
        None,
        memory,
        JsonlTransport(output),
        ArtiqDatasetTransport(writer),
        wall_clock=lambda: 300.0,
    )

    report = runner("20260810-030303").run(cfg, stream)

    expected = [item.to_dict() for item in memory.events]
    jsonl = [json.loads(line) for line in output.getvalue().splitlines()]
    base = f"tisl.control.{report.run_result.run_id}.events"
    datasets = [
        json.loads(str(writer.datasets[f"{base}.{sequence:08d}"]))
        for sequence in range(1, len(expected) + 1)
    ]
    manifest = json.loads(str(writer.datasets[f"tisl.control.{report.run_result.run_id}.manifest"]))

    assert jsonl == datasets == expected
    assert manifest == {
        "schema": "tisl.control-event/v1",
        "run_id": str(report.run_result.run_id),
        "event_count": len(expected),
        "terminal": True,
    }


def test_profile_identity_is_stable_across_run_parameters() -> None:
    first_cfg = config(axes=(), label="profile-identity-a")
    second_cfg = replace(
        first_cfg,
        shots=41,
        seed=8,
        label="profile-identity-b",
    )

    first = (
        runner("20260810-040401")
        .run(
            first_cfg,
            ControlEventStream(None, MemoryTransport()),
        )
        .run_result.evidence.provenance
    )
    second = (
        runner("20260810-040402")
        .run(
            second_cfg,
            ControlEventStream(None, MemoryTransport()),
        )
        .run_result.evidence.provenance
    )

    assert len(first.profile_sha256) == 64
    assert first.profile_sha256 == second.profile_sha256
    assert first.profile_sha256 != first.effective_config_sha256
    assert first.effective_config_sha256 != second.effective_config_sha256


def test_repository_provenance_never_uses_the_callers_working_directory(
    tmp_path,
    monkeypatch,
) -> None:
    expected = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=Path(__file__).resolve().parents[2],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    monkeypatch.chdir(tmp_path)

    commit, _dirty = _repository_state()
    assert commit == expected
    assert _repository_state(tmp_path) == ("", True)

    cfg = config(axes=(), label="missing-source-provenance")
    result = (
        ControlRunner(
            source_commit="",
            dirty=True,
            now=lambda: "20260810-040403",
        )
        .run(cfg, ControlEventStream(None, MemoryTransport()))
        .run_result
    )
    assert result.evidence.traceable is False
    assert "source_commit" in result.evidence.provenance.missing_links()


def test_repository_provenance_rejects_an_untracked_installed_module(
    tmp_path,
    monkeypatch,
) -> None:
    repository_root = tmp_path / "enclosing-checkout"
    installed_module = (
        repository_root
        / ".venv/lib/python3.14/site-packages/tisl/control/runtime.py"
    )
    calls: list[list[str]] = []

    def fake_run(command, **kwargs):
        del kwargs
        calls.append(command)
        if command[-2:] == ["rev-parse", "--show-toplevel"]:
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=f"{repository_root}\n",
                stderr="",
            )
        if "ls-files" in command:
            raise subprocess.CalledProcessError(1, command)
        pytest.fail(f"unexpected provenance command: {command}")

    monkeypatch.setattr(control_runtime, "_PACKAGE_MODULE_PATH", installed_module)
    monkeypatch.setattr(
        control_runtime,
        "_PACKAGE_REPOSITORY_ROOT",
        installed_module.parents[3],
    )
    monkeypatch.setattr(control_runtime.subprocess, "run", fake_run)

    assert _repository_state() == ("", True)
    assert len(calls) == 2
    assert calls[1][-1] == str(installed_module.relative_to(repository_root))


@pytest.mark.parametrize("failure_site", ["raw_writer", "record_save"])
def test_post_execution_persistence_failure_is_not_labeled_rejected(
    tmp_path,
    monkeypatch,
    failure_site: str,
) -> None:
    cfg = config(axes=(), label=f"persistence-failure-{failure_site}")
    memory = MemoryTransport()
    stream = ControlEventStream(None, memory)

    if failure_site == "raw_writer":
        monkeypatch.setattr(
            records,
            "raw_writer",
            lambda _directory: (
                lambda _run_id, _points: (_ for _ in ()).throw(OSError("private path"))
            ),
        )
    else:
        monkeypatch.setattr(
            records,
            "save",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("private path")),
        )

    with pytest.raises(OSError, match="private path"):
        runner("20260810-050501").run(cfg, stream, output_dir=tmp_path)

    terminal = memory.events[-1]
    assert terminal.kind == "result"
    assert terminal.payload["terminal_state"] == "failed"
    assert terminal.payload["execution_may_have_occurred"] is True
    assert terminal.payload["retry_safe"] is False
    assert terminal.payload["persistence_status"] == "failed"
    assert terminal.payload["completed_points"] == 1
    assert "private path" not in terminal.payload["message"]
    assert not [event for event in memory.events if event.kind == "rejection"]


def test_adapter_mutation_of_admitted_config_fails_the_terminal_result(monkeypatch) -> None:
    cfg = config(axes=(), label="mutating-adapter")
    delegate = registry.get("artiq_program")

    class MutatingAdapter:
        name = delegate.name
        capability = delegate.capability

        def execute(self, run_config, run_id, sink) -> None:
            delegate.execute(run_config, run_id, sink)
            run_config.extras["qasm"] = "qubit[1] q; measure q[0];"

    monkeypatch.setattr(registry, "get", lambda _adapter: MutatingAdapter())
    memory = MemoryTransport()

    with pytest.raises(RuntimeError, match="mutated the admitted RunConfig"):
        runner("20260810-050502").run(
            cfg,
            ControlEventStream(None, memory),
        )

    request = next(event for event in memory.events if event.kind == "request")
    terminal = memory.events[-1]
    assert request.payload["effective_config_sha256"] == cfg.sha256()
    assert terminal.kind == "result"
    assert terminal.payload["terminal_state"] == "failed"
    assert terminal.payload["retry_safe"] is False


def test_global_control_work_limit_rejects_before_adapter_factory(monkeypatch) -> None:
    cfg = RunConfig(
        profile_id="work-limit",
        adapter="artiq_sim",
        axes=(ScanAxis("raman", "time", 0.0, 1.0, 10_001),),
        shots=1,
        qubits=(0,),
        seed=1,
        analysis="snapshot",
        label="work-limit",
        extras={"control_program_kind": "none"},
    )
    constructed = False

    def forbidden_factory(_adapter):
        nonlocal constructed
        constructed = True
        raise AssertionError("factory must not run")

    monkeypatch.setattr(registry, "get", forbidden_factory)
    memory = MemoryTransport()

    with pytest.raises(ControlWorkAdmissionError, match="global limits"):
        runner("20260810-050503").run(
            cfg,
            ControlEventStream(None, memory),
        )

    assert constructed is False
    admission = [
        event
        for event in memory.events
        if event.kind == "admission" and event.payload.get("check") == "control_work_limits"
    ]
    assert len(admission) == 1
    assert admission[0].payload["passed"] is False
    assert admission[0].payload["exceeded"] == ["points"]
    assert memory.events[-1].kind == "rejection"


def test_partial_point_delivery_does_not_create_a_phantom_report_point() -> None:
    cfg = config(axes=(), label="partial-point-delivery")
    failing = FailOnceOnKindTransport("point")
    memory = MemoryTransport()
    stream = ControlEventStream(None, failing, memory)

    report = runner("20260810-050504").run(cfg, stream)

    assert report.run_result.terminal_state is TerminalState.FAILED
    assert report.run_result.completed_points == 0
    assert report.points == ()
    assert report.to_dict()["points"] == []
    assert stream.point_count == 0
    assert stream.delivery_gap is True
    assert stream.partial_delivery is True
    assert stream.terminal is True
    terminals = [event for event in memory.events if event.kind in {"result", "rejection"}]
    assert len(terminals) == 1
    terminal = terminals[0]
    assert terminal.payload["terminal_state"] == "failed"
    assert terminal.payload["completed_points"] == 0
    assert terminal.payload["delivery"]["gap_detected"] is True
    point_sequence = next(event.sequence for event in memory.events if event.kind == "point")
    assert terminal.payload["delivery"]["first_gap_sequence"] == point_sequence
    assert terminal.payload["delivery"]["last_gap_sequence"] == point_sequence
    assert [event.kind for event in failing.events].count("result") == 1


def test_partial_terminal_delivery_is_not_followed_by_a_second_terminal() -> None:
    cfg = config(axes=(), label="partial-terminal-delivery")
    failing = FailOnceOnKindTransport("result")
    memory = MemoryTransport()
    stream = ControlEventStream(None, failing, memory)

    with pytest.raises(OSError, match="injected result transport failure"):
        runner("20260810-050505").run(cfg, stream)

    terminals = [event for event in memory.events if event.kind in {"result", "rejection"}]
    assert len(terminals) == 1
    assert terminals[0].payload["terminal_state"] == "completed"
    assert stream.terminal is False
    assert stream.terminal_attempted is True
    assert stream.partial_delivery is True
    assert [event.kind for event in failing.events].count("result") == 0
