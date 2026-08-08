"""執行編排。

    validate → preflight → admit → execute → analyze → accept → record

**所有 lane 走同一條 pipeline。** CLI、服務、批次都呼叫這裡；
模擬與（假想的）真硬體之間，唯一的差別是傳進來的 adapter。

這不是為了漂亮。它的意義是：當你說「模擬驗證過這條路徑」時，
那條路徑真的就是硬體會走的那條，只有末端的 adapter 不同。
"""

from __future__ import annotations

import math
import threading
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import NoReturn

from ..contracts import (
    Acceptance,
    Artifact,
    ApprovalToken,
    CalibrationRef,
    ClaimLevel,
    DeviceCapabilities,
    HardwareStopReport,
    LifecycleEvent,
    LivePoint,
    Provenance,
    RunConfig,
    RunId,
    RunResult,
    TerminalState,
)
from ..observability import ObservationContext, ObservabilityHub
from . import preflight as preflight_mod
from .evidence import build_bundle
from .faults import Fault, FaultKind, RetryPolicy
from .hardware import HardwareAdmission, _consume_hardware_execution_authority
from .lifecycle import Phase, RunLifecycle
from .ports import (
    ArtifactWriter,
    CancellationAwarePointSink,
    ExecutionAdapter,
    HardwareExecutionAdapter,
    PointSink,
    RetryControlledExecutionAdapter,
)

#: 分析器：吃 (x 值, y 值) 回傳擬合參數。純函式，不碰 I/O。
Analyzer = Callable[[list[float], list[float]], dict[str, float]]
#: 驗收規則：吃擬合結果回傳 Acceptance。
AcceptanceRule = Callable[[dict[str, float]], Acceptance]
#: Hardware-boundary observation.  These payloads are adapter reports, not
#: independent physical evidence.
ControlSink = Callable[[str, dict[str, object]], None]
#: Mandatory service callback for latching durable inhibit before an unsafe
#: hardware completion can release its controller lease.
UnsafeHardwareSink = Callable[[str], None]

_UNISSUED_HARDWARE_EVIDENCE_LIMIT = (
    "no independent hardware evidence issuer attested this run; "
    "physical claims are capped at implemented"
)

_SCAN_X_REL_TOL = 1e-12
_SCAN_X_ABS_TOL = 1e-9


@dataclass(frozen=True, slots=True)
class _PipelinePointSink:
    """Callable point sink plus a read-only cancellation probe."""

    publish: PointSink
    cancel_probe: Callable[[], bool]

    def __call__(self, point: LivePoint) -> bool:
        return self.publish(point)

    def cancelled(self) -> bool:
        return bool(self.cancel_probe())


