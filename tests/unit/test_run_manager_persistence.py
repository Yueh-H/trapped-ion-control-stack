"""RunManager integration with the durable SQLite run journal."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

from tisl.contracts import (
    LifecycleEvent,
    Outcome,
    Phase,
    RunConfig,
    RunId,
    ScanAxis,
    TerminalState,
)
from tisl.core import StreamCapacityError, StreamCapacityLimits
from tisl.public_errors import GENERIC_INTERNAL_ERROR_MESSAGE
from tisl.service import RunCapacityError, RunManager, RunRetentionPolicy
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


def _patch_run_id_sequence(monkeypatch, *run_ids: RunId) -> None:
    candidates = iter(run_ids)
    monkeypatch.setattr(
        RunId,
        "mint",
        classmethod(lambda _cls, _label, *, now: next(candidates)),
    )


def test_in_memory_run_id_collision_retries_before_broker_side_effects(
    monkeypatch,
) -> None:
    manager = RunManager(source_commit="0" * 40)
    first = manager.submit(
        _config("first", points=2),
        now="20260809-120000",
        blocking=True,
    )
    fresh = RunId("20260809-120000-fresh-" + "b" * 24)
    _patch_run_id_sequence(monkeypatch, first.run_id, fresh)

    second = manager.submit(
        _config("second", points=2),
        now="20260809-120000",
        blocking=True,
    )

    assert second.run_id == fresh
    assert {row["run_id"] for row in manager.list_runs()} == {
        str(first.run_id),
        str(fresh),
    }
    assert manager.broker.stats()["runs"] == 2
    assert manager.broker.stats()["pending_run_views"] == 0


def test_retained_broker_run_id_collision_retries_before_begin(
    monkeypatch,
) -> None:
    manager = RunManager(
        source_commit="0" * 40,
        retention=RunRetentionPolicy(max_run_handles=1, max_active_runs=1),
        stream_capacity=StreamCapacityLimits(max_run_views=2),
    )
    first = manager.submit(
        _config("broker-first", points=2),
        now="20260809-120000",
        blocking=True,
    )
    second = manager.submit(
        _config("broker-second", points=2),
        now="20260809-120001",
        blocking=True,
    )
    assert manager.get(str(second.run_id)) is not None
    retained_points = [
        point.to_event() for point in manager.broker.view(second.run_id).points
    ]
    fresh = RunId("20260809-120002-broker-fresh-" + "c" * 24)
    _patch_run_id_sequence(monkeypatch, second.run_id, fresh)

    third = manager.submit(
        _config("broker-third", points=2),
        now="20260809-120002",
        blocking=True,
    )

    assert third.run_id == fresh
    assert manager.broker.view(first.run_id) is None
    retained_second = manager.broker.view(second.run_id)
    assert retained_second is not None
    assert [point.to_event() for point in retained_second.points] == retained_points
    assert manager.broker.view(fresh) is not None
    assert manager.broker.stats()["rejected_after_commit"] == 0
    assert manager.broker.stats()["pending_run_views"] == 0


def test_broker_begin_existing_view_fails_closed_before_worker_or_intent(
    tmp_path, monkeypatch,
) -> None:
    store = _store(tmp_path / "broker-begin-collision.sqlite3")
    manager = RunManager(source_commit="0" * 40, store=store)
    original_begin = manager.broker.begin
    raced = False

    def race_begin(run_id, *, context=None, reservation=None):
        nonlocal raced
        if reservation is not None and not raced:
            raced = True
            original_begin(run_id, context=context)
            manager.broker.observe_lifecycle(
                LifecycleEvent(
                    run_id=run_id,
                    phase=Phase.FINALIZED,
                    outcome=Outcome.COMPLETED,
                    state_rev=1,
                )
            )
            assert manager.broker.current_run is None
        return original_begin(
            run_id,
            context=context,
            reservation=reservation,
        )

    monkeypatch.setattr(manager.broker, "begin", race_begin)

    with pytest.raises(RuntimeError, match="retained broker view"):
        manager.submit(
            _config("broker-race", points=2),
            now="20260809-120003",
        )

    assert raced is True
    assert manager.list_runs() == []
    assert store.load_run_rows() == []
    assert manager._pending_run_ids == set()
    status = manager.capacity_status()["run_manager"]
    assert status["active_runs"] == 0
    assert status["pending_admissions"] == 0
    assert manager.broker.stats()["runs"] == 1
    assert manager.broker.stats()["retained_points"] == 0
    assert manager.broker.stats()["pending_run_views"] == 0
    assert manager.broker.current_run is None


def test_durable_run_id_collision_retries_without_touching_existing_row(
    tmp_path, monkeypatch,
) -> None:
    store = _store(tmp_path / "durable-id-collision.sqlite3")
    manager = RunManager(source_commit="0" * 40, store=store)
    existing_cfg = _config("durable-existing", points=2)
    existing = RunId("20260809-120000-durable-existing-" + "a" * 24)
    existing_snapshot = {
        "run_id": str(existing),
        "profile_id": existing_cfg.profile_id,
        "adapter": existing_cfg.adapter,
        "total_points": existing_cfg.total_points,
        "done": False,
        "principal": "existing-owner",
        "synthetic": True,
        "effective_config_sha256": existing_cfg.sha256(),
    }
    store.record_run_intent(
        run_id=str(existing),
        config=existing_cfg.to_dict(),
        snapshot=existing_snapshot,
    )
    fresh = RunId("20260809-120000-durable-fresh-" + "b" * 24)
    _patch_run_id_sequence(monkeypatch, existing, fresh)

    handle = manager.submit(
        _config("new", points=2),
        now="20260809-120000",
        blocking=True,
    )

    assert handle.run_id == fresh
    assert store.load_run_row(str(existing)) == {
        "run_id": str(existing),
        "config": json.loads(json.dumps(existing_cfg.to_dict())),
        "snapshot": existing_snapshot,
        "status": "active",
    }
    assert store.run_events(str(existing)) == []
    assert manager.broker.stats()["runs"] == 1
    assert manager.broker.stats()["pending_run_views"] == 0


def test_durable_insert_race_rolls_back_then_retries_with_a_fresh_id(
    tmp_path, monkeypatch,
) -> None:
    store = _store(tmp_path / "durable-id-race.sqlite3")
    manager = RunManager(source_commit="0" * 40, store=store)
    collided = RunId("20260809-120000-raced-" + "a" * 24)
    fresh = RunId("20260809-120000-race-retry-" + "b" * 24)
    _patch_run_id_sequence(monkeypatch, collided, fresh)
    original = store.record_run_intent
    calls = 0

    def concurrent_insert_then_conflict(**kwargs) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            # Another controller wins the SQLite primary-key race with the
            # same immutable intent bytes after our optimistic lookup.
            original(**kwargs)
        original(**kwargs)

    monkeypatch.setattr(store, "record_run_intent", concurrent_insert_then_conflict)

    handle = manager.submit(
        _config("race", points=3),
        now="20260809-120000",
        blocking=True,
    )

    assert handle.run_id == fresh
    assert calls == 2
    assert store.load_run_row(str(collided))["status"] == "active"
    assert store.run_events(str(collided)) == []
    assert store.load_run_row(str(fresh))["status"] == "completed"
    assert manager.broker.stats()["runs"] == 1
    assert manager.broker.stats()["pending_run_views"] == 0


def test_exhausted_run_id_retries_release_all_admission_state(monkeypatch) -> None:
    manager = RunManager(source_commit="0" * 40)
    existing = manager.submit(
        _config("existing", points=2),
        now="20260809-120000",
        blocking=True,
    )
    monkeypatch.setattr(
        RunId,
        "mint",
        classmethod(lambda _cls, _label, *, now: existing.run_id),
    )

    with pytest.raises(RuntimeError, match="after 8 attempts"):
        manager.submit(_config("exhausted", points=2), now="20260809-120000")

    assert [row["run_id"] for row in manager.list_runs()] == [str(existing.run_id)]
    assert manager.broker.stats()["runs"] == 1
    assert manager.broker.stats()["pending_run_views"] == 0
    assert manager._pending_run_ids == set()
    status = manager.capacity_status()["run_manager"]
    assert status["pending_admissions"] == 0
    assert status["pending_work"] == {
        "points": 0,
        "total_shots": 0,
        "dense_result_cells": 0,
        "photon_histogram_cells": 0,
    }


def test_broker_capacity_failure_precedes_durable_intent_and_releases_admission(
    tmp_path,
) -> None:
    store = _store(tmp_path / "broker-capacity.sqlite3")
    manager = RunManager(
        source_commit="0" * 40,
        store=store,
        retention=RunRetentionPolicy(max_run_handles=2, max_active_runs=1),
        stream_capacity=StreamCapacityLimits(max_run_views=1),
    )
    manager.broker.begin(RunId("20260808-120000-external-abcd"))

    with pytest.raises(StreamCapacityError, match="capacity"):
        manager.submit(_config("broker-rejected"), now="20260808-120001")

    assert store.load_run_rows() == []
    status = manager.capacity_status()["run_manager"]
    assert status["active_runs"] == 0
    assert status["pending_admissions"] == 0
    assert status["pending_work"] == {
        "points": 0,
        "total_shots": 0,
        "dense_result_cells": 0,
        "photon_histogram_cells": 0,
    }


def test_ambiguous_intent_commit_is_reconciled_before_worker_start(
    tmp_path, monkeypatch,
) -> None:
    store = _store(tmp_path / "ambiguous-intent.sqlite3")
    manager = RunManager(source_commit="0" * 40, store=store)
    original = store.record_run_intent

    def committed_then_raised(**kwargs) -> None:
        original(**kwargs)
        raise RuntimeError("injected acknowledgement loss")

    monkeypatch.setattr(store, "record_run_intent", committed_then_raised)
    handle = manager.submit(
        _config("intent-reconciled", points=3),
        now="20260808-120002",
        blocking=True,
    )

    assert handle.result is not None
    row = store.load_run_row(str(handle.run_id))
    assert row is not None and row["status"] == "completed"
    assert manager.capacity_status()["run_manager"]["pending_admissions"] == 0


def test_rejected_durable_intent_rolls_back_empty_broker_view(
    tmp_path, monkeypatch,
) -> None:
    store = _store(tmp_path / "rejected-intent.sqlite3")
    manager = RunManager(source_commit="0" * 40, store=store)

    def reject_intent(**_kwargs) -> None:
        raise ControlStoreError("injected intent rejection")

    monkeypatch.setattr(store, "record_run_intent", reject_intent)
    with pytest.raises(ControlStoreError, match="intent rejection"):
        manager.submit(_config("intent-rejected"), now="20260808-120003")

    assert store.load_run_rows() == []
    assert manager.broker.stats()["runs"] == 0
    assert manager.broker.stats()["pending_run_views"] == 0
    assert manager.capacity_status()["run_manager"]["pending_admissions"] == 0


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
    assert handle.error == GENERIC_INTERNAL_ERROR_MESSAGE
    assert manager.broker.view(handle.run_id).points == []
    durable_events = backing.run_events(str(handle.run_id))
    assert len(durable_events) == 1
    assert durable_events[0]["event_type"] == "lifecycle"
    assert durable_events[0]["payload"]["phase"] == "finalized"
    assert durable_events[0]["payload"]["outcome"] == "failed"
    row = backing.load_run_rows()[0]
    assert row["status"] == "error"
    assert row["snapshot"]["done"] is True
    assert row["snapshot"]["error"] == GENERIC_INTERNAL_ERROR_MESSAGE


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
    public_detail = str(lifecycle[-1]["detail"])
    assert "injected event-store failure" not in public_detail
    assert "Unexpected adapter or pipeline failure" in public_detail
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


def test_terminal_and_retention_wait_for_completion_callback() -> None:
    entered = threading.Event()
    release = threading.Event()

    def completion(_handle) -> None:
        entered.set()
        release.wait(timeout=5)

    manager = RunManager(
        source_commit="0" * 40,
        retention=RunRetentionPolicy(max_run_handles=1, max_active_runs=1),
    )
    handle = manager.submit(
        _config("callback-order", points=2),
        now="20260808-120600",
        on_complete=completion,
    )
    assert entered.wait(timeout=2)
    view = manager.broker.view(handle.run_id)
    assert view is not None and view.committed is False
    subscriber = manager.broker.subscribe(handle.run_id)
    assert all(event["type"] != "terminal" for event in subscriber.drain())
    with pytest.raises(RunCapacityError):
        manager.submit(_config("too-early"), now="20260808-120601")

    release.set()
    assert handle.thread is not None
    handle.thread.join(timeout=3)
    assert any(event["type"] == "terminal" for event in subscriber.drain())
    assert handle.to_dict()["done"] is True


def test_callback_failure_has_one_contiguous_failed_terminal_history(tmp_path) -> None:
    store = _store(tmp_path / "callback-failure.sqlite3")
    manager = RunManager(source_commit="0" * 40, store=store)

    def fail_completion(_handle) -> None:
        raise RuntimeError("injected completion failure")

    handle = manager.submit(
        _config("callback-failure", points=2),
        now="20260808-120602",
        blocking=True,
        on_complete=fail_completion,
    )
    lifecycle = [
        event["payload"] for event in store.run_events(str(handle.run_id))
        if event["event_type"] == "lifecycle"
    ]
    assert [event["state_rev"] for event in lifecycle] == list(
        range(1, len(lifecycle) + 1)
    )
    assert lifecycle[-1]["phase"] == "finalized"
    assert lifecycle[-1]["outcome"] == "failed"
    assert not any(
        event["phase"] == "finalized" and event["outcome"] == "completed"
        for event in lifecycle
    )


def test_durable_run_listing_is_not_truncated_by_in_memory_retention(tmp_path) -> None:
    store = _store(tmp_path / "listing.sqlite3")
    manager = RunManager(
        source_commit="0" * 40,
        store=store,
        retention=RunRetentionPolicy(max_run_handles=2, max_active_runs=1),
    )
    handles = [
        manager.submit(
            _config(f"history-{index}", points=1),
            now=f"20260808-12070{index}",
            blocking=True,
        )
        for index in range(3)
    ]
    assert manager.capacity_status()["run_manager"]["retained_handles"] == 2
    listed = manager.list_runs()
    assert [row["run_id"] for row in listed] == [str(handle.run_id) for handle in handles]
    assert manager.get(str(handles[0].run_id)) is not None


def test_run_listing_offset_order_is_immutable_while_a_run_settles(tmp_path) -> None:
    store = _store(tmp_path / "stable-pages.sqlite3")
    manager = RunManager(source_commit="0" * 40, store=store)
    callback_entered = threading.Event()
    callback_release = threading.Event()

    def hold_completion(_handle) -> None:
        callback_entered.set()
        callback_release.wait(timeout=5)

    active = manager.submit(
        _config("page-a", points=1),
        now="20260808-130000",
        on_complete=hold_completion,
    )
    assert callback_entered.wait(timeout=2)
    others = [
        manager.submit(
            _config(f"page-{label}", points=1),
            now=f"20260808-13000{index}",
            blocking=True,
        )
        for index, label in enumerate(("b", "c", "d"), start=1)
    ]
    first_page = manager.list_runs(limit=2, offset=0)
    callback_release.set()
    assert active.thread is not None
    active.thread.join(timeout=3)
    second_page = manager.list_runs(limit=2, offset=2)
    listed_ids = [row["run_id"] for row in first_page + second_page]
    assert listed_ids == [str(active.run_id), *(str(handle.run_id) for handle in others)]
    assert len(set(listed_ids)) == 4


def test_thread_start_failure_runs_callbacks_before_durable_terminal(
    tmp_path, monkeypatch,
) -> None:
    store = _store(tmp_path / "startup-order.sqlite3")
    manager = RunManager(source_commit="0" * 40, store=store)
    observed: dict[str, Any] = {}

    def fail_start(_thread) -> None:
        raise RuntimeError("injected thread.start failure")

    def completion(handle) -> None:
        row = store.load_run_row(str(handle.run_id))
        assert row is not None
        observed["status_during_callback"] = row["status"]
        observed["events_during_callback"] = store.run_events(str(handle.run_id))
        observed["durable_flag_during_callback"] = handle.to_dict()["durable_finalized"]
        raise RuntimeError("injected callback failure")

    monkeypatch.setattr(threading.Thread, "start", fail_start)
    with pytest.raises(RuntimeError, match="thread.start failure"):
        manager.submit(
            _config("startup-order", points=1),
            now="20260808-130010",
            on_complete=completion,
        )
    assert observed == {
        "status_during_callback": "active",
        "events_during_callback": [],
        "durable_flag_during_callback": False,
    }
    final = store.load_run_rows()[0]
    assert final["status"] == "error"
    assert "completion callback failed" in final["snapshot"]["error"]


def test_thread_start_base_exception_still_terminalizes_and_releases_capacity(
    tmp_path, monkeypatch,
) -> None:
    store = _store(tmp_path / "startup-base-exception.sqlite3")
    manager = RunManager(
        source_commit="0" * 40,
        store=store,
        retention=RunRetentionPolicy(max_run_handles=1, max_active_runs=1),
    )

    def interrupt_start(_thread) -> None:
        raise KeyboardInterrupt("injected startup interrupt")

    monkeypatch.setattr(threading.Thread, "start", interrupt_start)
    with pytest.raises(KeyboardInterrupt, match="startup interrupt"):
        manager.submit(
            _config("startup-interrupt", points=1),
            now="20260808-130011",
        )

    row = store.load_run_rows()[0]
    assert row["status"] == "error"
    assert row["snapshot"]["done"] is True
    assert "KeyboardInterrupt" in row["snapshot"]["error"]
    status = manager.capacity_status()["run_manager"]
    assert status["active_runs"] == 0
    assert status["pending_admissions"] == 0
