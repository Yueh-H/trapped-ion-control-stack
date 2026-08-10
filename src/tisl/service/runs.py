"""執行管理：把 pipeline 接到 broker，並提供取消。

**這一層沒有業務規則。** 判定、驗收、狀態轉移全部在 core。
理由很實際：一旦服務層開始做判斷，HTTP 觸發的執行與 CLI 觸發的執行
就會有兩套行為，而兩者的差異只有在出事時才會被發現。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .. import registry
from ..analysis import get as get_fitter
from ..contracts import (
    ApprovalToken,
    RunConfig,
    RunId,
    ScanAxis,
    sha256_of,
    valid_adapter_id,
)
from ..contracts.plugin import PluginContractError, PluginDescriptor
from ..core import (
    ExecutionAdapter,
    HardwareAdmission,
    HardwareExecutionAdapter,
    StreamBroker,
)
from ..core import StreamCapacityLimits
from ..core.hardware import _validate_hardware_execution_authority
from ..core.pipeline import Analyzer
from ..observability import ObservationContext, ObservabilityHub
from .persistence import ControlStoreConflict
from .run_admission import (
    MAX_RUN_ID_MINT_ATTEMPTS,
    AdmissionReservation,
    RunAdmissionController,
)
from .run_execution import (
    CompletionCallback,
    PhysicalRunStartupError as PhysicalRunStartupError,
    RunExecutionServices,
    RunHandle,
    TerminalCommitCallback,
    execute_run,
)

if False:  # pragma: no cover - imports for static type checkers without a cycle
    from .persistence import SqliteControlStore


AdapterResolver = Callable[[str], ExecutionAdapter]
ConfigCanonicalizer = Callable[[RunConfig], RunConfig]
PluginDescriptorResolver = Callable[[str], PluginDescriptor | None]
# Private migration alias retained for extensions/tests that imported the old
# implementation-owned name before admission moved into its own module.
_AdmissionReservation = AdmissionReservation


class RunCapacityError(RuntimeError):
    """The bounded in-memory run manager cannot admit another active run."""


class PublicRunSubmissionError(RuntimeError):
    """A public synthetic submission selected a control-plane-only lane."""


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
class _AdapterResolution:
    completed: threading.Event = field(default_factory=threading.Event)
    adapter: ExecutionAdapter | None = None
    error: BaseException | None = None


def _config_from_dict(payload: dict[str, Any]) -> RunConfig:
    """Reconstruct a durable config without importing the HTTP payload parser."""

    axes = tuple(ScanAxis.from_dict(axis) for axis in payload["axes"])
    default_analysis = "snapshot" if not axes else "rabi"
    return RunConfig(
        profile_id=payload["profile_id"],
        adapter=payload["adapter"],
        axes=axes,
        shots=payload.get("shots", 100),
        qubits=tuple(payload.get("qubits", (0,))),
        seed=payload.get("seed"),
        analysis=payload.get("analysis", default_analysis),
        label=payload.get("label", "run"),
        extras=payload.get("extras", {}),
    )




class RunManager:
    """持有 broker 與所有執行。執行緒安全（用一把大鎖，規模不需要更細）。"""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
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
        self._resolved_adapters: dict[str, ExecutionAdapter] = {}
        self._adapter_resolutions: dict[str, _AdapterResolution] = {}
        self._wall_clock = wall_clock
        self._active_hardware: dict[str, HardwareAdmission] = {}
        self._hardware_adapters: dict[str, HardwareExecutionAdapter] = {}
        self._admissions = RunAdmissionController(
            lock=self._lock,
            runs=self._runs,
            active_hardware=self._active_hardware,
            broker=self.broker,
            store=self._store,
            retention=self._retention,
            work_limits=self._work_limits,
            work=self._work,
            validate_work_limits=self.validate_work_limits,
            is_active=self._is_active,
            capacity_rejection=self._capacity_rejection,
            plugin_descriptor_resolver=self._plugin_descriptor_resolver,
            refresh_metrics=self._refresh_metrics,
        )
        # Transitional test seam: new admission mutations are exclusively
        # owned by ``RunAdmissionController``.
        self._pending_run_ids = self._admissions.pending_run_ids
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

    def validate_run_config(self, cfg: RunConfig) -> Analyzer:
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

    def prepare_run_config(self, cfg: RunConfig) -> tuple[RunConfig, Analyzer]:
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

    def _reserve_admission(self, cfg: RunConfig) -> AdmissionReservation:
        """Compatibility seam for hardware control; admission is delegated."""

        return self._admissions.reserve(cfg)

    def _release_admission(self, reservation: AdmissionReservation) -> None:
        self._admissions.release(reservation)

    def _mint_unique_run_id(
        self,
        label: str,
        *,
        now: str,
        reservation: AdmissionReservation,
    ) -> RunId:
        return self._admissions.mint_unique_run_id(
            label,
            now=now,
            reservation=reservation,
        )

    def _release_run_id_claim_for_retry(
        self,
        reservation: AdmissionReservation,
    ) -> None:
        self._admissions.release_run_id_claim_for_retry(reservation)

    def _activate_admission(
        self,
        reservation: AdmissionReservation,
        handle: RunHandle,
        *,
        hardware_admission: HardwareAdmission | None,
    ) -> None:
        self._admissions.activate(
            reservation,
            handle,
            hardware_admission=hardware_admission,
        )

    def _prune_terminal_handles(self) -> None:
        self._admissions.prune_terminal_handles()

    def _release_active_hardware_after_execution(self, run_id: str) -> None:
        """Release the manager-owned execution marker after terminal fan-out."""

        with self._lock:
            self._active_hardware.pop(run_id, None)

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
        with self._adapter_lock:
            adapter_ids = len(self._resolved_adapters)
            adapter_resolutions_in_flight = len(self._adapter_resolutions)
        run_manager = self._admissions.capacity_snapshot()
        run_manager.update(
            adapter_ids=adapter_ids,
            adapter_resolutions_in_flight=adapter_resolutions_in_flight,
        )
        return {
            "run_manager": run_manager,
            "stream_broker": self.broker.stats(),
            "control_store": (
                self._store.capacity_status() if self._store is not None else {
                    "enabled": False,
                }
            ),
        }

    def resolve_adapter(self, adapter_id: str) -> ExecutionAdapter:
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
            if resolution.adapter is None:
                raise RuntimeError("adapter resolution completed without a result")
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
                raise PublicRunSubmissionError(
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
                raise PublicRunSubmissionError(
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
        reservation: AdmissionReservation,
        analyzer: Analyzer,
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
        adapter: ExecutionAdapter,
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
        reservation: AdmissionReservation,
        analyzer: Analyzer,
    ) -> RunHandle:
        """Submit with bounded recovery from a cross-process SQLite id race."""

        for attempt in range(MAX_RUN_ID_MINT_ATTEMPTS):
            try:
                return self._submit_once(
                    cfg,
                    adapter=adapter,
                    now=now,
                    blocking=blocking,
                    approval=approval,
                    approval_plan_sha256=approval_plan_sha256,
                    principal=principal,
                    on_complete=on_complete,
                    on_terminal_committed=on_terminal_committed,
                    on_settlement_persist_failure=on_settlement_persist_failure,
                    on_settled=on_settled,
                    hardware_authority=hardware_authority,
                    hardware_admission=hardware_admission,
                    on_hardware_unsafe=on_hardware_unsafe,
                    launch_gate=launch_gate,
                    control_request_sha256=control_request_sha256,
                    control_plan_sha256=control_plan_sha256,
                    reservation=reservation,
                    analyzer=analyzer,
                )
            except ControlStoreConflict as exc:
                self._release_run_id_claim_for_retry(reservation)
                if attempt + 1 >= MAX_RUN_ID_MINT_ATTEMPTS:
                    raise RuntimeError(
                        "could not persist a unique run id after "
                        f"{MAX_RUN_ID_MINT_ATTEMPTS} attempts"
                    ) from exc
                # ``_submit_once`` rolled back the empty broker view before
                # surfacing the conflict.  Replenish only that opaque token;
                # the aggregate manager reservation remains continuously held.
                reservation.broker = self.broker.reserve_run_view()
        raise AssertionError("unreachable run id retry loop")

    def _submit_once(
        self,
        cfg: RunConfig,
        *,
        adapter: ExecutionAdapter,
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
        reservation: AdmissionReservation,
        analyzer: Analyzer,
    ) -> RunHandle:
        """Delegate worker execution through an explicit service boundary."""

        services = RunExecutionServices(
            broker=self.broker,
            store=self._store,
            observability=self._observability,
            source_commit=self._source_commit,
            wall_clock=self._wall_clock,
            max_photon_histogram_bins_per_qubit=(
                self._work_limits.max_photon_histogram_bins_per_qubit
            ),
            plugin_identity=self.plugin_identity,
            mint_unique_run_id=self._mint_unique_run_id,
            activate_admission=self._activate_admission,
            refresh_metrics=self._refresh_metrics,
            prune_terminal_handles=self._prune_terminal_handles,
            release_active_hardware=self._release_active_hardware_after_execution,
        )
        return execute_run(
            services,
            cfg,
            adapter=adapter,
            now=now,
            blocking=blocking,
            approval=approval,
            approval_plan_sha256=approval_plan_sha256,
            principal=principal,
            on_complete=on_complete,
            on_terminal_committed=on_terminal_committed,
            on_settlement_persist_failure=on_settlement_persist_failure,
            on_settled=on_settled,
            hardware_authority=hardware_authority,
            hardware_admission=hardware_admission,
            on_hardware_unsafe=on_hardware_unsafe,
            launch_gate=launch_gate,
            control_request_sha256=control_request_sha256,
            control_plan_sha256=control_plan_sha256,
            reservation=reservation,
            analyzer=analyzer,
        )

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


__all__ = [
    "PhysicalRunStartupError",
    "PublicRunSubmissionError",
    "RunCapacityError",
    "RunHandle",
    "RunManager",
    "RunRetentionPolicy",
    "RunWorkLimits",
    "_config_from_dict",
]