@dataclass(slots=True)
class _ActualWorkGuard:
    """Validate adapter-produced work before it reaches persistence or observers.

    Adapters are plug-ins, so constructing a :class:`LivePoint` is not itself a
    trust boundary: a plug-in can bypass a frozen dataclass or emit a point from
    another run.  This guard also keeps its accepted-point count across retries.
    A retry is therefore only safe before the adapter has emitted any valid work.
    """

    cfg: RunConfig
    run_id: RunId
    max_count_bins_per_point: int | None = None
    max_photon_histogram_bins_per_qubit: int | None = None
    accepted_points: int = 0
    fault: Fault | None = None
    publication_failure: Exception | None = None
    closed: bool = False
    active_attempt: int | None = None
    lock: threading.RLock = field(
        default_factory=threading.RLock,
        repr=False,
        compare=False,
    )

    def validate_and_account(self, point: LivePoint, *, attempt: int) -> LivePoint:
        if self.closed:
            self._reject(
                FaultKind.STALE_DATA,
                "Adapter emitted a point after the execution boundary closed.",
                detail="sink_closed=true",
            )
        if self.active_attempt != attempt:
            self._reject(
                FaultKind.STALE_DATA,
                "Adapter emitted through a sink from an inactive retry attempt.",
                detail=(
                    f"sink_attempt={attempt}, active_attempt={self.active_attempt}"
                ),
            )
        self.raise_if_violated()
        if type(point) is not LivePoint:
            self._reject(
                FaultKind.INVALID_MAPPING,
                "Adapter emitted an object that is not an exact LivePoint.",
                detail=f"type={type(point).__name__}",
            )
        if type(point.run_id) is not RunId:
            self._reject(
                FaultKind.STALE_DATA,
                "Adapter emitted a point without a typed run id.",
                detail=f"run_id_type={type(point.run_id).__name__}",
            )
        if point.run_id != self.run_id:
            self._reject(
                FaultKind.STALE_DATA,
                "Adapter emitted a point belonging to a different run.",
                detail=f"expected {self.run_id}, got {point.run_id}",
            )

        if type(point.index) is not int:
            self._reject(
                FaultKind.INVALID_MAPPING,
                "Adapter emitted a point with a non-integer index.",
                detail=f"index_type={type(point.index).__name__}",
            )
        if point.index >= self.cfg.total_points:
            self._reject(
                FaultKind.INVALID_MAPPING,
                "Adapter exceeded the run's declared point budget.",
                detail=(
                    f"index={point.index}, total_points={self.cfg.total_points}"
                ),
            )
        if point.index != self.accepted_points:
            self._reject(
                FaultKind.STALE_DATA,
                "Adapter emitted duplicate, skipped, or out-of-order point data.",
                detail=f"expected index {self.accepted_points}, got {point.index}",
            )

        if type(point.shots) is not int or point.shots != self.cfg.shots:
            self._reject(
                FaultKind.COUNT_MISMATCH,
                "Adapter point shots do not match the submitted run.",
                detail=(
                    f"expected={self.cfg.shots}, got_type={type(point.shots).__name__}"
                    + (f", got={point.shots}" if type(point.shots) is int else "")
                ),
            )
        self._validate_counts(point)
        canonical = self._canonicalize_typed_telemetry(point)
        self._validate_x(canonical)
        # Account before on_point: the physical/simulated work already happened,
        # even if persistence subsequently raises.  That makes retry fail closed.
        self.accepted_points += 1
        return canonical

    def raise_if_violated(self) -> None:
        """Keep the boundary fail-closed if a broken adapter swallows sink faults."""

        if self.fault is not None:
            raise self.fault
        if self.publication_failure is not None:
            raise self.publication_failure

    def finish_attempt(self, attempt: int, *, cancelled: bool) -> None:
        """Atomically validate completion and close the successful sink epoch."""

        with self.lock:
            if self.active_attempt != attempt:
                raise RuntimeError("actual-work guard attempt state is invalid")
            self.raise_if_violated()
            if not cancelled and self.accepted_points != self.cfg.total_points:
                self._reject(
                    FaultKind.INCOMPLETE_ARTIFACT,
                    "Adapter returned before completing the submitted scan grid.",
                    detail=(
                        f"expected_points={self.cfg.total_points}, "
                        f"actual_points={self.accepted_points}"
                    ),
                )
            # Completion, attempt invalidation, and terminal sink closure are a
            # single linearization point.  A retained sink can run entirely
            # before this decision (and therefore be included) or after it (and
            # therefore be rejected), never in an unobserved gap between them.
            self.active_attempt = None
            self.closed = True

    def close(self) -> None:
        with self.lock:
            self.closed = True
            self.active_attempt = None

    def begin_attempt(self, attempt: int) -> int:
        with self.lock:
            if self.closed or self.active_attempt is not None:
                raise RuntimeError("actual-work guard attempt state is invalid")
            self.raise_if_violated()
            self.active_attempt = attempt
            return self.accepted_points

    def transition_failed_attempt(self, attempt: int, *, retrying: bool) -> None:
        """Atomically retire a failed attempt or open exactly one retry epoch."""

        with self.lock:
            if self.active_attempt != attempt:
                raise RuntimeError("actual-work guard attempt state is invalid")
            self.active_attempt = None
            self.closed = not retrying
            if retrying:
                # Contract and publication faults are non-retryable and never
                # reach this branch.  Clear only an explicitly retryable fault
                # latched by a future guard extension.
                self.fault = None

    def latch_publication_failure(self, exc: Exception) -> None:
        """Make a callback failure durable across an adapter swallowing it."""

        if self.publication_failure is None:
            self.publication_failure = exc

    def _canonicalize_typed_telemetry(self, point: LivePoint) -> LivePoint:
        if (
            isinstance(point.y, bool)
            or not isinstance(point.y, (int, float))
            or not math.isfinite(float(point.y))
        ):
            self._reject(
                FaultKind.INVALID_MAPPING,
                "Adapter point y must be a finite numeric value.",
                detail=f"y={point.y!r}",
            )
        if (
            type(point.readout_qubits) is not tuple
            or any(type(qubit) is not int for qubit in point.readout_qubits)
            or type(point.per_qubit_counts) is not tuple
            or any(
                type(pair) is not tuple
                or len(pair) != 2
                or any(type(value) is not int for value in pair)
                for pair in point.per_qubit_counts
            )
            or type(point.per_qubit_photon_histograms) is not tuple
            or any(
                type(histogram) is not tuple
                or any(type(value) is not int for value in histogram)
                for histogram in point.per_qubit_photon_histograms
            )
            or (
                point.photon_count_threshold is not None
                and type(point.photon_count_threshold) is not int
            )
        ):
            self._reject(
                FaultKind.COUNT_MISMATCH,
                "Adapter point readout telemetry is not in its typed tuple form.",
                detail="readout telemetry type mismatch",
            )
        try:
            canonical = LivePoint(
                run_id=point.run_id,
                index=point.index,
                x=point.x,
                y=point.y,
                shots=point.shots,
                counts=point.counts,
                readout_qubits=point.readout_qubits,
                per_qubit_counts=point.per_qubit_counts,
                per_qubit_photon_histograms=point.per_qubit_photon_histograms,
                photon_count_threshold=point.photon_count_threshold,
            )
        except (TypeError, ValueError) as exc:
            self._reject(
                FaultKind.COUNT_MISMATCH,
                "Adapter point readout telemetry violates the LivePoint contract.",
                detail=str(exc),
            )
        if (
            self.max_photon_histogram_bins_per_qubit is not None
            and any(
                len(histogram) > self.max_photon_histogram_bins_per_qubit
                for histogram in canonical.per_qubit_photon_histograms
            )
        ):
            self._reject(
                FaultKind.COUNT_MISMATCH,
                "Adapter photon histogram exceeds the service reservation.",
                detail=(
                    "reserved_bins_per_qubit="
                    f"{self.max_photon_histogram_bins_per_qubit}"
                ),
            )
        return canonical

    def _validate_counts(self, point: LivePoint) -> None:
        counts = point.counts
        if type(counts) is not tuple:
            self._reject(
                FaultKind.COUNT_MISMATCH,
                "Adapter point must include typed computational-basis counts.",
                detail=f"counts_type={type(counts).__name__}",
            )
        if not counts:
            self._reject(
                FaultKind.COUNT_MISMATCH,
                "Adapter point must include typed computational-basis counts.",
                detail="counts_type=tuple, bins=0",
            )
        if any(type(value) is not int or value < 0 for value in counts):
            self._reject(
                FaultKind.COUNT_MISMATCH,
                "Adapter point counts must be non-negative integers.",
                detail=f"bins={len(counts)}",
            )
        if len(counts) & (len(counts) - 1):
            self._reject(
                FaultKind.COUNT_MISMATCH,
                "Adapter point counts are not a computational-basis shape.",
                detail=f"bins={len(counts)}",
            )
        if (
            self.max_count_bins_per_point is not None
            and len(counts) > self.max_count_bins_per_point
        ):
            self._reject(
                FaultKind.COUNT_MISMATCH,
                "Adapter point count shape exceeds the service reservation.",
                detail=(
                    f"reserved_bins={self.max_count_bins_per_point}, "
                    f"actual_bins={len(counts)}"
                ),
            )
        if (
            self.max_count_bins_per_point is not None
            and any(qubit not in self.cfg.qubits for qubit in point.readout_qubits)
        ):
            self._reject(
                FaultKind.COUNT_MISMATCH,
                "Adapter point readout qubits exceed the service reservation.",
                detail=(
                    f"declared_qubits={self.cfg.qubits}, "
                    f"actual_readout_qubits={point.readout_qubits}"
                ),
            )
        if point.readout_qubits:
            expected_bins = 1 << len(point.readout_qubits)
            if len(counts) != expected_bins:
                self._reject(
                    FaultKind.COUNT_MISMATCH,
                    "Adapter point count shape does not match its readout qubits.",
                    detail=f"expected {expected_bins} bins, got {len(counts)}",
                )
        if sum(counts) != self.cfg.shots:
            self._reject(
                FaultKind.COUNT_MISMATCH,
                "Adapter point counts do not sum to the submitted shots.",
                detail=f"expected {self.cfg.shots}, got {sum(counts)}",
            )

    def _validate_x(self, point: LivePoint) -> None:
        if isinstance(point.x, bool) or not isinstance(point.x, (int, float)):
            self._reject(
                FaultKind.COMPILER_MISMATCH,
                "Adapter point x is not a finite numeric scan coordinate.",
                detail=f"x_type={type(point.x).__name__}",
            )
        observed = float(point.x)
        expected = self._expected_x(point.index)
        if (
            not math.isfinite(observed)
            or not math.isfinite(expected)
            or not math.isclose(
                observed,
                expected,
                rel_tol=_SCAN_X_REL_TOL,
                abs_tol=_SCAN_X_ABS_TOL,
            )
        ):
            prior_expected = (
                self._expected_x(point.index - 1) if point.index > 0 else None
            )
            repeated_prior_coordinate = (
                prior_expected is not None
                and math.isfinite(prior_expected)
                and math.isclose(
                    observed,
                    prior_expected,
                    rel_tol=_SCAN_X_REL_TOL,
                    abs_tol=_SCAN_X_ABS_TOL,
                )
                and not math.isclose(
                    expected,
                    prior_expected,
                    rel_tol=_SCAN_X_REL_TOL,
                    abs_tol=_SCAN_X_ABS_TOL,
                )
            )
            self._reject(
                (
                    FaultKind.STALE_DATA
                    if repeated_prior_coordinate
                    else FaultKind.COMPILER_MISMATCH
                ),
                (
                    "Read back data that did not change since the previous run."
                    if repeated_prior_coordinate
                    else "Adapter point x does not match the submitted scan grid."
                ),
                detail=f"index={point.index}, expected {expected}, got {point.x!r}",
            )

    def _expected_x(self, index: int) -> float:
        first_axis = self.cfg.axes[0]
        trailing_points = self.cfg.total_points // first_axis.points
        first_axis_index = index // trailing_points
        if first_axis.points == 1:
            return float(first_axis.start)
        step = (float(first_axis.stop) - float(first_axis.start)) / (
            first_axis.points - 1
        )
        return float(first_axis.start) + step * first_axis_index

    def _reject(self, kind: FaultKind, message: str, *, detail: str) -> NoReturn:
        fault = Fault(
            kind=kind,
            user_message=message,
            suggested_action=(
                "Reject this run and repair the adapter before executing it again."
            ),
            detail=detail,
        )
        self.fault = fault
        raise fault


