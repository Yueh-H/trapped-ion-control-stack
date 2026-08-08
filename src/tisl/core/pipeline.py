"""執行編排。

    validate → preflight → admit → execute → analyze → accept → record

**所有 lane 走同一條 pipeline。** CLI、服務、批次都呼叫這裡；
模擬與（假想的）真硬體之間，唯一的差別是傳進來的 adapter。

這不是為了漂亮。它的意義是：當你說「模擬驗證過這條路徑」時，
那條路徑真的就是硬體會走的那條，只有末端的 adapter 不同。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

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
from . import preflight as preflight_mod
from .evidence import build_bundle
from .faults import Fault, FaultKind, RetryPolicy
from .hardware import HardwareAdmission, _consume_hardware_execution_authority
from .lifecycle import Phase, RunLifecycle
from .ports import ExecutionAdapter, HardwareExecutionAdapter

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
        dirty: bool = False,
        capabilities: DeviceCapabilities | None = None,
        acceptance_rule: AcceptanceRule = _default_acceptance,
        retry: RetryPolicy = RetryPolicy(),
        on_point: Callable[[LivePoint], None] | None = None,
        on_event: Callable[[LifecycleEvent], None] | None = None,
        cancel: Callable[[], bool] | None = None,
        raw_writer: Callable[[RunId, list[LivePoint]], Artifact] | None = None,
        calibration_refs: tuple[CalibrationRef, ...] = (),
        now_s: Callable[[], float] | None = None,
        approval_token: ApprovalToken | None = None,
        approval_plan_sha256: str | None = None,
        on_control: ControlSink | None = None,
        hardware_authority: object | None = None,
        on_hardware_unsafe: UnsafeHardwareSink | None = None,
    ) -> None:
        self._adapter = adapter
        self._now = now
        self._analyzer = analyzer
        self._analysis_version = analysis_version
        self._source_commit = source_commit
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
                    fit = self._analyzer(xs, ys)
                except Exception as exc:  # noqa: BLE001
                    fit = {}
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
        bundle = build_bundle(
            run_id=run_id,
            claim_level=claim_level,
            adapter=self._adapter.name,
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

        def sink(point: LivePoint) -> bool:
            nonlocal cancelled
            if str(point.run_id) != str(ctx.run_id):
                # adapter 送來一個屬於別次執行的點。這在正確的 adapter 裡不會發生，
                # 但如果發生了，我們寧可大聲失敗也不要靜默接受。
                raise Fault(
                    kind=FaultKind.STALE_DATA,
                    user_message="Adapter emitted a point belonging to a different run.",
                    suggested_action="This is an adapter bug; do not trust this run's data.",
                    detail=f"expected {ctx.run_id}, got {point.run_id}",
                )
            if self._on_point is not None:
                self._on_point(point)
            # The injected sink is where the service durably records a point.
            # Only count it after that callback succeeds; otherwise evidence
            # would claim a point that neither persistence nor observers saw.
            ctx.points.append(point)
            if self._cancel():
                cancelled = True
                return False
            return True

        attempt = 0
        while True:
            attempt += 1
            try:
                self._adapter.execute(cfg, ctx.run_id, sink)
                return cancelled
            except Fault as exc:
                if allow_retry and self._retry.should_retry(exc, attempt):
                    ctx.points.clear()
                    continue
                raise
