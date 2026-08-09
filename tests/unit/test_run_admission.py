"""Focused contracts for the RunManager admission transaction boundary."""

from __future__ import annotations

import threading

import pytest

from tisl.contracts import RunConfig, RunId, ScanAxis
from tisl.service import RunManager, runs as runs_module
from tisl.service.run_admission import AdmissionReservation, RunAdmissionController
from tisl.service.runs import RunHandle


def _config(*, adapter: str = "sim") -> RunConfig:
    return RunConfig(
        profile_id="admission-test",
        adapter=adapter,
        axes=(ScanAxis("raman", "time", 0.0, 2.0, 3),),
        shots=20,
        qubits=(0, 1),
        seed=7,
        analysis="rabi",
        label="admission",
    )


def test_manager_admission_facade_preserves_capacity_document() -> None:
    manager = RunManager(source_commit="admission-test")

    reservation = manager._reserve_admission(_config())
    assert isinstance(manager._admissions, RunAdmissionController)
    assert isinstance(reservation, AdmissionReservation)
    status = manager.capacity_status()["run_manager"]
    assert status == {
        "active_runs": 0,
        "pending_admissions": 1,
        "active_runs_by_adapter": {},
        "pending_admissions_by_adapter": {"sim": 1},
        "retained_handles": 0,
        "active_work": {
            "points": 0,
            "total_shots": 0,
            "dense_result_cells": 0,
            "photon_histogram_cells": 0,
        },
        "pending_work": {
            "points": 3,
            "total_shots": 60,
            "dense_result_cells": 12,
            "photon_histogram_cells": 384,
        },
        "adapter_ids": 0,
        "adapter_resolutions_in_flight": 0,
        "limits": status["limits"],
        "retention": (
            "oldest terminal handles are evicted; active runs are never evicted"
        ),
    }

    manager._release_admission(reservation)
    status = manager.capacity_status()["run_manager"]
    assert status["pending_admissions"] == 0
    assert status["pending_work"] == {
        "points": 0,
        "total_shots": 0,
        "dense_result_cells": 0,
        "photon_histogram_cells": 0,
    }
    assert manager.broker.stats()["pending_run_views"] == 0


def test_failed_pending_to_active_transfer_keeps_reservation_releasable() -> None:
    manager = RunManager(source_commit="admission-test")
    reservation = manager._reserve_admission(_config())
    run_id = manager._mint_unique_run_id(
        "admission",
        now="20260809-120000",
        reservation=reservation,
    )
    foreign_handle = RunHandle(run_id=run_id, config=_config(adapter="other"))

    with pytest.raises(RuntimeError, match="adapter changed"):
        manager._activate_admission(
            reservation,
            foreign_handle,
            hardware_admission=None,
        )

    assert reservation.state == "pending"
    assert str(run_id) in manager._pending_run_ids
    assert manager.get(str(run_id)) is None

    manager._release_admission(reservation)
    assert manager._pending_run_ids == set()
    assert manager.capacity_status()["run_manager"]["pending_admissions"] == 0
    assert manager.broker.stats()["pending_run_views"] == 0


def test_private_admission_reservation_migration_alias_is_preserved() -> None:
    assert runs_module._AdmissionReservation is AdmissionReservation


def test_descriptor_resolver_can_reenter_manager_status_without_deadlock() -> None:
    manager: RunManager
    resolver_entered = threading.Event()

    def reentrant_descriptor(_adapter_id: str):
        resolver_entered.set()
        assert manager.capacity_status()["run_manager"]["active_runs"] == 0
        return None

    manager = RunManager(
        source_commit="admission-test",
        plugin_descriptor_resolver=reentrant_descriptor,
    )
    completed = threading.Event()
    failure: list[BaseException] = []

    def reserve_and_release() -> None:
        try:
            reservation = manager._reserve_admission(_config())
            manager._release_admission(reservation)
        except BaseException as exc:  # pragma: no cover - assertion reports it
            failure.append(exc)
        finally:
            completed.set()

    thread = threading.Thread(target=reserve_and_release, daemon=True)
    thread.start()

    assert resolver_entered.wait(timeout=1.0)
    assert completed.wait(timeout=1.0), "descriptor resolver deadlocked admission"
    thread.join(timeout=1.0)
    assert not thread.is_alive()
    assert failure == []
    assert manager.capacity_status()["run_manager"]["pending_admissions"] == 0


def test_concurrent_release_cannot_leave_an_orphan_run_id_claim(
    monkeypatch,
) -> None:
    manager = RunManager(source_commit="admission-test")
    reservation = manager._reserve_admission(_config())
    mint_entered = threading.Event()
    allow_mint = threading.Event()
    candidate = RunId("20260809-120000-release-race-" + "a" * 24)

    def blocked_mint(_cls, _label: str, *, now: str) -> RunId:
        del now
        mint_entered.set()
        assert allow_mint.wait(timeout=2.0)
        return candidate

    monkeypatch.setattr(RunId, "mint", classmethod(blocked_mint))
    failure: list[BaseException] = []

    def claim() -> None:
        try:
            manager._mint_unique_run_id(
                "release-race",
                now="20260809-120000",
                reservation=reservation,
            )
        except BaseException as exc:
            failure.append(exc)

    thread = threading.Thread(target=claim)
    thread.start()
    assert mint_entered.wait(timeout=1.0)

    manager._release_admission(reservation)
    allow_mint.set()
    thread.join(timeout=2.0)

    assert not thread.is_alive()
    assert len(failure) == 1
    assert isinstance(failure[0], RuntimeError)
    assert "pending admission" in str(failure[0])
    assert reservation.state == "released"
    assert reservation.run_id is None
    assert manager._pending_run_ids == set()
    assert manager.capacity_status()["run_manager"]["pending_admissions"] == 0
    assert manager.broker.stats()["pending_run_views"] == 0