@dataclass
class RunContext:
    """一次執行的可觀測輸出。呼叫端用它接事件。"""

    run_id: RunId
    points: list[LivePoint] = field(default_factory=list)
    events: list[LifecycleEvent] = field(default_factory=list)
    preflight: dict[str, object] = field(default_factory=dict)


#: 擬合品質下限。
R_SQUARED_FLOOR = 0.90

#: 對比下限。低於這個值的「曲線」沒有可擬合的結構。
AMPLITUDE_FLOOR = 0.05

_MAX_FIT_PARAMETERS = 128
_MAX_FIT_PARAMETER_NAME = 128


def _canonicalize_fit(raw: object) -> dict[str, float]:
    """Validate analysis output before acceptance, evidence, or JSON storage."""

    if type(raw) is not dict or not raw:
        raise ValueError("analyzer must return a non-empty plain dict")
    if len(raw) > _MAX_FIT_PARAMETERS:
        raise ValueError(
            f"analyzer returned more than {_MAX_FIT_PARAMETERS} parameters"
        )
    canonical: dict[str, float] = {}
    for key, value in raw.items():
        if type(key) is not str or not key.strip() or len(key) > _MAX_FIT_PARAMETER_NAME:
            raise ValueError("fit parameter names must be non-empty bounded strings")
        if type(value) not in (int, float) or not math.isfinite(float(value)):
            raise ValueError(f"fit parameter {key!r} must be a finite number")
        canonical[key] = float(value)
    return canonical


