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
    CalibrationRef,
    DeviceCapabilities,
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
from .lifecycle import Phase, RunLifecycle
from .ports import ExecutionAdapter

#: 分析器：吃 (x 值, y 值) 回傳擬合參數。純函式，不碰 I/O。
Analyzer = Callable[[list[float], list[float]], dict[str, float]]
#: 驗收規則：吃擬合結果回傳 Acceptance。
AcceptanceRule = Callable[[dict[str, float]], Acceptance]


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

        try:
            lifecycle.to(Phase.PREPARING)
            report = preflight_mod.run_all(cfg, self._caps)
            ctx.preflight = report.to_dict()
            lifecycle.to(Phase.PREPARED)

            lifecycle.to(Phase.RUNNING)
            cancelled = self._execute(cfg, ctx)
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

        cap = self._adapter.capability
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
            claim_level=cap.max_claim_level,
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
            extra_limits=cap.extra_limits,
        )
        return RunResult(
            run_id=run_id,
            terminal_state=terminal,
            completed_points=len(ctx.points),
            total_points=cfg.total_points,
            evidence=bundle,
            fit=fit,
        )

    def _execute(self, cfg: RunConfig, ctx: RunContext) -> bool:
        """回傳是否被取消。"""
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
            ctx.points.append(point)
            if self._on_point is not None:
                self._on_point(point)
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
                if self._retry.should_retry(exc, attempt):
                    ctx.points.clear()
                    continue
                raise
