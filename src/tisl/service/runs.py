"""執行管理：把 pipeline 接到 broker，並提供取消。

**這一層沒有業務規則。** 判定、驗收、狀態轉移全部在 core。
理由很實際：一旦服務層開始做判斷，HTTP 觸發的執行與 CLI 觸發的執行
就會有兩套行為，而兩者的差異只有在出事時才會被發現。
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .. import registry
from ..analysis import get as get_fitter
from ..contracts import (
    ApprovalToken,
    LifecycleEvent,
    Outcome,
    Phase,
    RunConfig,
    RunId,
    RunResult,
    ScanAxis,
    sha256_of,
    valid_adapter_id,
)
from ..contracts.plugin import PluginContractError, PluginDescriptor
from ..core import (
    BrokerCapacityReservation,
    ExecutionAdapter,
    HardwareAdmission,
    HardwareExecutionAdapter,
    Pipeline,
    StreamBroker,
)
from ..core import StreamCapacityLimits
from ..core.hardware import _validate_hardware_execution_authority
from ..observability import ObservationContext, ObservabilityHub

if False:  # pragma: no cover - imports for static type checkers without a cycle
    from .persistence import SqliteControlStore


AdapterResolver = Callable[[str], object]
ConfigCanonicalizer = Callable[[RunConfig], RunConfig]
PluginDescriptorResolver = Callable[[str], PluginDescriptor | None]
CompletionCallback = Callable[["RunHandle"], None]
TerminalCommitCallback = Callable[
    ["RunHandle", dict[str, Any], str, list[dict[str, Any]]], None
]

class PhysicalRunStartupError(RuntimeError):
    """A registered physical run could not start its worker thread."""

    def __init__(self, handle: "RunHandle") -> None:
        self.handle = handle
        super().__init__(handle.error or "physical run worker failed to start")


class RunCapacityError(RuntimeError):
    """The bounded in-memory run manager cannot admit another active run."""


@dataclass(frozen=True, slots=True)
class RunRetentionPolicy:
    max_run_handles: int = 256
    max_active_runs: int = 32

    def __post_init__(self) -> None:
        for name, value in (
            ("max_run_handles", self.max_run_handles),
            ("max_active_runs", self.max_active_runs),
        ):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if self.max_active_runs > self.max_run_handles:
            raise ValueError("max_active_runs cannot exceed max_run_handles")


@dataclass(frozen=True, slots=True)
class RunWorkLimits:
    """Synchronous service admission limits for execution and label cardinality."""

    max_points_per_run: int = 10_000
    max_total_shots_per_run: int = 5_000_000
    max_dense_result_cells_per_run: int = 1_000_000
    max_photon_histogram_bins_per_qubit: int = 64
    max_photon_histogram_cells_per_run: int = 1_000_000
    max_points_in_flight: int = 20_000
    max_total_shots_in_flight: int = 10_000_000
    max_dense_result_cells_in_flight: int = 2_000_000
    max_photon_histogram_cells_in_flight: int = 2_000_000
    max_adapter_ids: int = 64

    def __post_init__(self) -> None:
        for name, value in (
            ("max_points_per_run", self.max_points_per_run),
            ("max_total_shots_per_run", self.max_total_shots_per_run),
            ("max_dense_result_cells_per_run", self.max_dense_result_cells_per_run),
            (
                "max_photon_histogram_bins_per_qubit",
                self.max_photon_histogram_bins_per_qubit,
            ),
            (
                "max_photon_histogram_cells_per_run",
                self.max_photon_histogram_cells_per_run,
            ),
            ("max_points_in_flight", self.max_points_in_flight),
            ("max_total_shots_in_flight", self.max_total_shots_in_flight),
            (
                "max_dense_result_cells_in_flight",
                self.max_dense_result_cells_in_flight,
            ),
            (
                "max_photon_histogram_cells_in_flight",
                self.max_photon_histogram_cells_in_flight,
            ),
            ("max_adapter_ids", self.max_adapter_ids),
        ):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if self.max_points_in_flight < self.max_points_per_run:
            raise ValueError("max_points_in_flight cannot be below max_points_per_run")
        if self.max_total_shots_in_flight < self.max_total_shots_per_run:
            raise ValueError(
                "max_total_shots_in_flight cannot be below max_total_shots_per_run"
            )
        if (
            self.max_dense_result_cells_in_flight
            < self.max_dense_result_cells_per_run
        ):
            raise ValueError(
                "max_dense_result_cells_in_flight cannot be below "
                "max_dense_result_cells_per_run"
            )
        if self.max_photon_histogram_bins_per_qubit > 4_096:
            raise ValueError(
                "max_photon_histogram_bins_per_qubit cannot exceed the "
                "LivePoint contract limit of 4096"
            )
        if (
            self.max_photon_histogram_cells_in_flight
            < self.max_photon_histogram_cells_per_run
        ):
            raise ValueError(
                "max_photon_histogram_cells_in_flight cannot be below "
                "max_photon_histogram_cells_per_run"
            )


@dataclass(slots=True)
class _AdmissionReservation:
    adapter_id: str
    points: int
    total_shots: int
    dense_result_cells: int
    photon_histogram_cells: int
    broker: BrokerCapacityReservation | None = None
    state: str = "pending"


@dataclass(slots=True)
class _AdapterResolution:
    completed: threading.Event = field(default_factory=threading.Event)
    adapter: object | None = None
    error: BaseException | None = None


def _config_from_dict(payload: dict[str, Any]) -> RunConfig:
    """Reconstruct a durable config without importing the HTTP payload parser."""

    axes = tuple(ScanAxis(**axis) for axis in payload["axes"])
    return RunConfig(
        profile_id=payload["profile_id"],
        adapter=payload["adapter"],
        axes=axes,
        shots=payload.get("shots", 100),
        qubits=tuple(payload.get("qubits", (0,))),
        seed=payload.get("seed"),
        analysis=payload.get("analysis", "rabi"),
        label=payload.get("label", "run"),
        extras=payload.get("extras", {}),
    )


@dataclass
class RunHandle:
    run_id: RunId
    config: RunConfig
    thread: threading.Thread | None = None
    result: RunResult | None = None
    error: str | None = None
    cancel_flag: list[bool] = field(default_factory=lambda: [False])
    persisted_snapshot: dict[str, Any] | None = None
    hardware: bool = False
    principal: str = "anonymous"
    terminal_snapshot_staged: bool = False
    terminal_audit_complete: bool = False
    terminal_evidence_sha256: str | None = None
    durable_finalized: bool = False
    unsafe: bool = False
    unsafe_reason: str | None = None
    hardware_cleanup_complete: bool = False
    cleanup_warning: str | None = None
    control_request_sha256: str | None = None
    control_plan_sha256: str | None = None
    observation_context: ObservationContext | None = None
    settled: bool = False
    completion_snapshot_attempted: bool = False
    state_lock: threading.RLock = field(
        default_factory=threading.RLock, repr=False, compare=False,
    )

    def to_dict(self, *, include_staged: bool = False) -> dict[str, Any]:
        with self.state_lock:
            if self.persisted_snapshot is not None and self.result is None and self.error is None:
                payload = dict(self.persisted_snapshot)
                for durable_only_field in (
                    "principal", "synthetic", "effective_config_sha256",
                    "settlement_stage",
                ):
                    payload.pop(durable_only_field, None)
                return payload
            payload: dict[str, Any] = {
                "run_id": str(self.run_id),
                "profile_id": self.config.profile_id,
                "adapter": self.config.adapter,
                "total_points": self.config.total_points,
                "done": self.settled,
                "durable_finalized": self.durable_finalized,
                "unsafe": self.unsafe,
            }
            if self.observation_context is not None:
                payload.update(
                    request_id=self.observation_context.request_id,
                    trace_id=self.observation_context.trace_id,
                )
            if self.unsafe_reason is not None:
                payload["unsafe_reason"] = self.unsafe_reason
            if self.cleanup_warning is not None and (self.settled or include_staged):
                payload["cleanup_warning"] = self.cleanup_warning
            if self.terminal_evidence_sha256 is not None:
                payload["terminal_evidence_sha256"] = self.terminal_evidence_sha256
            if (
                self.hardware
                and self.control_request_sha256 is not None
                and self.control_plan_sha256 is not None
            ):
                payload.update(
                    control_request_sha256=self.control_request_sha256,
                    control_plan_sha256=self.control_plan_sha256,
                    terminal_snapshot_staged=self.terminal_snapshot_staged,
                    terminal_audit_complete=self.terminal_audit_complete,
                    hardware_cleanup_complete=self.hardware_cleanup_complete,
                )
            if self.result is not None and (self.settled or include_staged):
                payload.update(
                    terminal_state=self.result.terminal_state.value,
                    completed_points=self.result.completed_points,
                    is_partial=self.result.is_partial,
                    fit=self.result.fit,
                    evidence=self.result.evidence.to_dict(),
                )
            if self.error is not None and (self.settled or include_staged):
                payload["error"] = self.error
            return payload

    def durable_snapshot(self) -> dict[str, Any]:
        """Return a storage-only snapshot with exact identity and lane bindings."""

        with self.state_lock:
            return self.to_dict(include_staged=True) | {
                "principal": self.principal,
                "synthetic": not self.hardware,
                "effective_config_sha256": self.config.sha256(),
            }


class RunManager:
    """持有 broker 與所有執行。執行緒安全（用一把大鎖，規模不需要更細）。"""

    def __init__(
        self,
        *,
        clock=time.monotonic,
        source_commit: str = "unknown",
        commit_timeout_s: float = 120.0,
        adapter_resolver: AdapterResolver = registry.get,
        config_canonicalizer: ConfigCanonicalizer | None = None,
        plugin_descriptor_resolver: PluginDescriptorResolver | None = None,
        store: "SqliteControlStore | None" = None,
        wall_clock: Callable[[], float] = time.time,
        recover_incomplete: bool = True,
        retention: RunRetentionPolicy = RunRetentionPolicy(),
        work_limits: RunWorkLimits = RunWorkLimits(),
        stream_capacity: StreamCapacityLimits = StreamCapacityLimits(),
        observability: ObservabilityHub | None = None,
    ) -> None:
        if type(recover_incomplete) is not bool:
            raise TypeError("recover_incomplete must be bool")
        if stream_capacity.max_run_views < retention.max_active_runs:
            raise ValueError(
                "stream max_run_views must be at least max_active_runs"
            )
        self.broker = StreamBroker(
            clock=clock,
            commit_timeout_s=commit_timeout_s,
            capacity=stream_capacity,
            observability=observability,
        )
        self._runs: dict[str, RunHandle] = {}
        self._lock = threading.Lock()
        self._adapter_lock = threading.Lock()
        self._source_commit = source_commit
        self._adapter_resolver = adapter_resolver
        self._config_canonicalizer = (
            self._canonicalize_registered_plugin
            if config_canonicalizer is None
            else config_canonicalizer
        )
        self._plugin_descriptor_resolver = (
            self._registered_plugin_descriptor
            if plugin_descriptor_resolver is None
            else plugin_descriptor_resolver
        )
        self._store = store
        self._retention = retention
        self._work_limits = work_limits
        self._observability = observability
        self._pending_admissions = 0
        self._pending_points = 0
        self._pending_total_shots = 0
        self._pending_dense_result_cells = 0
        self._pending_photon_histogram_cells = 0
        self._pending_admissions_by_adapter: dict[str, int] = {}
        self._resolved_adapters: dict[str, object] = {}
        self._adapter_resolutions: dict[str, _AdapterResolution] = {}
        self._wall_clock = wall_clock
        self._active_hardware: dict[str, HardwareAdmission] = {}
        self._hardware_adapters: dict[str, HardwareExecutionAdapter] = {}
        self._control_recovery_pending = self._store is not None and not recover_incomplete
        if self._store is not None:
            self._store.bind_observability(observability)
        if self._store is not None and recover_incomplete:
            self._recover_persisted_runs()
        self._refresh_metrics()

    def bind_observability(self, observability: ObservabilityHub | None) -> None:
        self._observability = observability
        self.broker.bind_observability(observability)
        if self._store is not None:
            self._store.bind_observability(observability)
        self._refresh_metrics()

    @staticmethod
    def _context_from_snapshot(
        snapshot: dict[str, Any], *, run_id: str,
    ) -> ObservationContext | None:
        request_id = snapshot.get("request_id")
        trace_id = snapshot.get("trace_id")
        if type(request_id) is not str or type(trace_id) is not str:
            return None
        try:
            fresh_span_id = ObservationContext.root().span_id
            return ObservationContext(
                request_id=request_id,
                trace_id=trace_id,
                span_id=fresh_span_id,
                run_id=run_id,
            )
        except ValueError:
            return None

    def _handle_from_row(self, row: dict[str, Any]) -> RunHandle:
        config = _config_from_dict(row["config"])
        run_id = RunId(row["run_id"])
        snapshot = row["snapshot"]
        return RunHandle(
            run_id=run_id,
            config=config,
            persisted_snapshot=snapshot,
            hardware=not bool(snapshot.get("synthetic", True)),
            principal=str(snapshot.get("principal", "unknown")),
            observation_context=self._context_from_snapshot(
                snapshot, run_id=str(run_id),
            ),
        )

    def _recover_persisted_runs(self, *, controller_owned: bool = False) -> None:
        if self._store is None:
            return
        if controller_owned:
            self._store._recover_incomplete_runs_after_controller_lock()
        else:
            self._store.recover_incomplete_runs()
        recovered: dict[str, RunHandle] = {}
        for row in self._store.load_run_rows(limit=self._retention.max_run_handles):
            handle = self._handle_from_row(row)
            recovered[str(handle.run_id)] = handle
        with self._lock:
            self._runs.update(recovered)
        self._refresh_metrics()

    def _recover_after_controller_lock(self) -> None:
        """Recover durable state only after physical controller ownership exists."""

        if not self._control_recovery_pending:
            raise RuntimeError(
                "physical control recovery was not deferred until controller ownership"
            )
        self._recover_persisted_runs(controller_owned=True)
        self._control_recovery_pending = False

    def list_runs(
        self,
        *,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        with self._lock:
            retained = dict(self._runs)
        if self._store is None:
            if limit is not None and (type(limit) is not int or limit <= 0):
                raise ValueError("limit must be a positive integer")
            if type(offset) is not int or offset < 0:
                raise ValueError("offset must be a non-negative integer")
            values = list(retained.values())
            selected = values[offset:] if limit is None else values[offset:offset + limit]
            return [handle.to_dict() for handle in selected]
        rows = self._store.load_run_rows(
            limit=limit,
            offset=offset,
            newest=False,
        )
        return [
            (
                retained[row["run_id"]].to_dict()
                if row["run_id"] in retained
                else self._handle_from_row(row).to_dict()
            )
            for row in rows
        ]

    def get(self, run_id: str) -> RunHandle | None:
        with self._lock:
            retained = self._runs.get(run_id)
        if retained is not None or self._store is None:
            return retained
        row = self._store.load_run_row(run_id)
        return None if row is None else self._handle_from_row(row)

    @staticmethod
    def _is_active(handle: RunHandle) -> bool:
        with handle.state_lock:
            return handle.persisted_snapshot is None and not handle.settled

    def _work(self, cfg: RunConfig) -> tuple[int, int, int, int]:
        points = cfg.total_points
        return (
            points,
            points * cfg.shots,
            points * (1 << len(cfg.qubits)),
            (
                points
                * len(cfg.qubits)
                * self._work_limits.max_photon_histogram_bins_per_qubit
            ),
        )

    def _capacity_rejection(
        self,
        message: str,
        *,
        attributes: dict[str, Any],
    ) -> RunCapacityError:
        if self._observability is not None:
            self._observability.event(
                "run.capacity",
                component="run",
                operation="admission",
                outcome="capacity",
                severity="error",
                attributes=attributes,
            )
        return RunCapacityError(message)

    def validate_work_limits(self, cfg: RunConfig) -> None:
        """Reject an oversized run before resolver calls or worker creation."""

        points, total_shots, dense_cells, photon_histogram_cells = self._work(cfg)
        limits = self._work_limits
        if self._plugin_descriptor_resolver is not None:
            descriptor = self._plugin_descriptor_resolver(cfg.adapter)
            try:
                if descriptor is not None:
                    descriptor.validate_work(
                        points=points,
                        total_shots=total_shots,
                        qubits=len(cfg.qubits),
                        dense_result_cells=dense_cells,
                        photon_histogram_cells=photon_histogram_cells,
                    )
            except PluginContractError as exc:
                raise self._capacity_rejection(
                    str(exc),
                    attributes={
                        "adapter": cfg.adapter,
                        "plugin_limit_rejected": True,
                    },
                ) from exc
        if points > limits.max_points_per_run:
            raise self._capacity_rejection(
                "run point budget exceeds the service admission limit",
                attributes={
                    "requested_points": points,
                    "max_points_per_run": limits.max_points_per_run,
                },
            )
        if total_shots > limits.max_total_shots_per_run:
            raise self._capacity_rejection(
                "run shot-work budget exceeds the service admission limit",
                attributes={
                    "requested_total_shots": total_shots,
                    "max_total_shots_per_run": limits.max_total_shots_per_run,
                },
            )
        if dense_cells > limits.max_dense_result_cells_per_run:
            raise self._capacity_rejection(
                "run dense-result budget exceeds the service admission limit",
                attributes={
                    "requested_dense_result_cells": dense_cells,
                    "max_dense_result_cells_per_run": (
                        limits.max_dense_result_cells_per_run
                    ),
                },
            )
        if (
            photon_histogram_cells
            > limits.max_photon_histogram_cells_per_run
        ):
            raise self._capacity_rejection(
                "run photon-histogram budget exceeds the service admission limit",
                attributes={
                    "requested_photon_histogram_cells": photon_histogram_cells,
                    "max_photon_histogram_cells_per_run": (
                        limits.max_photon_histogram_cells_per_run
                    ),
                },
            )

    def validate_run_config(self, cfg: RunConfig):
        """Validate bounded work and resolve the named analyzer without effects."""

        self.validate_work_limits(cfg)
        return get_fitter(cfg.analysis)

    def canonicalize_run_config(self, cfg: RunConfig) -> RunConfig:
        """Return the exact config that will be hashed, stored, and executed."""

        if self._config_canonicalizer is None:
            return cfg
        canonical = self._config_canonicalizer(cfg)
        if not isinstance(canonical, RunConfig):
            raise TypeError("config canonicalizer must return a RunConfig")
        if canonical.adapter != cfg.adapter:
            raise ValueError("config canonicalizer cannot change adapter identity")
        return canonical

    @staticmethod
    def _registered_plugin_descriptor(adapter_id: str) -> PluginDescriptor | None:
        try:
            return registry.plugin_descriptor(adapter_id)
        except registry.UnknownPluginError:
            # The injected adapter resolver remains an intentional legacy/test
            # seam. Installed entry-point plugins are always registered and do
            # not take this path.
            return None

    @classmethod
    def _canonicalize_registered_plugin(cls, cfg: RunConfig) -> RunConfig:
        if cls._registered_plugin_descriptor(cfg.adapter) is None:
            return cfg
        return registry.canonicalize_run_config(cfg)

    def prepare_run_config(self, cfg: RunConfig):
        """Canonicalize plugin inputs and validate all work before side effects."""

        canonical = self.canonicalize_run_config(cfg)
        return canonical, self.validate_run_config(canonical)

    def plugin_identity(self, adapter_id: str) -> dict[str, Any] | None:
        """Resolve the version/hash identity used by approval and evidence."""

        descriptor = (
            None
            if self._plugin_descriptor_resolver is None
            else self._plugin_descriptor_resolver(adapter_id)
        )
        if descriptor is None:
            return None
        try:
            registered = registry.plugin_descriptor(adapter_id)
        except registry.UnknownPluginError:
            registered = None
        if descriptor is registered:
            return registry.plugin_identity(adapter_id)
        body = {
            "descriptor": descriptor.to_catalog_dict(),
            "source": {"type": "injected_descriptor"},
        }
        return {**body, "sha256": sha256_of(body)}

    def _reserve_admission(self, cfg: RunConfig) -> _AdmissionReservation:
        self.validate_work_limits(cfg)
        (
            requested_points,
            requested_shots,
            requested_dense_cells,
            requested_photon_histogram_cells,
        ) = self._work(cfg)
        with self._lock:
            while len(self._runs) + self._pending_admissions >= self._retention.max_run_handles:
                victim = next(
                    (
                        run_id
                        for run_id, handle in self._runs.items()
                        if not self._is_active(handle)
                    ),
                    None,
                )
                if victim is None:
                    break
                self._runs.pop(victim, None)
            active_handles = tuple(
                handle for handle in self._runs.values() if self._is_active(handle)
            )
            active = len(active_handles)
            active_points = sum(handle.config.total_points for handle in active_handles)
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
            if self._plugin_descriptor_resolver is not None:
                plugin_descriptor = self._plugin_descriptor_resolver(cfg.adapter)
                plugin_concurrency = (
                    None
                    if plugin_descriptor is None
                    else plugin_descriptor.limits.get("max_concurrent_runs")
                )
            else:
                plugin_concurrency = None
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
                active + self._pending_admissions >= self._retention.max_active_runs
                or len(self._runs) + self._pending_admissions >= self._retention.max_run_handles
                or active_points + self._pending_points + requested_points
                > self._work_limits.max_points_in_flight
                or active_shots + self._pending_total_shots + requested_shots
                > self._work_limits.max_total_shots_in_flight
                or (
                    active_dense_cells
                    + self._pending_dense_result_cells
                    + requested_dense_cells
                    > self._work_limits.max_dense_result_cells_in_flight
                )
                or (
                    active_photon_histogram_cells
                    + self._pending_photon_histogram_cells
                    + requested_photon_histogram_cells
                    > self._work_limits.max_photon_histogram_cells_in_flight
                )
            ):
                raise self._capacity_rejection(
                    "active run/work capacity is exhausted; wait for a run to settle",
                    attributes={
                        "max_active_runs": self._retention.max_active_runs,
                        "max_run_handles": self._retention.max_run_handles,
                        "max_points_in_flight": self._work_limits.max_points_in_flight,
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
            reservation = _AdmissionReservation(
                adapter_id=cfg.adapter,
                points=requested_points,
                total_shots=requested_shots,
                dense_result_cells=requested_dense_cells,
                photon_histogram_cells=requested_photon_histogram_cells,
            )
        try:
            reservation.broker = self.broker.reserve_run_view()
        except BaseException:
            self._release_admission(reservation)
            raise
        return reservation

    def _release_admission(self, reservation: _AdmissionReservation) -> None:
        release_broker = False
        with self._lock:
            if reservation.state != "pending":
                return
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
            reservation.state = "released"
            release_broker = reservation.broker is not None
            if min(
                self._pending_admissions,
                self._pending_points,
                self._pending_total_shots,
                self._pending_dense_result_cells,
                self._pending_photon_histogram_cells,
            ) < 0:
                raise RuntimeError("run admission counters became negative")
        if release_broker:
            assert reservation.broker is not None
            self.broker.release_run_view(reservation.broker)
        self._refresh_metrics()

    def _activate_admission(
        self,
        reservation: _AdmissionReservation,
        handle: RunHandle,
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
            if run_id in self._runs:
                raise RuntimeError(f"duplicate in-memory run id {run_id!r}")
            self._runs[run_id] = handle
            if hardware_admission is not None:
                self._active_hardware[run_id] = hardware_admission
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
            reservation.state = "active"
            if min(
                self._pending_admissions,
                self._pending_points,
                self._pending_total_shots,
                self._pending_dense_result_cells,
                self._pending_photon_histogram_cells,
            ) < 0:
                raise RuntimeError("run admission counters became negative")

    def _prune_terminal_handles(self) -> None:
        with self._lock:
            while len(self._runs) > self._retention.max_run_handles:
                victim = next(
                    (
                        run_id
                        for run_id, handle in self._runs.items()
                        if not self._is_active(handle)
                    ),
                    None,
                )
                if victim is None:
                    break
                self._runs.pop(victim, None)
        self._refresh_metrics()

    def _refresh_metrics(self) -> None:
        if self._observability is None:
            return
        with self._lock:
            handles = tuple(self._runs.values())
        with self._adapter_lock:
            adapters = frozenset(self._resolved_adapters)
        for adapter in adapters:
            active = sum(
                self._is_active(handle) and handle.config.adapter == adapter
                for handle in handles
            )
            self._observability.set_gauge(
                "tisl_runs_active", float(active), labels={"adapter": adapter},
            )
        self._observability.set_gauge("tisl_runs_retained", float(len(handles)))

    def capacity_status(self) -> dict[str, Any]:
        with self._lock:
            active_handles = tuple(
                handle for handle in self._runs.values() if self._is_active(handle)
            )
            active = len(active_handles)
            retained = len(self._runs)
            pending = self._pending_admissions
            active_points = sum(handle.config.total_points for handle in active_handles)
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
            pending_points = self._pending_points
            pending_shots = self._pending_total_shots
            pending_dense_cells = self._pending_dense_result_cells
            pending_photon_histogram_cells = (
                self._pending_photon_histogram_cells
            )
            pending_by_adapter = dict(self._pending_admissions_by_adapter)
            active_by_adapter: dict[str, int] = {}
            for handle in active_handles:
                active_by_adapter[handle.config.adapter] = (
                    active_by_adapter.get(handle.config.adapter, 0) + 1
                )
        with self._adapter_lock:
            adapter_ids = len(self._resolved_adapters)
            adapter_resolutions_in_flight = len(self._adapter_resolutions)
        return {
            "run_manager": {
                "active_runs": active,
                "pending_admissions": pending,
                "active_runs_by_adapter": active_by_adapter,
                "pending_admissions_by_adapter": pending_by_adapter,
                "retained_handles": retained,
                "active_work": {
                    "points": active_points,
                    "total_shots": active_shots,
                    "dense_result_cells": active_dense_cells,
                    "photon_histogram_cells": active_photon_histogram_cells,
                },
                "pending_work": {
                    "points": pending_points,
                    "total_shots": pending_shots,
                    "dense_result_cells": pending_dense_cells,
                    "photon_histogram_cells": pending_photon_histogram_cells,
                },
                "adapter_ids": adapter_ids,
                "adapter_resolutions_in_flight": adapter_resolutions_in_flight,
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
                    "max_points_in_flight": self._work_limits.max_points_in_flight,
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
                "retention": "oldest terminal handles are evicted; active runs are never evicted",
            },
            "stream_broker": self.broker.stats(),
            "control_store": (
                self._store.capacity_status() if self._store is not None else {
                    "enabled": False,
                }
            ),
        }

    def resolve_adapter(self, adapter_id: str):
        """Resolve through the injected registry seam without starting a run."""
        if not valid_adapter_id(adapter_id):
            raise ValueError(
                "adapter_id must be 1-128 ASCII letters, digits, '.', '_', or '-', "
                "and must start with a letter or digit"
            )
        capacity_exhausted = False
        with self._adapter_lock:
            if adapter_id in self._resolved_adapters:
                return self._resolved_adapters[adapter_id]
            resolution = self._adapter_resolutions.get(adapter_id)
            leader = resolution is None
            if leader and (
                len(self._resolved_adapters) + len(self._adapter_resolutions)
                >= self._work_limits.max_adapter_ids
            ):
                capacity_exhausted = True
            elif leader:
                resolution = _AdapterResolution()
                self._adapter_resolutions[adapter_id] = resolution
        if capacity_exhausted:
            raise self._capacity_rejection(
                "adapter identifier capacity is exhausted",
                attributes={"max_adapter_ids": self._work_limits.max_adapter_ids},
            )
        assert resolution is not None
        if not leader:
            # The resolver is an injected OCP seam.  Never wait for it while
            # holding the registry lock: it may legitimately call status APIs.
            resolution.completed.wait()
            if resolution.error is not None:
                raise resolution.error
            return resolution.adapter
        try:
            adapter = self._adapter_resolver(adapter_id)
            if not isinstance(adapter, ExecutionAdapter):
                raise TypeError(
                    f"adapter resolver returned an invalid object for {adapter_id!r}"
                )
        except BaseException as exc:
            with self._adapter_lock:
                resolution.error = exc
                self._adapter_resolutions.pop(adapter_id, None)
                resolution.completed.set()
            raise
        with self._adapter_lock:
            resolution.adapter = adapter
            self._resolved_adapters[adapter_id] = adapter
            if isinstance(adapter, HardwareExecutionAdapter):
                self._hardware_adapters[adapter_id] = adapter
            self._adapter_resolutions.pop(adapter_id, None)
            resolution.completed.set()
        self._refresh_metrics()
        return adapter

    def submit(
        self,
        cfg: RunConfig,
        *,
        now: str,
        blocking: bool = False,
        approval: ApprovalToken | None = None,
        approval_plan_sha256: str | None = None,
        principal: str = "anonymous",
        on_complete: CompletionCallback | None = None,
    ) -> RunHandle:
        cfg = self.canonicalize_run_config(cfg)
        # Resource/schema admission must reject oversized or malformed work
        # before even an injected legacy resolver can construct an adapter.
        self.validate_work_limits(cfg)
        reservation = self._reserve_admission(cfg)
        try:
            # Registered plugins expose capability without constructing the
            # adapter. The unregistered resolver branch exists only for the
            # explicit legacy/test injection seam. Admission is already held,
            # so an in-flight rejection also precedes that resolver.
            descriptor = (
                None
                if self._plugin_descriptor_resolver is None
                else self._plugin_descriptor_resolver(cfg.adapter)
            )
            adapter = None
            capability = None if descriptor is None else descriptor.capability
            if capability is None:
                adapter = self.resolve_adapter(cfg.adapter)
                capability = adapter.capability
            if not capability.synthetic or capability.requires_human_approval:
                raise RuntimeError(
                    "public RunManager.submit: approval-gated or non-synthetic "
                    "adapters cannot use POST /runs; use /hardware/runs/prepare "
                    "then /hardware/runs/start"
                )
            analyzer = self.validate_run_config(cfg)
            if adapter is None:
                adapter = self.resolve_adapter(cfg.adapter)
            if (
                not adapter.capability.synthetic
                or adapter.capability.requires_human_approval
            ):
                raise RuntimeError(
                    "public RunManager.submit: approval-gated or non-synthetic "
                    "adapters cannot use POST /runs; use /hardware/runs/prepare "
                    "then /hardware/runs/start"
                )
            return self._submit(
                cfg,
                adapter=adapter,
                now=now,
                blocking=blocking,
                approval=approval,
                approval_plan_sha256=approval_plan_sha256,
                principal=principal,
                on_complete=on_complete,
                reservation=reservation,
                analyzer=analyzer,
            )
        finally:
            self._release_admission(reservation)

    def _submit_authorized_hardware(
        self,
        cfg: RunConfig,
        *,
        now: str,
        authority: object,
        admission: HardwareAdmission,
        reservation: _AdmissionReservation,
        analyzer,
        principal: str,
        control_request_sha256: str,
        control_plan_sha256: str,
        on_complete: CompletionCallback,
        on_terminal_committed: TerminalCommitCallback,
        on_settlement_persist_failure: Callable[[RunHandle, str], None],
        on_settled: CompletionCallback,
        on_hardware_unsafe: Callable[[str], None],
        launch_gate: threading.Event,
    ) -> RunHandle:
        """Internal control-plane entry point; never accepts a public token."""

        adapter = admission.adapter
        if adapter.capability.synthetic:
            raise RuntimeError("hardware authority cannot be used for a synthetic adapter")
        if not isinstance(adapter, HardwareExecutionAdapter):
            raise RuntimeError("non-synthetic adapter does not implement hardware controls")
        validated_admission = _validate_hardware_execution_authority(
            authority, adapter=adapter, cfg=cfg,
        )
        if validated_admission != admission:
            raise RuntimeError("hardware admission changed before execution registration")
        for name, digest in (
            ("control_request_sha256", control_request_sha256),
            ("control_plan_sha256", control_plan_sha256),
        ):
            if (
                type(digest) is not str
                or len(digest) != 64
                or any(character not in "0123456789abcdef" for character in digest)
            ):
                raise RuntimeError(f"{name} must be a lowercase SHA-256 digest")
        return self._submit(
            cfg,
            adapter=adapter,
            now=now,
            blocking=False,
            principal=principal,
            control_request_sha256=control_request_sha256,
            control_plan_sha256=control_plan_sha256,
            on_complete=on_complete,
            on_terminal_committed=on_terminal_committed,
            on_settlement_persist_failure=on_settlement_persist_failure,
            on_settled=on_settled,
            hardware_authority=authority,
            hardware_admission=admission,
            on_hardware_unsafe=on_hardware_unsafe,
            launch_gate=launch_gate,
            reservation=reservation,
            analyzer=analyzer,
        )

    def _submit(
        self,
        cfg: RunConfig,
        *,
        adapter,
        now: str,
        blocking: bool,
        approval: ApprovalToken | None = None,
        approval_plan_sha256: str | None = None,
        principal: str = "anonymous",
        on_complete: CompletionCallback | None = None,
        on_terminal_committed: TerminalCommitCallback | None = None,
        on_settlement_persist_failure: Callable[[RunHandle, str], None] | None = None,
        on_settled: CompletionCallback | None = None,
        hardware_authority: object | None = None,
        hardware_admission: HardwareAdmission | None = None,
        on_hardware_unsafe: Callable[[str], None] | None = None,
        launch_gate: threading.Event | None = None,
        control_request_sha256: str | None = None,
        control_plan_sha256: str | None = None,
        reservation: _AdmissionReservation,
        analyzer,
    ) -> RunHandle:
        # Resolve every named extension before minting an id, publishing to the
        # broker, or inserting a handle.  A malformed adapter/analyzer request
        # must be a side-effect-free admission failure.
        run_id = RunId.mint(cfg.label, now=now)
        is_hardware = hardware_admission is not None
        if is_hardware != (
            control_request_sha256 is not None and control_plan_sha256 is not None
        ):
            raise RuntimeError(
                "physical runs require exact control request and plan provenance"
            )
        observation_context: ObservationContext | None = None
        if self._observability is not None:
            observation_context = (
                self._observability.current_context()
                or self._observability.root_context()
            ).bind_run(str(run_id))
        handle = RunHandle(
            run_id=run_id,
            config=cfg,
            hardware=is_hardware,
            principal=principal,
            control_request_sha256=control_request_sha256,
            control_plan_sha256=control_plan_sha256,
            observation_context=observation_context,
        )
        pending_terminal_events: list[LifecycleEvent] = []

        if self._store is not None:
            self._store.validate_run_capacity(total_points=cfg.total_points)

        def persist_event(kind: str, payload: dict[str, Any]) -> None:
            if self._store is not None:
                self._store.record_run_event(
                    run_id=str(run_id), event_type=kind, payload=payload,
                )

        def publish_lifecycle(event: LifecycleEvent) -> None:
            # Pipeline finalizes its lifecycle before it builds evidence.  Delay
            # the one true terminal in both SQLite and SSE until mandatory
            # completion callbacks have made their final safe/unsafe decision.
            if event.is_terminal or event.outcome is not Outcome.PENDING:
                pending_terminal_events.append(event)
            else:
                persist_event("lifecycle", event.to_event())
                self.broker.observe_lifecycle(event)

        def publish_point(point) -> None:
            persist_event("point", point.to_event())
            self.broker.observe_point(point)
            if self._observability is not None:
                self._observability.increment(
                    "tisl_livepoints_total", labels={"adapter": cfg.adapter},
                )

        def publish_control(kind: str, payload: dict[str, Any]) -> None:
            try:
                persist_event(kind, payload)
            except Exception as exc:
                if is_hardware and kind == "hardware_safe_state":
                    reason = (
                        "durable hardware safe-state event persistence failed "
                        f"({type(exc).__name__})"
                    )
                    try:
                        record_hardware_unsafe(reason)
                    except Exception as latch_exc:  # noqa: BLE001 - original journal failure wins
                        with handle.state_lock:
                            handle.unsafe_reason = (
                                f"{reason}; unsafe latch callback failed "
                                f"({type(latch_exc).__name__})"
                            )
                    raise RuntimeError(
                        "durable hardware safe-state event persistence failed"
                    ) from exc
                raise
            if self._observability is not None and kind == "hardware_safe_state":
                safe = bool(
                    payload.get("inhibited") is True
                    and payload.get("safe_state_confirmed") is True
                )
                self._observability.event(
                    "hardware.safe_state",
                    component="hardware",
                    operation="safe_state",
                    outcome="ok" if safe else "unsafe",
                    severity="info" if safe else "error",
                    context=observation_context,
                    attributes={
                        "adapter": cfg.adapter,
                        "device_id": payload.get("device_id"),
                    },
                )

        def record_hardware_unsafe(reason: str) -> None:
            # Pipeline discovers some unsafe outcomes (for example an
            # unconfirmed safe-state report) before returning its failed
            # RunResult.  Synchronize that fact onto the handle before the
            # control-plane latch callback so settlement can never release the
            # per-run lease merely because no Python exception escaped.
            with handle.state_lock:
                handle.unsafe = True
                handle.unsafe_reason = reason
                handle.hardware_cleanup_complete = False
            if on_hardware_unsafe is None:
                raise RuntimeError("hardware unsafe-state latch callback is missing")
            on_hardware_unsafe(reason)

        plugin_identity = self.plugin_identity(cfg.adapter) or {}
        plugin_descriptor = plugin_identity.get("descriptor", {})
        if not isinstance(plugin_descriptor, dict):
            raise RuntimeError("plugin identity descriptor must be an object")
        pipeline = Pipeline(
            adapter,
            now=lambda: now,
            analyzer=analyzer,
            analysis_version="1.0.0",
            source_commit=self._source_commit,
            adapter_implementation=plugin_descriptor.get(
                "implementation_version"
            ),
            adapter_identity_sha256=plugin_identity.get("sha256"),
            capabilities=(hardware_admission.capabilities if is_hardware else None),
            on_point=publish_point,
            on_event=publish_lifecycle,
            on_control=publish_control,
            cancel=lambda: handle.cancel_flag[0],
            approval_token=approval,
            approval_plan_sha256=approval_plan_sha256,
            now_s=self._wall_clock,
            hardware_authority=hardware_authority,
            on_hardware_unsafe=(record_hardware_unsafe if is_hardware else None),
            observability=self._observability,
            observation_context=observation_context,
            max_count_bins_per_point=1 << len(cfg.qubits),
            max_photon_histogram_bins_per_qubit=(
                self._work_limits.max_photon_histogram_bins_per_qubit
            ),
        )
        if is_hardware and hardware_admission is None:
            raise RuntimeError("hardware run is missing its exact admission")

        # Reserve a broker view before the durable intent.  ``begin`` is
        # internally rollback-safe, and its returned token lets a rejected
        # SQLite intent remove the still-empty view.  Consequently no failure
        # before worker registration can leave an invisible active DB row.
        if reservation.broker is None:
            raise RuntimeError("run admission is missing its broker reservation")
        broker_reservation = reservation.broker
        broker_token = self.broker.begin(
            run_id,
            context=observation_context,
            reservation=broker_reservation,
        )
        # The broker has consumed its opaque reservation.  Clearing the manager
        # reference prevents later admission cleanup from treating a consumed
        # token as a still-pending reservation.
        reservation.broker = None
        if self._store is not None:
            intent_config = cfg.to_dict()
            normalized_intent_config = json.loads(json.dumps(intent_config))
            intent_snapshot = handle.durable_snapshot()
            try:
                if self._observability is not None and observation_context is not None:
                    with self._observability.activate(observation_context):
                        self._store.record_run_intent(
                            run_id=str(run_id),
                            config=intent_config,
                            snapshot=intent_snapshot,
                        )
                else:
                    self._store.record_run_intent(
                        run_id=str(run_id),
                        config=intent_config,
                        snapshot=intent_snapshot,
                    )
            except Exception as intent_exc:
                # A store wrapper or SQLite commit acknowledgement may fail
                # after the exact row became durable.  Continue only when the
                # immutable intent reconciles byte-for-byte at the API level.
                try:
                    durable = self._store.load_run_row(str(run_id))
                except Exception:
                    durable = None
                reconciled = durable == {
                    "run_id": str(run_id),
                    "config": normalized_intent_config,
                    "snapshot": intent_snapshot,
                    "status": "active",
                }
                if not reconciled:
                    try:
                        self.broker.rollback_begin(broker_token)
                    except Exception as rollback_exc:
                        raise RuntimeError(
                            "run intent failed and broker admission rollback failed"
                        ) from rollback_exc
                    raise intent_exc
                if self._observability is not None:
                    self._observability.event(
                        "persistence.run.intent_reconciled",
                        component="persistence",
                        operation="run.intent.reconcile",
                        outcome="degraded",
                        severity="warning",
                        context=observation_context,
                        attributes={"error_type": type(intent_exc).__name__},
                    )

        # This lock-held transfer is the only pending→active transition.  A
        # capacity snapshot can never count the same run in both categories.
        self._activate_admission(
            reservation,
            handle,
            hardware_admission=hardware_admission,
        )
        self._refresh_metrics()

        def _target_body() -> None:
            started_s = time.monotonic()
            try:
                if launch_gate is not None:
                    launch_gate.wait()
                result = pipeline.run(cfg, run_id=run_id)
                with handle.state_lock:
                    handle.result = result
            except BaseException as exc:  # noqa: BLE001
                with handle.state_lock:
                    handle.error = f"{type(exc).__name__}: {exc}"
            finally:
                # A terminal result has three distinct visibility gates:
                #
                # 1. persist the result snapshot;
                # 2. run mandatory completion policy (hardware audit/lease);
                # 3. publish exactly one lifecycle terminal to SSE.
                #
                # Public ``done`` remains false through gates 1 and 2 because it
                # is derived from ``handle.settled`` rather than from the staged
                # result.  This lets hardware keep its lease until the durable
                # result and terminal audit both exist without exposing a run as
                # complete too early.
                def latch_unsafe_completion(reason: str) -> None:
                    if not is_hardware:
                        return
                    with handle.state_lock:
                        handle.result = None
                        handle.unsafe = True
                        handle.unsafe_reason = reason
                    if on_hardware_unsafe is None:
                        return
                    try:
                        on_hardware_unsafe(reason)
                    except Exception as unsafe_exc:  # noqa: BLE001
                        with handle.state_lock:
                            suffix = (
                                "unsafe callback failed: "
                                f"{type(unsafe_exc).__name__}: {unsafe_exc}"
                            )
                            handle.error = (
                                f"{handle.error}; {suffix}" if handle.error else suffix
                            )
                            handle.unsafe_reason = handle.error

                with handle.state_lock:
                    unexpected_pipeline_error = handle.error
                if unexpected_pipeline_error is not None:
                    latch_unsafe_completion(unexpected_pipeline_error)

                # Stage the terminal result as an *active* durable row.  It is
                # intentionally not a final run yet: mandatory policy, terminal
                # lifecycle, final audit, and the final snapshot still follow.
                # A crash at any point before that last snapshot is therefore
                # recovered as indeterminate physical work, never as success.
                if self._store is not None:
                    with handle.state_lock:
                        staged_snapshot = handle.durable_snapshot()
                        for terminal_field in (
                            "terminal_state",
                            "completed_points",
                            "is_partial",
                            "fit",
                            "evidence",
                            "error",
                        ):
                            staged_snapshot.pop(terminal_field, None)
                        staged_snapshot["durable_finalized"] = False
                        staged_snapshot["done"] = False
                        staged_snapshot["terminal_snapshot_staged"] = True
                        staged_snapshot["terminal_audit_complete"] = False
                        staged_snapshot["settlement_stage"] = "terminal_result_staged"
                    try:
                        self._store.record_run_snapshot(
                            run_id=str(run_id),
                            snapshot=staged_snapshot,
                            status="active",
                        )
                        with handle.state_lock:
                            handle.terminal_snapshot_staged = True
                            handle.durable_finalized = False
                    except Exception as exc:  # noqa: BLE001
                        with handle.state_lock:
                            handle.terminal_snapshot_staged = False
                            handle.durable_finalized = False
                            handle.result = None
                            handle.error = (
                                "durable terminal staging failed: "
                                f"{type(exc).__name__}: {exc}"
                            )
                            snapshot_error = handle.error
                        latch_unsafe_completion(snapshot_error)

                if on_complete is not None:
                    try:
                        on_complete(handle)
                    except Exception as exc:  # noqa: BLE001 - callback must not kill worker
                        with handle.state_lock:
                            handle.result = None
                            handle.error = (
                                f"completion callback failed: {type(exc).__name__}: {exc}"
                            )
                            handle.durable_finalized = False
                            if is_hardware:
                                handle.unsafe = True
                                handle.unsafe_reason = handle.error
                            callback_error = handle.error
                        latch_unsafe_completion(callback_error)
                with handle.state_lock:
                    failed = (
                        handle.error is not None
                        or handle.result is None
                        or handle.unsafe
                    )
                    final_error = handle.error

                # Persist the pipeline terminal only after mandatory completion
                # policy.  Track the successfully durable prefix so a transient
                # second write cannot create duplicate state revisions when the
                # remaining suffix is converted to failure.
                durable_terminal_prefix: list[LifecycleEvent] = []
                durable_lifecycle_complete = self._store is None
                if not failed and self._store is not None:
                    if is_hardware:
                        # Physical terminal lifecycle joins the final audit and
                        # snapshot in one transaction below. Until that commit,
                        # these are candidates only and restart recovery remains
                        # indeterminate.
                        durable_terminal_prefix = list(pending_terminal_events)
                        durable_lifecycle_complete = bool(
                            durable_terminal_prefix
                            and durable_terminal_prefix[-1].is_terminal
                            and len(durable_terminal_prefix) == len(pending_terminal_events)
                        )
                    else:
                        try:
                            for event in pending_terminal_events:
                                persist_event("lifecycle", event.to_event())
                                durable_terminal_prefix.append(event)
                        except Exception as exc:  # noqa: BLE001
                            with handle.state_lock:
                                handle.durable_finalized = False
                                handle.result = None
                                handle.error = (
                                    "durable terminal lifecycle failed: "
                                    f"{type(exc).__name__}: {exc}"
                                )
                                final_error = handle.error
                                failed = True
                        else:
                            durable_lifecycle_complete = bool(
                                durable_terminal_prefix
                                and durable_terminal_prefix[-1].is_terminal
                                and len(durable_terminal_prefix)
                                == len(pending_terminal_events)
                            )

                view = self.broker.view(run_id)
                terminal_events: list[LifecycleEvent]
                if failed and view is not None and not view.committed:
                    base_detail = {
                        "error": final_error or "run settled without a safe result",
                        "durable_lifecycle_complete": False,
                    }
                    remaining_terminal_events = pending_terminal_events[
                        len(durable_terminal_prefix):
                    ]
                    if remaining_terminal_events:
                        failed_events = [
                            LifecycleEvent(
                                run_id=run_id,
                                phase=event.phase,
                                outcome=Outcome.FAILED,
                                state_rev=event.state_rev,
                                detail={
                                    **base_detail,
                                    "superseded_outcome": event.outcome.value,
                                },
                            )
                            for event in remaining_terminal_events
                        ]
                    else:
                        failed_events = [LifecycleEvent(
                            run_id=run_id,
                            phase=Phase.FINALIZED,
                            outcome=Outcome.FAILED,
                            state_rev=(
                                durable_terminal_prefix[-1].state_rev + 1
                                if durable_terminal_prefix
                                else view.last_state_rev + 1
                            ),
                            detail=base_detail,
                        )]
                    if not failed_events[-1].is_terminal:
                        failed_events.append(LifecycleEvent(
                            run_id=run_id,
                            phase=Phase.FINALIZED,
                            outcome=Outcome.FAILED,
                            state_rev=failed_events[-1].state_rev + 1,
                            detail=base_detail,
                        ))
                    if self._store is not None:
                        if is_hardware:
                            durable_lifecycle_complete = bool(
                                failed_events and failed_events[-1].is_terminal
                            )
                        else:
                            try:
                                for failed_event in failed_events:
                                    persist_event("lifecycle", failed_event.to_event())
                            except Exception as exc:  # noqa: BLE001
                                with handle.state_lock:
                                    suffix = (
                                        "durable failure lifecycle failed: "
                                        f"{type(exc).__name__}: {exc}"
                                    )
                                    handle.error = (
                                        f"{handle.error}; {suffix}"
                                        if handle.error else suffix
                                    )
                                    handle.durable_finalized = False
                            else:
                                durable_lifecycle_complete = bool(
                                    failed_events and failed_events[-1].is_terminal
                                )
                    terminal_events = [*durable_terminal_prefix, *failed_events]
                elif view is not None and not view.committed:
                    terminal_events = (
                        durable_terminal_prefix
                        if self._store is not None
                        else list(pending_terminal_events)
                    )
                    if not terminal_events:
                        # A custom pipeline must still end every live stream.
                        with handle.state_lock:
                            handle.error = "pipeline settled without a terminal event"
                        terminal_events = [LifecycleEvent(
                            run_id=run_id,
                            phase=Phase.FINALIZED,
                            outcome=Outcome.FAILED,
                            state_rev=view.last_state_rev + 1,
                            detail={
                                "error": "pipeline settled without a terminal event",
                                "durable_lifecycle_complete": False,
                            },
                        )]
                        if is_hardware:
                            with handle.state_lock:
                                handle.result = None
                                handle.unsafe = True
                                handle.unsafe_reason = handle.error
                            failed = True
                            durable_lifecycle_complete = True
                else:
                    terminal_events = []

                def report_settlement_persist_failure(reason: str) -> None:
                    if on_settlement_persist_failure is not None:
                        try:
                            on_settlement_persist_failure(handle, reason)
                        except Exception:  # noqa: BLE001 - reporting must not kill worker
                            pass
                    if self._observability is not None:
                        self._observability.event(
                            "run.settlement_metadata",
                            component="persistence",
                            operation="run.settlement_metadata",
                            outcome="error",
                            severity="error" if is_hardware else "warning",
                            context=observation_context,
                            attributes={"reason": reason},
                        )

                # This is the only transition of the durable run row from
                # active/staged to a terminal status. For physical work the
                # callback commits the final audit and snapshot in one SQLite
                # transaction. A crash can therefore expose neither half or
                # both halves, never a completed claim without its audit.
                finalization_ready = durable_lifecycle_complete
                if self._store is not None and finalization_ready:
                    with handle.state_lock:
                        final_snapshot = handle.durable_snapshot()
                        final_snapshot["done"] = True
                        final_snapshot["durable_finalized"] = True
                        final_snapshot["settlement_stage"] = "terminal_committed"
                        if is_hardware:
                            final_snapshot["terminal_snapshot_staged"] = (
                                handle.terminal_snapshot_staged
                            )
                            final_snapshot["terminal_audit_complete"] = True
                        final_status = (
                            "error"
                            if handle.error is not None
                            or handle.result is None
                            or handle.unsafe
                            else handle.result.terminal_state.value
                        )
                    try:
                        if is_hardware:
                            if on_terminal_committed is None:
                                raise RuntimeError(
                                    "physical terminal commit callback is missing"
                                )
                            on_terminal_committed(
                                handle,
                                final_snapshot,
                                final_status,
                                [event.to_event() for event in terminal_events],
                            )
                        else:
                            self._store.record_run_snapshot(
                                run_id=str(run_id),
                                snapshot=final_snapshot,
                                status=final_status,
                            )
                    except Exception as exc:  # noqa: BLE001
                        warning = (
                            "atomic terminal settlement persistence failed "
                            f"({type(exc).__name__})"
                        )
                        with handle.state_lock:
                            handle.durable_finalized = False
                            if is_hardware:
                                handle.result = None
                                handle.error = warning
                                handle.unsafe = True
                                handle.unsafe_reason = warning
                            handle.cleanup_warning = warning
                            handle.hardware_cleanup_complete = False
                        report_settlement_persist_failure(warning)
                        if is_hardware:
                            failed = True
                            failure_event = LifecycleEvent(
                                run_id=run_id,
                                phase=Phase.FINALIZED,
                                outcome=Outcome.FAILED,
                                state_rev=(
                                    terminal_events[-1].state_rev
                                    if terminal_events
                                    else (view.last_state_rev + 1 if view else 1)
                                ),
                                detail={
                                    "error": warning,
                                    "durable_lifecycle_complete": False,
                                    "settlement_indeterminate": True,
                                },
                            )
                            try:
                                persist_event("lifecycle", failure_event.to_event())
                            except Exception as event_exc:  # noqa: BLE001
                                with handle.state_lock:
                                    handle.cleanup_warning = (
                                        f"{warning}; failed settlement lifecycle could "
                                        f"not be persisted ({type(event_exc).__name__})"
                                    )
                            terminal_events = [failure_event]
                    else:
                        with handle.state_lock:
                            handle.durable_finalized = True
                            if is_hardware:
                                handle.terminal_audit_complete = True
                elif self._store is None and finalization_ready:
                    with handle.state_lock:
                        handle.durable_finalized = True

                # Physical lease release is strictly downstream of lifecycle,
                # final audit, and final snapshot durability. The callback is
                # non-throwing by contract; defensive exceptions become a
                # retained-ownership warning, never a terminal rewrite.
                with handle.state_lock:
                    release_ready = (
                        handle.durable_finalized
                        and (not is_hardware or handle.terminal_audit_complete)
                    )
                if on_settled is not None and not failed and release_ready:
                    try:
                        on_settled(handle)
                    except Exception as exc:  # noqa: BLE001
                        warning = (
                            "post-terminal cleanup reported an error "
                            f"({type(exc).__name__}); manual recovery is required"
                        )
                        with handle.state_lock:
                            handle.cleanup_warning = warning
                            handle.hardware_cleanup_complete = False
                        report_settlement_persist_failure(warning)

                # Persist post-release cleanup state independently. Snapshot is
                # attempted first so a warning-event failure cannot erase the
                # warning from restart-visible run state.
                if self._store is not None:
                    with handle.state_lock:
                        durable_now = handle.durable_finalized
                        enrichment_snapshot = handle.durable_snapshot()
                        enrichment_snapshot["done"] = True
                        enrichment_snapshot["durable_finalized"] = durable_now
                        enrichment_snapshot["settlement_stage"] = (
                            "cleanup_recorded" if durable_now else "terminal_staged"
                        )
                        enrichment_status = (
                            "error"
                            if handle.error is not None
                            or handle.result is None
                            or handle.unsafe
                            else handle.result.terminal_state.value
                        )
                        settlement_warning = handle.cleanup_warning
                    if durable_now:
                        try:
                            self._store.record_run_snapshot(
                                run_id=str(run_id),
                                snapshot=enrichment_snapshot,
                                status=enrichment_status,
                            )
                        except Exception as exc:  # noqa: BLE001
                            report_settlement_persist_failure(
                                "post-release settlement snapshot persistence failed "
                                f"({type(exc).__name__})"
                            )
                        if settlement_warning is not None:
                            try:
                                persist_event("settlement_warning", {
                                    "type": "settlement_warning",
                                    "run_id": str(run_id),
                                    "warning": settlement_warning,
                                })
                            except Exception as exc:  # noqa: BLE001
                                report_settlement_persist_failure(
                                    "settlement warning journal persistence failed "
                                    f"({type(exc).__name__})"
                                )
                if is_hardware:
                    with handle.state_lock:
                        handle.hardware_cleanup_complete = (
                            handle.hardware_cleanup_complete
                            and not handle.unsafe
                        )

                # Flip the public state before terminal fan-out.  A subscriber
                # that receives terminal can now immediately GET done=true.
                with handle.state_lock:
                    handle.settled = True
                for terminal_event in terminal_events:
                    self.broker.observe_lifecycle(terminal_event)
                # Keep physical ownership visible through the public settled
                # flip and terminal fan-out.  HardwareControlPlane.close() must
                # not hand canonical ownership to another process while this
                # worker can still write settlement metadata or SSE state.
                with self._lock:
                    self._active_hardware.pop(str(run_id), None)
                if self._observability is not None:
                    with handle.state_lock:
                        outcome = (
                            "error"
                            if handle.error is not None or handle.result is None
                            else handle.result.terminal_state.value
                        )
                    self._observability.event(
                        "run.execute",
                        component="run",
                        operation="execute",
                        outcome=outcome,
                        severity="error" if outcome in {"error", "failed"} else "info",
                        context=observation_context,
                        duration_s=max(0.0, time.monotonic() - started_s),
                        attributes={"adapter": cfg.adapter, "synthetic": not is_hardware},
                    )
                self._prune_terminal_handles()

        def target() -> None:
            if self._observability is not None and observation_context is not None:
                with self._observability.activate(observation_context):
                    _target_body()
            else:
                _target_body()

        if blocking:
            target()
        else:
            handle.thread = threading.Thread(target=target, name=f"run-{run_id}", daemon=True)
            try:
                handle.thread.start()
            except BaseException as exc:  # physical registration must always settle
                handle.thread = None
                with handle.state_lock:
                    handle.error = (
                        f"physical worker startup failed: {type(exc).__name__}: {exc}"
                    )
                    handle.unsafe = is_hardware
                    handle.unsafe_reason = handle.error if is_hardware else None
                view = self.broker.view(run_id)
                terminal_rev = (view.last_state_rev + 1) if view is not None else 1
                durable_terminal_recorded = False
                with handle.state_lock:
                    startup_error = handle.error or "physical worker startup failed"
                if is_hardware and on_hardware_unsafe is not None:
                    try:
                        with handle.state_lock:
                            unsafe_error = handle.error or startup_error
                        on_hardware_unsafe(unsafe_error)
                    except Exception as unsafe_exc:  # noqa: BLE001
                        with handle.state_lock:
                            handle.error = (handle.error or startup_error) + (
                                "; unsafe callback failed: "
                                f"{type(unsafe_exc).__name__}: {unsafe_exc}"
                            )
                # Thread creation failed after durable intent admission. Stage
                # the same storage-only marker used by the normal worker before
                # invoking mandatory settlement policy; the error itself stays
                # in memory and in the provisional audit until atomic final
                # commit.
                if self._store is not None:
                    with handle.state_lock:
                        startup_stage = handle.durable_snapshot()
                        startup_stage.pop("error", None)
                        startup_stage.update(
                            done=False,
                            durable_finalized=False,
                            terminal_snapshot_staged=True,
                            terminal_audit_complete=False,
                            settlement_stage="terminal_result_staged",
                        )
                    try:
                        self._store.record_run_snapshot(
                            run_id=str(run_id),
                            snapshot=startup_stage,
                            status="active",
                        )
                    except Exception as stage_exc:  # noqa: BLE001
                        with handle.state_lock:
                            handle.error = (handle.error or startup_error) + (
                                "; durable startup staging failed: "
                                f"{type(stage_exc).__name__}: {stage_exc}"
                            )
                    else:
                        with handle.state_lock:
                            handle.terminal_snapshot_staged = True
                if on_complete is not None:
                    try:
                        on_complete(handle)
                    except Exception as complete_exc:  # noqa: BLE001
                        with handle.state_lock:
                            handle.error = (handle.error or startup_error) + (
                                "; completion callback failed: "
                                f"{type(complete_exc).__name__}: {complete_exc}"
                            )
                with handle.state_lock:
                    if is_hardware:
                        handle.hardware_cleanup_complete = False
                    handle.unsafe_reason = handle.error if is_hardware else None
                    terminal_error = handle.error or startup_error
                # Startup failure follows the same settlement ordering as a
                # normal worker: mandatory safety/completion callbacks decide
                # the final error first; only then may SQLite or SSE expose a
                # terminal document.
                startup_terminal_event = LifecycleEvent(
                    run_id=run_id,
                    phase=Phase.FINALIZED,
                    outcome=Outcome.FAILED,
                    state_rev=terminal_rev,
                    detail={
                        "error": terminal_error,
                        "worker_started": False,
                        "durable_lifecycle_complete": True,
                    },
                )
                if self._store is not None:
                    if is_hardware:
                        # The event is committed with final audit + snapshot.
                        durable_terminal_recorded = True
                    else:
                        try:
                            persist_event(
                                "lifecycle", startup_terminal_event.to_event(),
                            )
                            durable_terminal_recorded = True
                        except Exception as event_exc:  # noqa: BLE001
                            with handle.state_lock:
                                handle.error = (handle.error or terminal_error) + (
                                    "; durable startup terminal event failed: "
                                    f"{type(event_exc).__name__}: {event_exc}"
                                )
                                terminal_error = handle.error
                    if durable_terminal_recorded:
                        try:
                            with handle.state_lock:
                                terminal_snapshot = handle.durable_snapshot()
                                terminal_snapshot.update(
                                    durable_finalized=True,
                                    done=True,
                                    settlement_stage="terminal_committed",
                                )
                                if is_hardware:
                                    terminal_snapshot.update(
                                        terminal_snapshot_staged=(
                                            handle.terminal_snapshot_staged
                                        ),
                                        terminal_audit_complete=True,
                                    )
                            if is_hardware:
                                if on_terminal_committed is None:
                                    raise RuntimeError(
                                        "physical terminal commit callback is missing"
                                    )
                                on_terminal_committed(
                                    handle,
                                    terminal_snapshot,
                                    "error",
                                    [startup_terminal_event.to_event()],
                                )
                            else:
                                self._store.record_run_snapshot(
                                    run_id=str(run_id),
                                    snapshot=terminal_snapshot,
                                    status="error",
                                )
                            with handle.state_lock:
                                handle.durable_finalized = True
                                if is_hardware:
                                    handle.terminal_audit_complete = True
                        except Exception as persist_exc:  # noqa: BLE001
                            warning = (
                                "atomic startup settlement persistence failed "
                                f"({type(persist_exc).__name__})"
                            )
                            with handle.state_lock:
                                handle.durable_finalized = False
                                handle.cleanup_warning = warning
                                handle.hardware_cleanup_complete = False
                            if on_settlement_persist_failure is not None:
                                try:
                                    on_settlement_persist_failure(handle, warning)
                                except Exception:  # noqa: BLE001
                                    pass
                            if is_hardware:
                                try:
                                    persist_event(
                                        "lifecycle",
                                        startup_terminal_event.to_event(),
                                    )
                                except Exception:  # noqa: BLE001
                                    pass
                with handle.state_lock:
                    terminal_error = handle.error or terminal_error
                    handle.settled = True
                if view is not None and not view.committed:
                    self.broker.observe_lifecycle(startup_terminal_event)
                with self._lock:
                    self._active_hardware.pop(str(run_id), None)
                if is_hardware:
                    self._refresh_metrics()
                    raise PhysicalRunStartupError(handle) from exc
                self._refresh_metrics()
                raise
        return handle

    def cancel(self, run_id: str) -> bool:
        handle = self.get(run_id)
        if handle is None:
            return False
        with handle.state_lock:
            if handle.persisted_snapshot is not None or handle.settled:
                return False
            handle.cancel_flag[0] = True
            return True

    def active_hardware(self) -> list[tuple[str, HardwareAdmission]]:
        with self._lock:
            return list(self._active_hardware.items())

    @property
    def persistence_enabled(self) -> bool:
        return self._store is not None

    @property
    def control_store(self) -> "SqliteControlStore | None":
        """Read-only identity seam for physical-control durability checks."""

        return self._store

    @property
    def observability(self) -> ObservabilityHub | None:
        return self._observability

    @property
    def control_recovery_pending(self) -> bool:
        return self._control_recovery_pending

    def durable_events(
        self,
        run_id: str,
        *,
        after_sequence: int = 0,
        limit: int | None = None,
    ) -> list[dict[str, Any]] | None:
        if self._store is None:
            raise RuntimeError("durable run persistence is disabled")
        if self._store.load_run_row(run_id) is None:
            return None
        return self._store.run_events(
            run_id, after_sequence=after_sequence, limit=limit,
        )

    def tick(self) -> list[str]:
        return self.broker.tick()