def _default_acceptance(fit: dict[str, float]) -> Acceptance:
    """R² 不是唯一的閘。

    第二條規則來自一個真的踩到的情形：一條**完全平**的曲線
    （例如讀出鏈與量子態無關時）會讓 R² = 1.0——因為殘差是零，
    而總變異也是零。單看 R²，「資料裡什麼都沒有」與「擬得非常好」
    長得一模一樣，然後結果會被標成 accepted。

    所以擬合模型只要報了 ``amplitude``，它就必須通過對比下限。
    這是 fail-closed：報不出對比的擬合不算通過，不是「暫時通過」。
    """
    reasons: list[str] = []

    r2 = fit.get("r_squared", 0.0)
    if r2 < R_SQUARED_FLOOR:
        reasons.append(f"fit r_squared {r2:.4f} below floor {R_SQUARED_FLOOR}")

    if "amplitude" in fit and abs(fit["amplitude"]) < AMPLITUDE_FLOOR:
        reasons.append(
            f"fit is degenerate: amplitude {fit['amplitude']:.4f} below floor "
            f"{AMPLITUDE_FLOOR} (a flat curve fits any model perfectly)"
        )

    return Acceptance(
        rule_id="fit_quality_v1",
        rule_version=2,
        accepted=not reasons,
        reasons=tuple(reasons),
    )


