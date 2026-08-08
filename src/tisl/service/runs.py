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
    LifecycleEvent,
    Outcome,
    Phase,
    RunConfig,
    RunId,
    RunResult,
    ScanAxis,
)
from ..core import HardwareAdmission, HardwareExecutionAdapter, Pipeline, StreamBroker
from ..core.hardware import _validate_hardware_execution_authority

if False:  # pragma: no cover - imports for static type checkers without a cycle
    from .persistence import SqliteControlStore


AdapterResolver = Callable[[str], object]
CompletionCallback = Callable[["RunHandle"], None]


class PhysicalRunStartupError(RuntimeError):
    """A registered physical run could not start its worker thread."""

    def __init__(self, handle: "RunHandle") -> None:
        self.handle = handle
        super().__init__(handle.error or "physical run worker failed to start")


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
    durable_finalized: bool = False
    unsafe: bool = False
    unsafe_reason: str | None = None
    hardware_cleanup_complete: bool = False
    control_request_sha256: str | None = None
    control_plan_sha256: str | None = None

    def to_dict(self) -> dict[str, Any]:
        if self.persisted_snapshot is not None and self.result is None and self.error is None:
            payload = dict(self.persisted_snapshot)
            for durable_only_field in (
                "principal", "synthetic", "effective_config_sha256",
            ):
                payload.pop(durable_only_field, None)
            return payload
        payload: dict[str, Any] = {
            "run_id": str(self.run_id),
            "profile_id": self.config.profile_id,
            "adapter": self.config.adapter,
            "total_points": self.config.total_points,
            "done": (
                (self.result is not None or self.error is not None)
                and (not self.hardware or self.hardware_cleanup_complete)
            ),
            "durable_finalized": self.durable_finalized,
            "unsafe": self.unsafe,
        }
        if self.unsafe_reason is not None:
            payload["unsafe_reason"] = self.unsafe_reason
        if (
            self.hardware
            and self.control_request_sha256 is not None
            and self.control_plan_sha256 is not None
        ):
            payload.update(
                control_request_sha256=self.control_request_sha256,
                control_plan_sha256=self.control_plan_sha256,
            )
        if self.result is not None:
            payload.update(
                terminal_state=self.result.terminal_state.value,
                completed_points=self.result.completed_points,
                is_partial=self.result.is_partial,
                fit=self.result.fit,
                evidence=self.result.evidence.to_dict(),
            )
        if self.error is not None:
            payload["error"] = self.error
        return payload

    def durable_snapshot(self) -> dict[str, Any]:
        """Return a storage-only snapshot with exact identity and lane bindings."""

        return self.to_dict() | {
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
        store: "SqliteControlStore | None" = None,
        wall_clock: Callable[[], float] = time.time,
        recover_incomplete: bool = True,
    ) -> None:
        if type(recover_incomplete) is not bool:
            raise TypeError("recover_incomplete must be bool")
        self.broker = StreamBroker(clock=clock, commit_timeout_s=commit_timeout_s)
        self._runs: dict[str, RunHandle] = {}
        self._lock = threading.Lock()
        self._adapter_lock = threading.Lock()
        self._source_commit = source_commit
        self._adapter_resolver = adapter_resolver
        self._store = store
        self._wall_clock = wall_clock
        self._active_hardware: dict[str, HardwareAdmission] = {}
        self._hardware_adapters: dict[str, HardwareExecutionAdapter] = {}
        self._control_recovery_pending = self._store is not None and not recover_incomplete
        if self._store is not None and recover_incomplete:
            self._recover_persisted_runs()

    def _recover_persisted_runs(self, *, controller_owned: bool = False) -> None:
        if self._store is None:
            return
        if controller_owned:
            self._store._recover_incomplete_runs_after_controller_lock()
        else:
            self._store.recover_incomplete_runs()
        recovered: dict[str, RunHandle] = {}
        for row in self._store.load_run_rows():
            config = _config_from_dict(row["config"])
            run_id = RunId(row["run_id"])
            recovered[str(run_id)] = RunHandle(
                run_id=run_id,
                config=config,
                persisted_snapshot=row["snapshot"],
                hardware=not bool(row["snapshot"].get("synthetic", True)),
                principal=str(row["snapshot"].get("principal", "unknown")),
            )
        with self._lock:
            self._runs.update(recovered)

    def _recover_after_controller_lock(self) -> None:
        """Recover durable state only after physical controller ownership exists."""

        if not self._control_recovery_pending:
            raise RuntimeError(
                "physical control recovery was not deferred until controller ownership"
            )
        self._recover_persisted_runs(controller_owned=True)
        self._control_recovery_pending = False

    def list_runs(self) -> list[dict[str, Any]]:
        with self._lock:
            return [h.to_dict() for h in self._runs.values()]

    def get(self, run_id: str) -> RunHandle | None:
        with self._lock:
            return self._runs.get(run_id)

    def resolve_adapter(self, adapter_id: str):
        """Resolve through the injected registry seam without starting a run."""
        with self._adapter_lock:
            cached = self._hardware_adapters.get(adapter_id)
            if cached is not None:
                return cached
            adapter = self._adapter_resolver(adapter_id)
            if isinstance(adapter, HardwareExecutionAdapter):
                self._hardware_adapters[adapter_id] = adapter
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
        adapter = self.resolve_adapter(cfg.adapter)
        if not adapter.capability.synthetic:
            raise RuntimeError(
                "public RunManager.submit cannot start a non-synthetic adapter; "
                "use HardwareControlPlane prepare/approve/start"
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
        )

    def _submit_authorized_hardware(
        self,
        cfg: RunConfig,
        *,
        now: str,
        authority: object,
        principal: str,
        control_request_sha256: str,
        control_plan_sha256: str,
        on_complete: CompletionCallback,
        on_hardware_unsafe: Callable[[str], None],
        launch_gate: threading.Event,
    ) -> RunHandle:
        """Internal control-plane entry point; never accepts a public token."""

        adapter = self.resolve_adapter(cfg.adapter)
        if adapter.capability.synthetic:
            raise RuntimeError("hardware authority cannot be used for a synthetic adapter")
        if not isinstance(adapter, HardwareExecutionAdapter):
            raise RuntimeError("non-synthetic adapter does not implement hardware controls")
        admission = _validate_hardware_execution_authority(
            authority, adapter=adapter, cfg=cfg,
        )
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
            hardware_authority=authority,
            hardware_admission=admission,
            on_hardware_unsafe=on_hardware_unsafe,
            launch_gate=launch_gate,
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
        hardware_authority: object | None = None,
        hardware_admission: HardwareAdmission | None = None,
        on_hardware_unsafe: Callable[[str], None] | None = None,
        launch_gate: threading.Event | None = None,
        control_request_sha256: str | None = None,
        control_plan_sha256: str | None = None,
    ) -> RunHandle:
        # Resolve every named extension before minting an id, publishing to the
        # broker, or inserting a handle.  A malformed adapter/analyzer request
        # must be a side-effect-free admission failure.
        analyzer = get_fitter(cfg.analysis)
        run_id = RunId.mint(cfg.label, now=now)
        is_hardware = hardware_admission is not None
        if is_hardware != (
            control_request_sha256 is not None and control_plan_sha256 is not None
        ):
            raise RuntimeError(
                "physical runs require exact control request and plan provenance"
            )
        handle = RunHandle(
            run_id=run_id,
            config=cfg,
            hardware=is_hardware,
            principal=principal,
            control_request_sha256=control_request_sha256,
            control_plan_sha256=control_plan_sha256,
        )
        pending_terminal_events: list[LifecycleEvent] = []

        if self._store is not None:
            self._store.record_run_intent(
                run_id=str(run_id),
                config=cfg.to_dict(),
                snapshot=handle.durable_snapshot(),
            )

        def persist_event(kind: str, payload: dict[str, Any]) -> None:
            if self._store is not None:
                self._store.record_run_event(
                    run_id=str(run_id), event_type=kind, payload=payload,
                )

        def publish_lifecycle(event: LifecycleEvent) -> None:
            persist_event("lifecycle", event.to_event())
            # Pipeline finalizes its lifecycle before it builds evidence.  Delay
            # terminal-outcome events until the handle is queryable as done, so
            # an SSE terminal can never race a GET /runs/{id} response.
            if event.is_terminal or event.outcome is not Outcome.PENDING:
                pending_terminal_events.append(event)
            else:
                self.broker.observe_lifecycle(event)

        def publish_point(point) -> None:
            persist_event("point", point.to_event())
            self.broker.observe_point(point)

        def publish_control(kind: str, payload: dict[str, Any]) -> None:
            persist_event(kind, payload)

        pipeline = Pipeline(
            adapter,
            now=lambda: now,
            analyzer=analyzer,
            analysis_version="1.0.0",
            source_commit=self._source_commit,
            capabilities=(hardware_admission.capabilities if is_hardware else None),
            on_point=publish_point,
            on_event=publish_lifecycle,
            on_control=publish_control,
            cancel=lambda: handle.cancel_flag[0],
            approval_token=approval,
            approval_plan_sha256=approval_plan_sha256,
            now_s=self._wall_clock,
            hardware_authority=hardware_authority,
            on_hardware_unsafe=on_hardware_unsafe,
        )
        with self._lock:
            self._runs[str(run_id)] = handle
            if is_hardware:
                if hardware_admission is None:
                    raise RuntimeError("hardware run is missing its exact admission")
                self._active_hardware[str(run_id)] = hardware_admission
        self.broker.begin(run_id)

        def target() -> None:
            try:
                if launch_gate is not None:
                    launch_gate.wait()
                handle.result = pipeline.run(cfg, run_id=run_id)
            except Exception as exc:  # noqa: BLE001
                handle.error = f"{type(exc).__name__}: {exc}"
            finally:
                if self._store is not None:
                    try:
                        status = (
                            handle.result.terminal_state.value
                            if handle.result is not None else "error"
                        )
                        handle.durable_finalized = True
                        terminal_snapshot = handle.durable_snapshot()
                        terminal_snapshot["done"] = True
                        self._store.record_run_snapshot(
                            run_id=str(run_id), snapshot=terminal_snapshot, status=status,
                        )
                    except Exception as exc:  # noqa: BLE001 - persistence failure is observable
                        handle.durable_finalized = False
                        handle.error = (
                            f"durable run finalization failed: {type(exc).__name__}: {exc}"
                        )
                        if is_hardware:
                            handle.unsafe = True
                            handle.unsafe_reason = handle.error
                            if on_hardware_unsafe is not None:
                                try:
                                    on_hardware_unsafe(handle.error)
                                except Exception as unsafe_exc:  # noqa: BLE001
                                    handle.error += (
                                        "; unsafe callback failed: "
                                        f"{type(unsafe_exc).__name__}: {unsafe_exc}"
                                    )
                for event in pending_terminal_events:
                    self.broker.observe_lifecycle(event)
                view = self.broker.view(run_id)
                if view is not None and not view.committed:
                    # A persistence callback can fail while Pipeline is trying
                    # to publish lifecycle.  Never leave SSE waiting forever:
                    # publish a service-boundary terminal that does not pretend
                    # the missing durable event succeeded.
                    self.broker.observe_lifecycle(LifecycleEvent(
                        run_id=run_id,
                        phase=Phase.FINALIZED,
                        outcome=Outcome.FAILED,
                        state_rev=view.last_state_rev + 1,
                        detail={
                            "error": handle.error or "pipeline settled without a terminal event",
                            "durable_lifecycle_complete": False,
                        },
                    ))
                with self._lock:
                    self._active_hardware.pop(str(run_id), None)
                if on_complete is not None:
                    try:
                        on_complete(handle)
                    except Exception as exc:  # noqa: BLE001 - callback must not kill worker
                        handle.error = f"completion callback failed: {type(exc).__name__}: {exc}"
                if is_hardware:
                    # Live readers may observe terminal data only after the
                    # hardware completion callback has released or deliberately
                    # retained its controller lease.  Durable recovery still
                    # receives the explicit terminal snapshot above.
                    handle.hardware_cleanup_complete = True

        if blocking:
            target()
        else:
            handle.thread = threading.Thread(target=target, name=f"run-{run_id}", daemon=True)
            try:
                handle.thread.start()
            except Exception as exc:  # noqa: BLE001 - physical registration must settle
                handle.thread = None
                handle.error = f"physical worker startup failed: {type(exc).__name__}: {exc}"
                handle.unsafe = is_hardware
                handle.unsafe_reason = handle.error if is_hardware else None
                view = self.broker.view(run_id)
                terminal_rev = (view.last_state_rev + 1) if view is not None else 1
                durable_terminal_recorded = False
                if self._store is not None:
                    try:
                        persist_event("lifecycle", LifecycleEvent(
                            run_id=run_id,
                            phase=Phase.FINALIZED,
                            outcome=Outcome.FAILED,
                            state_rev=terminal_rev,
                            detail={
                                "error": handle.error,
                                "worker_started": False,
                                "durable_lifecycle_complete": False,
                            },
                        ).to_event())
                        durable_terminal_recorded = True
                    except Exception as event_exc:  # noqa: BLE001
                        handle.error += (
                            "; durable startup terminal event failed: "
                            f"{type(event_exc).__name__}: {event_exc}"
                        )
                    try:
                        handle.durable_finalized = durable_terminal_recorded
                        terminal_snapshot = handle.durable_snapshot()
                        terminal_snapshot["done"] = True
                        self._store.record_run_snapshot(
                            run_id=str(run_id), snapshot=terminal_snapshot, status="error",
                        )
                    except Exception as persist_exc:  # noqa: BLE001
                        handle.durable_finalized = False
                        handle.error += (
                            "; durable startup terminalization failed: "
                            f"{type(persist_exc).__name__}: {persist_exc}"
                        )
                handle.unsafe_reason = handle.error if is_hardware else None
                if view is not None and not view.committed:
                    self.broker.observe_lifecycle(LifecycleEvent(
                        run_id=run_id,
                        phase=Phase.FINALIZED,
                        outcome=Outcome.FAILED,
                        state_rev=terminal_rev,
                        detail={
                            "error": handle.error,
                            "worker_started": False,
                            "durable_lifecycle_complete": False,
                        },
                    ))
                if is_hardware and on_hardware_unsafe is not None:
                    try:
                        on_hardware_unsafe(handle.error)
                    except Exception as unsafe_exc:  # noqa: BLE001
                        handle.error += (
                            "; unsafe callback failed: "
                            f"{type(unsafe_exc).__name__}: {unsafe_exc}"
                        )
                with self._lock:
                    self._active_hardware.pop(str(run_id), None)
                if on_complete is not None:
                    try:
                        on_complete(handle)
                    except Exception as complete_exc:  # noqa: BLE001
                        handle.error += (
                            "; completion callback failed: "
                            f"{type(complete_exc).__name__}: {complete_exc}"
                        )
                if is_hardware:
                    handle.hardware_cleanup_complete = True
                    raise PhysicalRunStartupError(handle) from exc
                raise
        return handle

    def cancel(self, run_id: str) -> bool:
        handle = self.get(run_id)
        if (
            handle is None
            or handle.persisted_snapshot is not None
            or handle.result is not None
            or handle.error is not None
        ):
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
    def control_recovery_pending(self) -> bool:
        return self._control_recovery_pending

    def durable_events(self, run_id: str) -> list[dict[str, Any]] | None:
        if self.get(run_id) is None:
            return None
        if self._store is None:
            raise RuntimeError("durable run persistence is disabled")
        return self._store.run_events(run_id)

    def tick(self) -> list[str]:
        return self.broker.tick()
