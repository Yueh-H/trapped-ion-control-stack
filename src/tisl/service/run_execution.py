"""Run worker execution and terminal-settlement transaction.

The public submission facade lives in tisl.service.runs. This module owns the
effectful worker path behind that facade: durable intent, pipeline execution,
completion policy, terminal persistence, broker fan-out, and final resource
release. Dependencies are explicit so the worker never reaches back into a
RunManager object or creates a runtime import cycle.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from ..contracts import (
    ApprovalToken,
    LifecycleEvent,
    LivePoint,
    Outcome,
    Phase,
    RunConfig,
    RunId,
    RunResult,
)
from ..core import ExecutionAdapter, HardwareAdmission, Pipeline, StreamBroker
from ..core.pipeline import Analyzer
from ..observability import ObservationContext, ObservabilityHub
from ..public_errors import GENERIC_INTERNAL_ERROR_MESSAGE, public_exception_message
from .persistence import ControlStoreConflict
from .run_admission import AdmissionReservation


CompletionCallback = Callable[["RunHandle"], None]
TerminalCommitCallback = Callable[
    ["RunHandle", dict[str, Any], str, list[dict[str, Any]]], None
]


class _RunStore(Protocol):
    """The durable operations required by one execution transaction."""

    def validate_run_capacity(self, *, total_points: int) -> None: ...

    def record_run_event(
        self, *, run_id: str, event_type: str, payload: dict[str, Any],
    ) -> None: ...

    def record_run_intent(
        self,
        *,
        run_id: str,
        config: dict[str, Any],
        snapshot: dict[str, Any],
    ) -> None: ...

    def load_run_row(self, run_id: str) -> dict[str, Any] | None: ...

    def record_run_snapshot(
        self, *, run_id: str, snapshot: dict[str, Any], status: str,
    ) -> None: ...


class _MintUniqueRunId(Protocol):
    def __call__(
        self,
        label: str,
        *,
        now: str,
        reservation: AdmissionReservation,
    ) -> RunId: ...


class _ActivateAdmission(Protocol):
    def __call__(
        self,
        reservation: AdmissionReservation,
        handle: "RunHandle",
        *,
        hardware_admission: HardwareAdmission | None,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class RunExecutionServices:
    """Narrow host capabilities required by execute_run."""

    broker: StreamBroker
    store: _RunStore | None
    observability: ObservabilityHub | None
    source_commit: str
    wall_clock: Callable[[], float]
    max_photon_histogram_bins_per_qubit: int
    plugin_identity: Callable[[str], dict[str, Any] | None]
    mint_unique_run_id: _MintUniqueRunId
    activate_admission: _ActivateAdmission
    refresh_metrics: Callable[[], None]
    prune_terminal_handles: Callable[[], None]
    release_active_hardware: Callable[[str], None]


class PhysicalRunStartupError(RuntimeError):
    """A registered physical run could not start its worker thread."""

    def __init__(self, handle: "RunHandle") -> None:
        self.handle = handle
        super().__init__(handle.error or "physical run worker failed to start")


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
                persisted_payload = dict(self.persisted_snapshot)
                for durable_only_field in (
                    "principal", "synthetic", "effective_config_sha256",
                    "settlement_stage",
                ):
                    persisted_payload.pop(durable_only_field, None)
                return persisted_payload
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


# Keep historical qualified names stable for repr/pickle users while the
# implementation is re-exported through the original service facade.
RunHandle.__module__ = "tisl.service.runs"
PhysicalRunStartupError.__module__ = "tisl.service.runs"


def execute_run(
    services: RunExecutionServices,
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
    # Resolve every named extension before minting an id, publishing to the
    # broker, or inserting a handle.  A malformed adapter/analyzer request
    # must be a side-effect-free admission failure.
    if services.store is not None:
        services.store.validate_run_capacity(total_points=cfg.total_points)
    run_id = services.mint_unique_run_id(
        cfg.label,
        now=now,
        reservation=reservation,
    )
    is_hardware = hardware_admission is not None
    if is_hardware != (
        control_request_sha256 is not None and control_plan_sha256 is not None
    ):
        raise RuntimeError(
            "physical runs require exact control request and plan provenance"
        )
    observation_context: ObservationContext | None = None
    if services.observability is not None:
        observation_context = (
            services.observability.current_context()
            or services.observability.root_context()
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

    def persist_event(kind: str, payload: dict[str, Any]) -> None:
        if services.store is not None:
            services.store.record_run_event(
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
            services.broker.observe_lifecycle(event)

    def publish_point(point: LivePoint) -> None:
        persist_event("point", point.to_event())
        services.broker.observe_point(point)
        if services.observability is not None:
            services.observability.increment(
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
        if services.observability is not None and kind == "hardware_safe_state":
            safe = bool(
                payload.get("inhibited") is True
                and payload.get("safe_state_confirmed") is True
            )
            services.observability.event(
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

    plugin_identity = services.plugin_identity(cfg.adapter) or {}
    plugin_descriptor = plugin_identity.get("descriptor", {})
    if not isinstance(plugin_descriptor, dict):
        raise RuntimeError("plugin identity descriptor must be an object")
    pipeline = Pipeline(
        adapter,
        now=lambda: now,
        analyzer=analyzer,
        analysis_version="1.0.0",
        source_commit=services.source_commit,
        adapter_implementation=plugin_descriptor.get(
            "implementation_version"
        ),
        adapter_identity_sha256=plugin_identity.get("sha256"),
        capabilities=(
            hardware_admission.capabilities
            if hardware_admission is not None
            else None
        ),
        on_point=publish_point,
        on_event=publish_lifecycle,
        on_control=publish_control,
        cancel=lambda: handle.cancel_flag[0],
        approval_token=approval,
        approval_plan_sha256=approval_plan_sha256,
        now_s=services.wall_clock,
        hardware_authority=hardware_authority,
        on_hardware_unsafe=(record_hardware_unsafe if is_hardware else None),
        observability=services.observability,
        observation_context=observation_context,
        max_count_bins_per_point=1 << len(cfg.qubits),
        max_photon_histogram_bins_per_qubit=(
            services.max_photon_histogram_bins_per_qubit
        ),
        analyzer_supports_nd=(cfg.analysis == "snapshot"),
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
    broker_token = services.broker.begin(
        run_id,
        context=observation_context,
        reservation=broker_reservation,
    )
    # The broker has consumed its opaque reservation.  Clearing the manager
    # reference prevents later admission cleanup from treating a consumed
    # token as a still-pending reservation.
    reservation.broker = None
    if not broker_token.created:
        # A retained broker view is part of the run-id namespace.  The
        # optimistic pre-claim check normally prevents this branch; if an
        # independent broker owner races between claim and begin, refuse to
        # construct a worker, durable intent, or RunHandle under that id.
        raise RuntimeError(
            f"run id {run_id!s} already has a retained broker view"
        )
    if services.store is not None:
        intent_config = cfg.to_dict()
        normalized_intent_config = json.loads(json.dumps(intent_config))
        intent_snapshot = handle.durable_snapshot()
        try:
            if services.observability is not None and observation_context is not None:
                with services.observability.activate(observation_context):
                    services.store.record_run_intent(
                        run_id=str(run_id),
                        config=intent_config,
                        snapshot=intent_snapshot,
                    )
            else:
                services.store.record_run_intent(
                    run_id=str(run_id),
                    config=intent_config,
                    snapshot=intent_snapshot,
                )
        except ControlStoreConflict:
            # This is a confirmed collision, not an ambiguous lost commit
            # acknowledgement.  Roll back every in-process side effect so
            # the bounded outer loop can mint a fresh id.
            try:
                services.broker.rollback_begin(broker_token)
            except Exception as rollback_exc:
                raise RuntimeError(
                    "run id collision rollback failed"
                ) from rollback_exc
            raise
        except Exception as intent_exc:
            # A store wrapper or SQLite commit acknowledgement may fail
            # after the exact row became durable.  Continue only when the
            # immutable intent reconciles byte-for-byte at the API level.
            try:
                durable = services.store.load_run_row(str(run_id))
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
                    services.broker.rollback_begin(broker_token)
                except Exception as rollback_exc:
                    raise RuntimeError(
                        "run intent failed and broker admission rollback failed"
                    ) from rollback_exc
                raise intent_exc
            if services.observability is not None:
                services.observability.event(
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
    services.activate_admission(
        reservation,
        handle,
        hardware_admission=hardware_admission,
    )
    services.refresh_metrics()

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
                handle.error = public_exception_message(
                    exc,
                    fallback=GENERIC_INTERNAL_ERROR_MESSAGE,
                )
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
                            "unsafe callback failed "
                            f"({type(unsafe_exc).__name__})"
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
            if services.store is not None:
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
                    services.store.record_run_snapshot(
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
                            "durable terminal staging failed "
                            f"({type(exc).__name__})"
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
                            f"completion callback failed ({type(exc).__name__})"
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
            durable_lifecycle_complete = services.store is None
            if not failed and services.store is not None:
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
                                "durable terminal lifecycle failed "
                                f"({type(exc).__name__})"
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

            view = services.broker.view(run_id)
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
                if services.store is not None:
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
                                    "durable failure lifecycle failed "
                                    f"({type(exc).__name__})"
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
                    if services.store is not None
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
                if services.observability is not None:
                    services.observability.event(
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
            if services.store is not None and finalization_ready:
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
                        services.store.record_run_snapshot(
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
            elif services.store is None and finalization_ready:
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
            if services.store is not None:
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
                        services.store.record_run_snapshot(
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
                services.broker.observe_lifecycle(terminal_event)
            # Keep physical ownership visible through the public settled
            # flip and terminal fan-out.  HardwareControlPlane.close() must
            # not hand canonical ownership to another process while this
            # worker can still write settlement metadata or SSE state.
            services.release_active_hardware(str(run_id))
            if services.observability is not None:
                with handle.state_lock:
                    outcome = (
                        "error"
                        if handle.error is not None or handle.result is None
                        else handle.result.terminal_state.value
                    )
                services.observability.event(
                    "run.execute",
                    component="run",
                    operation="execute",
                    outcome=outcome,
                    severity="error" if outcome in {"error", "failed"} else "info",
                    context=observation_context,
                    duration_s=max(0.0, time.monotonic() - started_s),
                    attributes={"adapter": cfg.adapter, "synthetic": not is_hardware},
                )
            services.prune_terminal_handles()

    def target() -> None:
        if services.observability is not None and observation_context is not None:
            with services.observability.activate(observation_context):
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
                    f"physical worker startup failed ({type(exc).__name__})"
                )
                handle.unsafe = is_hardware
                handle.unsafe_reason = handle.error if is_hardware else None
            view = services.broker.view(run_id)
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
                            "; unsafe callback failed "
                            f"({type(unsafe_exc).__name__})"
                        )
            # Thread creation failed after durable intent admission. Stage
            # the same storage-only marker used by the normal worker before
            # invoking mandatory settlement policy; the error itself stays
            # in memory and in the provisional audit until atomic final
            # commit.
            if services.store is not None:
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
                    services.store.record_run_snapshot(
                        run_id=str(run_id),
                        snapshot=startup_stage,
                        status="active",
                    )
                except Exception as stage_exc:  # noqa: BLE001
                    with handle.state_lock:
                        handle.error = (handle.error or startup_error) + (
                            "; durable startup staging failed "
                            f"({type(stage_exc).__name__})"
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
                            "; completion callback failed "
                            f"({type(complete_exc).__name__})"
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
            if services.store is not None:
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
                                "; durable startup terminal event failed "
                                f"({type(event_exc).__name__})"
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
                            services.store.record_run_snapshot(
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
                services.broker.observe_lifecycle(startup_terminal_event)
            services.release_active_hardware(str(run_id))
            if is_hardware:
                services.refresh_metrics()
                raise PhysicalRunStartupError(handle) from exc
            services.refresh_metrics()
            raise
    return handle