class Pipeline:
    """編排器。

    ``cancel`` 是一個由呼叫端控制的旗標函式：回傳 True 時，執行會在
    下一個點之後乾淨地停止，並留下 partial 證據。
    """

    def __init__(
        self,
        adapter: ExecutionAdapter,
        *,
        now: Callable[[], str],
        analyzer: Analyzer,
        analysis_version: str,
        source_commit: str,
        adapter_implementation: str | None = None,
        adapter_identity_sha256: str | None = None,
        dirty: bool = False,
        capabilities: DeviceCapabilities | None = None,
        acceptance_rule: AcceptanceRule = _default_acceptance,
        retry: RetryPolicy = RetryPolicy(),
        on_point: Callable[[LivePoint], None] | None = None,
        on_event: Callable[[LifecycleEvent], None] | None = None,
        cancel: Callable[[], bool] | None = None,
        raw_writer: ArtifactWriter | None = None,
        calibration_refs: tuple[CalibrationRef, ...] = (),
        now_s: Callable[[], float] | None = None,
        approval_token: ApprovalToken | None = None,
        approval_plan_sha256: str | None = None,
        on_control: ControlSink | None = None,
        hardware_authority: object | None = None,
        on_hardware_unsafe: UnsafeHardwareSink | None = None,
        observability: ObservabilityHub | None = None,
        observation_context: ObservationContext | None = None,
        max_count_bins_per_point: int | None = None,
        max_photon_histogram_bins_per_qubit: int | None = None,
    ) -> None:
        if max_count_bins_per_point is not None and (
            type(max_count_bins_per_point) is not int
            or max_count_bins_per_point <= 0
        ):
            raise ValueError("max_count_bins_per_point must be a positive integer")
        if max_photon_histogram_bins_per_qubit is not None and (
            type(max_photon_histogram_bins_per_qubit) is not int
            or max_photon_histogram_bins_per_qubit <= 0
            or max_photon_histogram_bins_per_qubit > 4_096
        ):
            raise ValueError(
                "max_photon_histogram_bins_per_qubit must be an integer from 1 to 4096"
            )
        self._adapter = adapter
        self._adapter_retry_before_first_point = (
            adapter.retry_before_first_point
            if isinstance(adapter, RetryControlledExecutionAdapter)
            else True
        )
        if type(self._adapter_retry_before_first_point) is not bool:
            raise TypeError("adapter retry_before_first_point must be bool")
        self._now = now
        self._analyzer = analyzer
        self._analysis_version = analysis_version
        self._source_commit = source_commit
        self._adapter_implementation = adapter_implementation
        self._adapter_identity_sha256 = adapter_identity_sha256
        self._dirty = dirty
        self._caps = capabilities
        self._acceptance_rule = acceptance_rule
        self._retry = retry
        self._on_point = on_point
        self._on_event = on_event
        self._cancel = cancel or (lambda: False)
        # 原始資料的落盤由呼叫端注入。core 自己不碰檔案系統——
        # 這是「core 不做 I/O」這條規則能被架構測試檢查的前提。
        self._raw_writer = raw_writer
        self._calibration_refs = calibration_refs
        self._now_s = now_s
        self._approval_token = approval_token
        self._approval_plan_sha256 = approval_plan_sha256
        self._on_control = on_control
        self._hardware_authority = hardware_authority
        self._on_hardware_unsafe = on_hardware_unsafe
        self._observability = observability
        self._observation_context = observation_context
        self._max_count_bins_per_point = max_count_bins_per_point
        self._max_photon_histogram_bins_per_qubit = (
            max_photon_histogram_bins_per_qubit
        )

    def _span(
        self,
        operation: str,
        *,
        component: str,
        attributes: dict[str, object] | None = None,
    ):
        if self._observability is None:
            return nullcontext()
        explicit_context = (
            None
            if self._observability.current_context() is not None
            else self._observation_context
        )
        return self._observability.span(
            operation,
            component=component,
            context=explicit_context,
            attributes=attributes,
        )

    def run(self, cfg: RunConfig, *, run_id: RunId | None = None) -> RunResult:
        run_id = run_id or RunId.mint(cfg.label, now=self._now())
        ctx = RunContext(run_id=run_id)

        def emit(event: LifecycleEvent) -> None:
            ctx.events.append(event)
            if self._on_event is not None:
                self._on_event(event)

        lifecycle = RunLifecycle(run_id, sink=emit)
        terminal = TerminalState.FAILED
        fault: Fault | None = None
        fit: dict[str, float] = {}
        hardware_admission: HardwareAdmission | None = None

        try:
            lifecycle.to(Phase.PREPARING)
            if self._hardware_authority is not None:
                if self._now_s is None:
                    raise Fault(
                        kind=FaultKind.CONFIG,
                        user_message=(
                            "Hardware execution requires an injected trusted current-time source."
                        ),
                        suggested_action="Inject now_s and run hardware preflight again.",
                    )
                if self._on_hardware_unsafe is None:
                    raise Fault(
                        kind=FaultKind.CONFIG,
                        user_message=(
                            "Physical execution requires a persistent unsafe-state latch."
                        ),
                        suggested_action="Use HardwareControlPlane to start physical execution.",
                    )
                with self._span(
                    "preflight",
                    component="pipeline",
                    attributes={"adapter": self._adapter.name, "lane": "physical"},
                ):
                    hardware_admission = _consume_hardware_execution_authority(
                        self._hardware_authority,
                        adapter=self._adapter,
                        cfg=cfg,
                        now_s=self._now_s,
                    )
                report = hardware_admission.preflight
                if self._on_control is not None:
                    self._on_control(
                        "hardware_readiness", hardware_admission.readiness.to_dict(),
                    )
            elif self._adapter.capability.synthetic:
                with self._span(
                    "preflight",
                    component="pipeline",
                    attributes={"adapter": self._adapter.name, "lane": "synthetic"},
                ):
                    report = preflight_mod.run_all(cfg, self._caps)
            else:
                raise Fault(
                    kind=FaultKind.CONFIG,
                    user_message=(
                        "Physical execution requires an internal one-shot authority from "
                        "HardwareControlPlane."
                    ),
                    suggested_action="Use the authenticated prepare/approve/start control path.",
                )
            ctx.preflight = report.to_dict()
            lifecycle.to(Phase.PREPARED)

            with self._span("admission", component="pipeline"):
                self._consume_approval_if_required()
            lifecycle.to(Phase.RUNNING)
            if hardware_admission is None:
                cancelled = self._execute(cfg, ctx, allow_retry=True)
            else:
                # From this assignment onward the hardware execution path has
                # started.  Every exit, including BaseException unwinding, must
                # request a safe state.  A failed safe-state report overrides a
                # nominal execution result and makes the run fail closed.
                hardware_started = True
                try:
                    cancelled = self._execute(cfg, ctx, allow_retry=False)
                finally:
                    if hardware_started:
                        self._return_hardware_to_safe_state(
                            hardware_admission.adapter,
                            hardware_admission.capabilities.device_id,
                        )
            if cancelled:
                terminal = TerminalState.INTERRUPTED
                fault = Fault(
                    kind=FaultKind.STOPPED,
                    user_message="Run was cancelled; partial results were saved.",
                    suggested_action="Resubmit if you want the remaining points.",
                )
            else:
                terminal = TerminalState.COMPLETED
        except Fault as exc:
            fault = exc
            terminal = TerminalState.INTERRUPTED if exc.kind is FaultKind.STOPPED else TerminalState.FAILED
        except Exception as exc:  # noqa: BLE001 —— 任何未預期例外都要收斂成有分類的失敗
            fault = Fault(
                kind=FaultKind.INFRA,
                user_message=f"Unexpected error while running: {exc}",
                suggested_action="Retry once; if it repeats, capture the detail and file it.",
                detail=repr(exc),
            )
            terminal = TerminalState.FAILED
        finally:
            # 這個區塊必須執行，否則被中斷的執行不會留下證據。
            if ctx.points and terminal is not TerminalState.FAILED:
                xs = [p.x for p in ctx.points]
                ys = [p.y for p in ctx.points]
                try:
                    with self._span(
                        "analyze",
                        component="pipeline",
                        attributes={"points": len(ctx.points)},
                    ):
                        fit = _canonicalize_fit(self._analyzer(xs, ys))
                except Exception as exc:  # noqa: BLE001
                    fit = {}
                    if terminal is TerminalState.COMPLETED:
                        terminal = TerminalState.FAILED
                    if fault is None:
                        fault = Fault(
                            kind=FaultKind.FIT_FAILED,
                            user_message=f"Analysis failed: {exc}",
                            suggested_action="Fitting the same data again cannot help; check the data first.",
                            detail=repr(exc),
                        )
            lifecycle.settle(terminal, fault=fault.to_dict() if fault else None)

        acceptance = self._acceptance_rule(fit) if fit else Acceptance(
            rule_id="fit_quality_v1",
            rule_version=2,
            accepted=False,
            reasons=(fault.user_message if fault else "no fit was produced",),
        )

        raw_artifact: Artifact | None = None
        if self._raw_writer is not None and ctx.points:
            raw_artifact = self._raw_writer(run_id, ctx.points)

        cap = (
            hardware_admission.adapter_capability
            if hardware_admission is not None else self._adapter.capability
        )
        claim_level = cap.max_claim_level
        extra_limits = cap.extra_limits
        if not cap.synthetic:
            claim_level = min(claim_level, ClaimLevel.IMPLEMENTED)
            extra_limits = (*extra_limits, _UNISSUED_HARDWARE_EVIDENCE_LIMIT)
        provenance = Provenance(
            source_commit=self._source_commit,
            dirty=self._dirty,
            effective_config_sha256=cfg.sha256(),
            profile_id=cfg.profile_id,
            profile_sha256=cfg.sha256(),
            analysis_version=self._analysis_version,
            seed=cfg.seed,
            calibration=self._calibration_refs,
        )
        with self._span("evidence", component="pipeline"):
            bundle = build_bundle(
                run_id=run_id,
                claim_level=claim_level,
                adapter=self._adapter.name,
                adapter_implementation=self._adapter_implementation,
                adapter_identity_sha256=self._adapter_identity_sha256,
                max_claim_level=cap.max_claim_level,
                provenance=provenance,
                terminal_state=terminal,
                synthetic=cap.synthetic,
                acceptance=acceptance,
                raw_data=raw_artifact,
                artifacts=(raw_artifact,) if raw_artifact else (),
                metrics={
                    "completed_points": float(len(ctx.points)),
                    "total_points": float(cfg.total_points),
                    **{k: float(v) for k, v in fit.items()},
                },
                # lane 自己宣告的盲點。core 不知道也不該知道有哪些 lane，
                # 但它可以把 lane 帶來的限制原樣接進證據包。
                extra_limits=extra_limits,
            )
        return RunResult(
            run_id=run_id,
            terminal_state=terminal,
            completed_points=len(ctx.points),
            total_points=cfg.total_points,
            evidence=bundle,
            fit=fit,
        )

    def _consume_approval_if_required(self) -> None:
        if (
            not self._adapter.capability.synthetic
            or not self._adapter.capability.requires_human_approval
        ):
            return
        if self._approval_token is None or self._approval_plan_sha256 is None:
            raise Fault(
                kind=FaultKind.CONFIG,
                user_message="This adapter requires a plan-bound, single-use approval token.",
                suggested_action="Obtain approval for this exact plan and resubmit.",
            )
        try:
            self._approval_token.consume(self._approval_plan_sha256)
        except Exception as exc:  # AdmissionError; keep the control boundary fail-closed.
            raise Fault(
                kind=FaultKind.CONFIG,
                user_message=f"Hardware approval was rejected: {exc}",
                suggested_action="Obtain a new approval token for this exact plan.",
                detail=repr(exc),
            ) from exc

    def _return_hardware_to_safe_state(
        self,
        hardware: HardwareExecutionAdapter,
        device_id: str,
    ) -> None:
        try:
            report = hardware.safe_state("pipeline execution finalized")
        except Exception as exc:  # noqa: BLE001
            latch_error = self._latch_unsafe_hardware(
                f"safe-state request raised {type(exc).__name__}: {exc}"
            )
            if self._on_control is not None:
                self._on_control(
                    "hardware_safe_state",
                    {
                        "adapter": hardware.name,
                        "device_id": device_id,
                        "error": repr(exc),
                        "persistent_inhibit_latched": latch_error is None,
                        "inhibit_error": latch_error,
                    },
                )
            raise Fault(
                kind=FaultKind.INFRA,
                user_message=f"Hardware safe-state request failed: {exc}",
                suggested_action="Keep the device inhibited and require operator recovery.",
                detail=repr(exc),
            ) from exc
        if not isinstance(report, HardwareStopReport):
            latch_error = self._latch_unsafe_hardware(
                "safe-state request returned an invalid report type"
            )
            if self._on_control is not None:
                self._on_control(
                    "hardware_safe_state",
                    {
                        "adapter": hardware.name,
                        "device_id": device_id,
                        "report_type": type(report).__name__,
                        "persistent_inhibit_latched": latch_error is None,
                        "inhibit_error": latch_error,
                    },
                )
            raise Fault(
                kind=FaultKind.INFRA,
                user_message="Hardware safe-state did not return a HardwareStopReport.",
                suggested_action="Keep the device inhibited and repair the adapter contract.",
            )
        identity_matches = (
            report.adapter == hardware.name
            and report.device_id == device_id
        )
        if not identity_matches or not report.inhibited or not report.safe_state_confirmed:
            latch_error = self._latch_unsafe_hardware(
                "safe-state report did not conclusively confirm the admitted device is inhibited"
            )
            if self._on_control is not None:
                self._on_control(
                    "hardware_safe_state",
                    report.to_dict() | {
                        "persistent_inhibit_latched": latch_error is None,
                        "inhibit_error": latch_error,
                    },
                )
            raise Fault(
                kind=FaultKind.INFRA,
                user_message="Hardware safe state was not conclusively confirmed.",
                suggested_action="Keep the device inhibited and require operator recovery.",
                detail=repr(report.to_dict()),
            )
        if self._on_control is not None:
            self._on_control("hardware_safe_state", report.to_dict())

    def _latch_unsafe_hardware(self, reason: str) -> str | None:
        """Latch before reporting unsafe completion; return only latch failures."""

        if self._on_hardware_unsafe is None:
            return "persistent unsafe-state latch callback is missing"
        try:
            self._on_hardware_unsafe(reason)
        except Exception as exc:  # noqa: BLE001 - lease owner must see latch failure
            return f"{type(exc).__name__}: {exc}"
        return None

    def _execute(self, cfg: RunConfig, ctx: RunContext, *, allow_retry: bool) -> bool:
        """回傳是否被取消。"""
        # Physical START registers its handle before the launch gate opens.
        # Recheck cancellation at the final core boundary so an inhibit that
        # raced with registration cannot reach adapter.execute().
        if self._cancel():
            return True
        cancelled = False
        work_guard = _ActualWorkGuard(
            cfg=cfg,
            run_id=ctx.run_id,
            max_count_bins_per_point=self._max_count_bins_per_point,
            max_photon_histogram_bins_per_qubit=(
                self._max_photon_histogram_bins_per_qubit
            ),
        )

        def sink_for_attempt(attempt: int):
            def sink(point: LivePoint) -> bool:
                nonlocal cancelled
                # One lock linearizes concurrent plug-in callbacks with retry
                # turnover and terminal close. Validation, durable publication,
                # and evidence append are therefore one ordered operation.
                with work_guard.lock:
                    canonical = work_guard.validate_and_account(
                        point, attempt=attempt,
                    )
                    if self._on_point is not None:
                        try:
                            self._on_point(canonical)
                        except BaseException as exc:
                            # Persistence is part of the execution boundary.  A
                            # plug-in that catches BaseException must not turn a
                            # failed durable write into a completed run.
                            publication_failure: Exception
                            if isinstance(exc, Exception):
                                publication_failure = exc
                            else:
                                publication_failure = Fault(
                                    kind=FaultKind.INFRA,
                                    user_message=(
                                        "Point publication failed at the durable "
                                        "execution boundary."
                                    ),
                                    suggested_action=(
                                        "Reconcile persistence before retrying this run."
                                    ),
                                    detail=f"{type(exc).__name__}: {exc}",
                                )
                            work_guard.latch_publication_failure(
                                publication_failure,
                            )
                            if publication_failure is exc:
                                raise
                            raise publication_failure from exc
                    # The injected sink is where the service durably records a point.
                    # Only count it after that callback succeeds; otherwise evidence
                    # would claim a point that neither persistence nor observers saw.
                    ctx.points.append(canonical)
                    if self._cancel():
                        cancelled = True
                        return False
                    return True

            wrapped = _PipelinePointSink(sink, self._cancel)
            assert isinstance(wrapped, CancellationAwarePointSink)
            return wrapped

        attempt = 0
        try:
            while True:
                if self._cancel():
                    return True
                attempt += 1
                points_before_attempt = work_guard.begin_attempt(attempt)
                try:
                    with self._span(
                        "execute",
                        component="adapter",
                        attributes={"adapter": self._adapter.name, "attempt": attempt},
                    ):
                        self._adapter.execute(
                            cfg,
                            ctx.run_id,
                            sink_for_attempt(attempt),
                        )
                    work_guard.finish_attempt(attempt, cancelled=cancelled)
                    return cancelled
                except BaseException as exc:
                    with work_guard.lock:
                        emitted_work = (
                            work_guard.accepted_points > points_before_attempt
                        )
                        effective: BaseException = (
                            work_guard.fault
                            or work_guard.publication_failure
                            or exc
                        )
                        retrying = (
                            allow_retry
                            and self._adapter_retry_before_first_point
                            and not emitted_work
                            and isinstance(effective, Fault)
                            and self._retry.should_retry(effective, attempt)
                        )
                        work_guard.transition_failed_attempt(
                            attempt, retrying=retrying,
                        )
                    if retrying:
                        continue
                    raise effective
        finally:
            work_guard.close()
