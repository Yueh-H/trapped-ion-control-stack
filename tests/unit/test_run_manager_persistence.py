"""RunManager integration with the durable SQLite run journal."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tisl.contracts import RunConfig, ScanAxis, TerminalState
from tisl.service import RunManager
from tisl.service.persistence import (
    ControlStoreConflict,
    ControlStoreError,
    SqliteControlStore,
)


def _config(
    label: str,
    *,
    points: int = 5,
    point_delay_s: float = 0.0,
) -> RunConfig:
    extras: dict[str, Any] = {}
    if point_delay_s:
        extras["point_delay_s"] = point_delay_s
    return RunConfig(
        profile_id="persistence-test",
        adapter="sim",
        axes=(ScanAxis("raman", "time", 0.0, 8.0, points),),
        shots=20,
        qubits=(0,),
        seed=17,
        analysis="rabi",
        label=label,
        extras=extras,
    )


def _store(path: Path) -> SqliteControlStore:
    return SqliteControlStore(path, now=lambda: 1_000.0)


class _FailingEventStore:
    """Delegate to SQLite except for one selected journal append."""

    def __init__(
        self,
        backing: SqliteControlStore,
        *,
        event_type: str,
        occurrence: int,
    ) -> None:
        self.backing = backing
        self.event_type = event_type
        self.occurrence = occurrence
        self.seen = 0
        self.failed = False

    def __getattr__(self, name: str):
        return getattr(self.backing, name)

    def record_run_event(
        self,
        *,
        run_id: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> None:
        if event_type == self.event_type:
            self.seen += 1
            if self.seen == self.occurrence and not self.failed:
                self.failed = True
                raise ControlStoreError(
                    f"injected event-store failure at {event_type} #{self.seen}"
                )
        self.backing.record_run_event(
            run_id=run_id,
            event_type=event_type,
            payload=payload,
        )


def test_completed_run_persists_intent_points_lifecycle_and_result_snapshot(tmp_path) -> None:
    path = tmp_path / "control.sqlite3"
    store = _store(path)
    manager = RunManager(source_commit="0" * 40, store=store)

    handle = manager.submit(
        _config("durable-complete", points=5),
        now="20260808-120000",
        blocking=True,
        principal="operator-a",
    )

    assert handle.result is not None
    assert handle.result.terminal_state is TerminalState.COMPLETED
    rows = store.load_run_rows()
    assert len(rows) == 1
    assert rows[0]["run_id"] == str(handle.run_id)
    assert rows[0]["status"] == "completed"
    assert rows[0]["config"] == json.loads(json.dumps(handle.config.to_dict()))
    assert rows[0]["snapshot"]["done"] is True
    assert rows[0]["snapshot"]["terminal_state"] == "completed"
    assert rows[0]["snapshot"]["completed_points"] == 5
    assert rows[0]["snapshot"]["evidence"]["run_id"] == str(handle.run_id)

    events = store.run_events(str(handle.run_id))
    assert [event["sequence"] for event in events] == list(range(1, len(events) + 1))
    assert sum(event["event_type"] == "point" for event in events) == 5
    lifecycle = [event["payload"] for event in events if event["event_type"] == "lifecycle"]
    assert lifecycle[0]["phase"] == "created"
    assert lifecycle[-1]["phase"] == "finalized"
    assert lifecycle[-1]["outcome"] == "completed"


def test_rebuilt_manager_lists_the_completed_durable_snapshot(tmp_path) -> None:
    path = tmp_path / "control.sqlite3"
    first = RunManager(source_commit="0" * 40, store=_store(path))
    completed = first.submit(
        _config("reload-completed", points=3),
        now="20260808-120100",
        blocking=True,
    )

    rebuilt = RunManager(source_commit="0" * 40, store=_store(path))
    snapshots = rebuilt.list_runs()

    assert len(snapshots) == 1
    assert snapshots[0]["run_id"] == str(completed.run_id)
    assert snapshots[0]["done"] is True
    assert snapshots[0]["terminal_state"] == "completed"
    assert snapshots[0]["completed_points"] == 3
    assert rebuilt.cancel(str(completed.run_id)) is False
    assert rebuilt.durable_events(str(completed.run_id))


def test_rebuild_marks_an_active_run_indeterminate_without_cancel_or_resume(tmp_path) -> None:
    path = tmp_path / "control.sqlite3"
    store = _store(path)
    cfg = _config("crashed-active", points=4)
    run_id = "20260808-120200-crashed-active-cafe"
    store.record_run_intent(
        run_id=run_id,
        config=cfg.to_dict(),
        snapshot={
            "run_id": run_id,
            "profile_id": cfg.profile_id,
            "adapter": cfg.adapter,
            "total_points": cfg.total_points,
            "done": False,
            "principal": "operator-before-crash",
            "synthetic": True,
            "effective_config_sha256": cfg.sha256(),
        },
    )
    store.record_run_event(
        run_id=run_id,
        event_type="lifecycle",
        payload={"type": "lifecycle", "run_id": run_id, "phase": "running"},
    )

    resolved: list[str] = []
    rebuilt = RunManager(
        source_commit="0" * 40,
        store=_store(path),
        adapter_resolver=lambda adapter_id: resolved.append(adapter_id),
    )
    snapshot = rebuilt.list_runs()[0]

    assert resolved == [], "reconstruction must not resolve or restart an adapter"
    assert snapshot["done"] is True
    assert snapshot["recovered_after_restart"] is True
    assert "indeterminate" in snapshot["error"]
    assert rebuilt.cancel(run_id) is False
    assert not hasattr(rebuilt, "resume")
    assert _store(path).load_run_rows()[0]["status"] == "error"
    assert _store(path).inhibit_status() == {"latched": False}


def test_default_observer_manager_cannot_recover_active_physical_rows(tmp_path) -> None:
    path = tmp_path / "control.sqlite3"
    subject = _store(path)
    cfg = _config("active-physical-or-unknown")
    snapshot = {
        "run_id": "20260808-120250-active-owner-cafe",
        "profile_id": cfg.profile_id,
        "adapter": cfg.adapter,
        "total_points": cfg.total_points,
        "done": False,
        "principal": "physical-operator",
        "synthetic": False,
        "effective_config_sha256": cfg.sha256(),
        "control_request_sha256": "d" * 64,
        "control_plan_sha256": "e" * 64,
    }
    subject.record_run_intent(
        run_id=snapshot["run_id"], config=cfg.to_dict(), snapshot=snapshot,
    )
    before = subject.load_run_rows()

    with pytest.raises(ControlStoreConflict, match="exclusive HardwareControlPlane"):
        RunManager(source_commit="observer", store=_store(path))

    assert subject.load_run_rows() == before
    assert subject.inhibit_status() == {"latched": False}
    assert subject.verify_audit()["entries"] == 0


def test_event_store_failure_before_output_is_observable_and_fail_closed(tmp_path) -> None:
    path = tmp_path / "control.sqlite3"
    backing = _store(path)
    store = _FailingEventStore(backing, event_type="lifecycle", occurrence=1)
    manager = RunManager(source_commit="0" * 40, store=store)

    handle = manager.submit(
        _config("fail-before-output", points=4),
        now="20260808-120300",
        blocking=True,
    )

    assert handle.result is None
    assert handle.error is not None
    assert "injected event-store failure" in handle.error
    assert manager.broker.view(handle.run_id).points == []
    assert backing.run_events(str(handle.run_id)) == []
    row = backing.load_run_rows()[0]
    assert row["status"] == "error"
    assert row["snapshot"]["done"] is True
    assert "injected event-store failure" in row["snapshot"]["error"]


def test_event_store_failure_mid_output_publishes_only_the_durable_prefix(tmp_path) -> None:
    path = tmp_path / "control.sqlite3"
    backing = _store(path)
    store = _FailingEventStore(backing, event_type="point", occurrence=2)
    manager = RunManager(source_commit="0" * 40, store=store)

    handle = manager.submit(
        _config("fail-mid-output", points=5),
        now="20260808-120400",
        blocking=True,
    )

    assert handle.result is not None
    assert handle.result.terminal_state is TerminalState.FAILED
    assert handle.result.evidence.acceptance is not None
    assert handle.result.evidence.acceptance.accepted is False
    broker_points = manager.broker.view(handle.run_id).points
    durable_points = [
        event for event in backing.run_events(str(handle.run_id))
        if event["event_type"] == "point"
    ]
    assert [point.index for point in broker_points] == [0]
    assert [event["payload"]["index"] for event in durable_points] == [0]
    lifecycle = [
        event["payload"] for event in backing.run_events(str(handle.run_id))
        if event["event_type"] == "lifecycle"
    ]
    assert lifecycle[-1]["phase"] == "finalized"
    assert lifecycle[-1]["outcome"] == "failed"
    assert "injected event-store failure" in str(lifecycle[-1]["detail"])
    assert backing.load_run_rows()[0]["status"] == "failed"


def test_parallel_sim_runs_keep_complete_broker_and_durable_point_sets(tmp_path) -> None:
    path = tmp_path / "control.sqlite3"
    store = _store(path)
    manager = RunManager(source_commit="0" * 40, store=store)
    points = 12

    run_a = manager.submit(
        _config("parallel-a", points=points, point_delay_s=0.002),
        now="20260808-120500",
    )
    run_b = manager.submit(
        _config("parallel-b", points=points, point_delay_s=0.002),
        now="20260808-120501",
    )
    assert run_a.thread is not None and run_b.thread is not None
    run_a.thread.join(timeout=5.0)
    run_b.thread.join(timeout=5.0)

    assert not run_a.thread.is_alive() and not run_b.thread.is_alive()
    assert run_a.result is not None and run_b.result is not None
    assert run_a.result.terminal_state is TerminalState.COMPLETED
    assert run_b.result.terminal_state is TerminalState.COMPLETED
    for handle in (run_a, run_b):
        broker_points = manager.broker.view(handle.run_id).points
        durable_points = [
            event for event in store.run_events(str(handle.run_id))
            if event["event_type"] == "point"
        ]
        assert [point.index for point in broker_points] == list(range(points))
        assert [event["payload"]["index"] for event in durable_points] == list(range(points))
