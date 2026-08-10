"""Atomic run-admission transactions owned by :class:`RunManager`.

This module deliberately owns the state that exists only between validation and
worker activation: work-budget counters, broker reservations, run-id claims,
and the single pending-to-active transfer.  Keeping those fields behind one
lock-aware object makes it possible to reason about admission rollback without
also reading the execution and settlement lifecycle.

The controller works against narrow structural protocols so it does not import
``service.runs``.  ``RunManager`` remains the public facade and retains its
existing private wrapper methods for the hardware-control integration.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Generic, Protocol, TypeVar

from ..contracts import RunConfig, RunId
from ..core import BrokerCapacityReservation, HardwareAdmission, StreamBroker

MAX_RUN_ID_MINT_ATTEMPTS = 8


class _RetentionPolicy(Protocol):
    @property
    def max_run_handles(self) -> int: ...

    @property
    def max_active_runs(self) -> int: ...


class _WorkLimits(Protocol):
    @property
    def max_points_per_run(self) -> int: ...

    @property
    def max_total_shots_per_run(self) -> int: ...

    @property
    def max_dense_result_cells_per_run(self) -> int: ...

    @property
    def max_photon_histogram_bins_per_qubit(self) -> int: ...

    @property
    def max_photon_histogram_cells_per_run(self) -> int: ...

    @property
    def max_points_in_flight(self) -> int: ...

    @property
    def max_total_shots_in_flight(self) -> int: ...

    @property
    def max_dense_result_cells_in_flight(self) -> int: ...

    @property
    def max_photon_histogram_cells_in_flight(self) -> int: ...

    @property
    def max_adapter_ids(self) -> int: ...


class _RunHandle(Protocol):
    run_id: RunId
    config: RunConfig


class _PluginDescriptor(Protocol):
    @property
    def limits(self) -> Mapping[str, Any]: ...


class _ControlStore(Protocol):
    def load_run_row(self, run_id: str) -> dict[str, Any] | None: ...


@dataclass(slots=True)
class AdmissionReservation:
    """Resources held while one submission moves from pending to active."""

    adapter_id: str
    points: int
    total_shots: int
    dense_result_cells: int
    photon_histogram_cells: int
    broker: BrokerCapacityReservation | None = None
    run_id: str | None = None
    state: str = "pending"


THandle = TypeVar("THandle", bound=_RunHandle)


class RunAdmissionController(Generic[THandle]):
    """Own and atomically mutate all pre-worker admission state.

    ``runs`` and ``active_hardware`` are the dictionaries exposed through the
    owning ``RunManager``.  They are intentionally shared rather than copied so
    the pending-to-active transfer stays one lock-held operation.
    """

    def __init__(
        self,
        *,
        lock: threading.Lock,
        runs: dict[str, THandle],
        active_hardware: dict[str, HardwareAdmission],
        broker: StreamBroker,
        store: _ControlStore | None,
        retention: _RetentionPolicy,
        work_limits: _WorkLimits,
        work: Callable[[RunConfig], tuple[int, int, int, int]],
        validate_work_limits: Callable[[RunConfig], None],
        is_active: Callable[[THandle], bool],
        capacity_rejection: Callable[..., RuntimeError],
        plugin_descriptor_resolver: Callable[[str], _PluginDescriptor | None]
        | None,
        refresh_metrics: Callable[[], None],
    ) -> None:
        self._lock = lock
        self._runs = runs
        self._active_hardware = active_hardware
        self._broker = broker
        self._store = store
        self._retention = retention
        self._work_limits = work_limits
        self._work = work
        self._validate_work_limits = validate_work_limits
        self._is_active = is_active
        self._capacity_rejection = capacity_rejection
        self._plugin_descriptor_resolver = plugin_descriptor_resolver
        self._refresh_metrics = refresh_metrics

        self._pending_admissions = 0
        self._pending_points = 0
        self._pending_total_shots = 0
        self._pending_dense_result_cells = 0
        self._pending_photon_histogram_cells = 0
        self._pending_admissions_by_adapter: dict[str, int] = {}
        self._pending_run_ids: set[str] = set()

    @property
    def pending_run_ids(self) -> set[str]:
        """Compatibility view for focused invariant tests.

        Mutations remain internal to this controller.  The owning manager keeps
        the historical ``_pending_run_ids`` alias while callers migrate away
        from inspecting private state.
        """

        return self._pending_run_ids

    def _terminal_victim(self) -> str | None:
        return next(
            (
                run_id
                for run_id, handle in self._runs.items()
                if not self._is_active(handle)
            ),
            None,
        )

    def reserve(self, cfg: RunConfig) -> AdmissionReservation:
        """Reserve bounded work and one opaque broker view transactionally."""

        self._validate_work_limits(cfg)
        (
            requested_points,
            requested_shots,
            requested_dense_cells,
            requested_photon_histogram_cells,
        ) = self._work(cfg)
        # Descriptor resolution is an injected OCP seam and may legitimately
        # call manager status APIs.  Resolve it before taking the non-reentrant
        # admission lock; the lock-held capacity snapshot below still provides
        # the single linearization point for active + pending accounting.
        plugin_descriptor = (
            None
            if self._plugin_descriptor_resolver is None
            else self._plugin_descriptor_resolver(cfg.adapter)
        )
        plugin_concurrency = (
            None
            if plugin_descriptor is None
            else plugin_descriptor.limits.get("max_concurrent_runs")
        )
        with self._lock:
            while (
                len(self._runs) + self._pending_admissions
                >= self._retention.max_run_handles
            ):
                victim = self._terminal_victim()
                if victim is None:
                    break
                self._runs.pop(victim, None)
            active_handles = tuple(
                handle
                for handle in self._runs.values()
                if self._is_active(handle)
            )
            active = len(active_handles)
            active_points = sum(
                handle.config.total_points for handle in active_handles
            )
            active_shots = sum(
                handle.config.total_points * handle.config.shots
                for handle in active_handles
            )
            active_dense_cells = sum(
                handle.config.total_points * (1 << len(handle.config.qubits))
                for handle in active_handles
            )
            active_photon_histogram_cells = sum(
                self._work(handle.config)[3] for handle in active_handles
            )
            active_for_adapter = sum(
                handle.config.adapter == cfg.adapter for handle in active_handles
            )
            pending_for_adapter = self._pending_admissions_by_adapter.get(
                cfg.adapter, 0
            )
            if (
                plugin_concurrency is not None
                and active_for_adapter + pending_for_adapter >= plugin_concurrency
            ):
                raise self._capacity_rejection(
                    f"plugin {cfg.adapter!r} concurrent-run capacity is exhausted",
                    attributes={
                        "adapter": cfg.adapter,
                        "active_runs": active_for_adapter,
                        "pending_admissions": pending_for_adapter,
                        "max_concurrent_runs": plugin_concurrency,
                    },
                )
            if (
                active + self._pending_admissions
                >= self._retention.max_active_runs
                or len(self._runs) + self._pending_admissions
                >= self._retention.max_run_handles
                or active_points + self._pending_points + requested_points
                > self._work_limits.max_points_in_flight
                or active_shots + self._pending_total_shots + requested_shots
                > self._work_limits.max_total_shots_in_flight
                or active_dense_cells
                + self._pending_dense_result_cells
                + requested_dense_cells
                > self._work_limits.max_dense_result_cells_in_flight
                or active_photon_histogram_cells
                + self._pending_photon_histogram_cells
                + requested_photon_histogram_cells
                > self._work_limits.max_photon_histogram_cells_in_flight
            ):
                raise self._capacity_rejection(
                    "active run/work capacity is exhausted; wait for a run to settle",
                    attributes={
                        "max_active_runs": self._retention.max_active_runs,
                        "max_run_handles": self._retention.max_run_handles,
                        "max_points_in_flight": (
                            self._work_limits.max_points_in_flight
                        ),
                        "max_total_shots_in_flight": (
                            self._work_limits.max_total_shots_in_flight
                        ),
                        "max_dense_result_cells_in_flight": (
                            self._work_limits.max_dense_result_cells_in_flight
                        ),
                        "max_photon_histogram_cells_in_flight": (
                            self._work_limits.max_photon_histogram_cells_in_flight
                        ),
                    },
                )
            self._pending_admissions += 1
            self._pending_points += requested_points
            self._pending_total_shots += requested_shots
            self._pending_dense_result_cells += requested_dense_cells
            self._pending_photon_histogram_cells += (
                requested_photon_histogram_cells
            )
            self._pending_admissions_by_adapter[cfg.adapter] = (
                pending_for_adapter + 1
            )
            reservation = AdmissionReservation(
                adapter_id=cfg.adapter,
                points=requested_points,
                total_shots=requested_shots,
                dense_result_cells=requested_dense_cells,
                photon_histogram_cells=requested_photon_histogram_cells,
            )
        try:
            reservation.broker = self._broker.reserve_run_view()
        except BaseException:
            self.release(reservation)
            raise
        return reservation

    def _decrement_pending(self, reservation: AdmissionReservation) -> None:
        self._pending_admissions -= 1
        self._pending_points -= reservation.points
        self._pending_total_shots -= reservation.total_shots
        self._pending_dense_result_cells -= reservation.dense_result_cells
        self._pending_photon_histogram_cells -= (
            reservation.photon_histogram_cells
        )
        pending_for_adapter = self._pending_admissions_by_adapter.get(
            reservation.adapter_id, 0
        )
        if pending_for_adapter <= 1:
            self._pending_admissions_by_adapter.pop(reservation.adapter_id, None)
        else:
            self._pending_admissions_by_adapter[reservation.adapter_id] = (
                pending_for_adapter - 1
            )
        if min(
            self._pending_admissions,
            self._pending_points,
            self._pending_total_shots,
            self._pending_dense_result_cells,
            self._pending_photon_histogram_cells,
        ) < 0:
            raise RuntimeError("run admission counters became negative")

    def release(self, reservation: AdmissionReservation) -> None:
        """Rollback one still-pending admission and its broker reservation."""

        release_broker = False
        with self._lock:
            if reservation.state != "pending":
                return
            if reservation.run_id is not None:
                self._pending_run_ids.discard(reservation.run_id)
                reservation.run_id = None
            self._decrement_pending(reservation)
            reservation.state = "released"
            release_broker = reservation.broker is not None
        if release_broker:
            assert reservation.broker is not None
            self._broker.release_run_view(reservation.broker)
        self._refresh_metrics()

    def mint_unique_run_id(
        self,
        label: str,
        *,
        now: str,
        reservation: AdmissionReservation,
    ) -> RunId:
        """Mint and atomically claim an id before any visible side effect."""

        with self._lock:
            if reservation.state != "pending" or reservation.run_id is not None:
                raise RuntimeError(
                    "run id can only be claimed by a pending admission"
                )
        for _attempt in range(MAX_RUN_ID_MINT_ATTEMPTS):
            candidate = RunId.mint(label, now=now)
            candidate_text = str(candidate)

            # Broker and durable-store lookups have their own locks and may be
            # backed by external implementations.  Never call them while the
            # manager lock is held.  A second lock-held state/local-namespace
            # check below makes a concurrent release or local claim race-safe.
            broker_collision = self._broker.view(candidate_text) is not None
            store_collision = (
                self._store is not None
                and self._store.load_run_row(candidate_text) is not None
            )
            with self._lock:
                if (
                    reservation.state != "pending"
                    or reservation.run_id is not None
                ):
                    raise RuntimeError(
                        "run id can only be claimed by a pending admission"
                    )
                collision = (
                    broker_collision
                    or store_collision
                    or candidate_text in self._runs
                    or candidate_text in self._pending_run_ids
                )
                if collision:
                    continue
                self._pending_run_ids.add(candidate_text)
                reservation.run_id = candidate_text
                return candidate
        raise RuntimeError(
            "could not mint a unique run id after "
            f"{MAX_RUN_ID_MINT_ATTEMPTS} attempts"
        )

    def release_run_id_claim_for_retry(
        self,
        reservation: AdmissionReservation,
    ) -> None:
        """Release only the id claim while retaining aggregate work capacity."""

        with self._lock:
            if reservation.state != "pending":
                raise RuntimeError("active admission cannot retry run id minting")
            if reservation.run_id is not None:
                self._pending_run_ids.discard(reservation.run_id)
                reservation.run_id = None

    def activate(
        self,
        reservation: AdmissionReservation,
        handle: THandle,
        *,
        hardware_admission: HardwareAdmission | None,
    ) -> None:
        """Atomically transfer one reservation from pending to active."""

        run_id = str(handle.run_id)
        with self._lock:
            if reservation.state != "pending":
                raise RuntimeError("run admission reservation is no longer pending")
            if reservation.adapter_id != handle.config.adapter:
                raise RuntimeError("run admission adapter changed before activation")
            if reservation.run_id != run_id or run_id not in self._pending_run_ids:
                raise RuntimeError("run admission does not own its claimed run id")
            if run_id in self._runs:
                raise RuntimeError(f"duplicate in-memory run id {run_id!r}")
            self._runs[run_id] = handle
            self._pending_run_ids.remove(run_id)
            reservation.run_id = None
            if hardware_admission is not None:
                self._active_hardware[run_id] = hardware_admission
            self._decrement_pending(reservation)
            reservation.state = "active"

    def prune_terminal_handles(self) -> None:
        """Evict only terminal handles until the configured bound is met."""

        with self._lock:
            while len(self._runs) > self._retention.max_run_handles:
                victim = self._terminal_victim()
                if victim is None:
                    break
                self._runs.pop(victim, None)
        self._refresh_metrics()

    def capacity_snapshot(self) -> dict[str, Any]:
        """Return the run-admission portion of the public capacity document."""

        with self._lock:
            active_handles = tuple(
                handle
                for handle in self._runs.values()
                if self._is_active(handle)
            )
            active_by_adapter: dict[str, int] = {}
            for handle in active_handles:
                active_by_adapter[handle.config.adapter] = (
                    active_by_adapter.get(handle.config.adapter, 0) + 1
                )
            return {
                "active_runs": len(active_handles),
                "pending_admissions": self._pending_admissions,
                "active_runs_by_adapter": active_by_adapter,
                "pending_admissions_by_adapter": dict(
                    self._pending_admissions_by_adapter
                ),
                "retained_handles": len(self._runs),
                "active_work": {
                    "points": sum(
                        handle.config.total_points for handle in active_handles
                    ),
                    "total_shots": sum(
                        handle.config.total_points * handle.config.shots
                        for handle in active_handles
                    ),
                    "dense_result_cells": sum(
                        handle.config.total_points
                        * (1 << len(handle.config.qubits))
                        for handle in active_handles
                    ),
                    "photon_histogram_cells": sum(
                        self._work(handle.config)[3] for handle in active_handles
                    ),
                },
                "pending_work": {
                    "points": self._pending_points,
                    "total_shots": self._pending_total_shots,
                    "dense_result_cells": self._pending_dense_result_cells,
                    "photon_histogram_cells": (
                        self._pending_photon_histogram_cells
                    ),
                },
                "limits": {
                    "max_active_runs": self._retention.max_active_runs,
                    "max_run_handles": self._retention.max_run_handles,
                    "max_points_per_run": self._work_limits.max_points_per_run,
                    "max_total_shots_per_run": (
                        self._work_limits.max_total_shots_per_run
                    ),
                    "max_dense_result_cells_per_run": (
                        self._work_limits.max_dense_result_cells_per_run
                    ),
                    "max_photon_histogram_bins_per_qubit": (
                        self._work_limits.max_photon_histogram_bins_per_qubit
                    ),
                    "max_photon_histogram_cells_per_run": (
                        self._work_limits.max_photon_histogram_cells_per_run
                    ),
                    "max_points_in_flight": (
                        self._work_limits.max_points_in_flight
                    ),
                    "max_total_shots_in_flight": (
                        self._work_limits.max_total_shots_in_flight
                    ),
                    "max_dense_result_cells_in_flight": (
                        self._work_limits.max_dense_result_cells_in_flight
                    ),
                    "max_photon_histogram_cells_in_flight": (
                        self._work_limits.max_photon_histogram_cells_in_flight
                    ),
                    "max_adapter_ids": self._work_limits.max_adapter_ids,
                },
                "retention": (
                    "oldest terminal handles are evicted; active runs are never evicted"
                ),
            }
