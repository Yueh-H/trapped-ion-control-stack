"""The Pipeline validates actual adapter work before publishing it."""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from tisl.adapters.subprocess_script import SubprocessScriptAdapter
from tisl.contracts import (
    AdapterCapability,
    ClaimLevel,
    LivePoint,
    RunConfig,
    RunId,
    ScanAxis,
    ScriptLimits,
    ScriptSpec,
    TerminalState,
)
from tisl.core import Fault, FaultKind, Pipeline, RetryPolicy


NOW = "20260808-180000"
SUBPROCESS_WORKER = (
    Path(__file__).parents[1] / "fixtures" / "subprocess_script_worker.py"
)


def config(**overrides: object) -> RunConfig:
    values: dict[str, object] = {
        "profile_id": "work-guard",
        "adapter": "scripted",
        "axes": (ScanAxis("raman", "time", 0.0, 1.0, 2),),
        "shots": 10,
        "qubits": (0,),
        "seed": 1,
        "analysis": "test",
        "label": "work-guard",
    }
    values.update(overrides)
    return RunConfig(**values)  # type: ignore[arg-type]


Script = Callable[[RunConfig, RunId, Callable[[LivePoint], bool], int], None]


class ScriptedAdapter:
    name = "scripted"
    capability = AdapterCapability(
        adapter=name,
        max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
        requires_human_approval=False,
        synthetic=True,
    )

    def __init__(self, script: Script) -> None:
        self._script = script
        self.calls = 0

    def execute(self, cfg, run_id, sink) -> None:
        self.calls += 1
        self._script(cfg, run_id, sink, self.calls)


def run_pipeline(
    adapter: ScriptedAdapter | SubprocessScriptAdapter,
    cfg: RunConfig,
    *,
    on_point: Callable[[LivePoint], None] | None = None,
    retry: RetryPolicy = RetryPolicy(),
    cancel: Callable[[], bool] | None = None,
    max_count_bins_per_point: int | None = None,
    max_photon_histogram_bins_per_qubit: int | None = None,
    analyzer: Callable[[list[float], list[float]], object] | None = None,
    analyzer_supports_nd: bool = False,
):
    return Pipeline(
        adapter,
        now=lambda: NOW,
        analyzer=analyzer or (lambda _xs, _ys: {"r_squared": 1.0}),
        analysis_version="test-v1",
        source_commit="0" * 40,
        on_point=on_point,
        retry=retry,
        cancel=cancel,
        max_count_bins_per_point=max_count_bins_per_point,
        max_photon_histogram_bins_per_qubit=(
            max_photon_histogram_bins_per_qubit
        ),
        analyzer_supports_nd=analyzer_supports_nd,
    ).run(cfg)


def subprocess_adapter(script_id: str, **limits: object) -> SubprocessScriptAdapter:
    return SubprocessScriptAdapter(
        ScriptSpec(
            script_id=script_id,
            argv=(sys.executable, str(SUBPROCESS_WORKER)),
            cwd=str(SUBPROCESS_WORKER.parent),
            env=(("PYTHONIOENCODING", "utf-8"),),
            limits=ScriptLimits(**limits),
        )
    )


def point(
    run_id: RunId,
    *,
    index: int = 0,
    x: float = 0.0,
    shots: int = 10,
    counts: tuple[int, ...] = (5, 5),
    readout_qubits: tuple[int, ...] = (),
    per_qubit_counts: tuple[tuple[int, int], ...] = (),
    per_qubit_photon_histograms: tuple[tuple[int, ...], ...] = (),
    coordinates: tuple[float, ...] = (),
    axis_addresses: tuple[str, ...] = (),
) -> LivePoint:
    return LivePoint(
        run_id=run_id,
        index=index,
        x=x,
        y=0.5,
        shots=shots,
        counts=counts,
        readout_qubits=readout_qubits,
        per_qubit_counts=per_qubit_counts,
        per_qubit_photon_histograms=per_qubit_photon_histograms,
        coordinates=coordinates,
        axis_addresses=axis_addresses,
    )


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("foreign_run", "different run"),
        ("skipped_index", "out-of-order"),
        ("over_budget", "point budget"),
        ("wrong_shots", "shots do not match"),
        ("empty_counts", "must include typed"),
        ("wrong_counts_type", "must include typed"),
        ("wrong_count_sum", "do not sum"),
        ("wrong_count_shape", "computational-basis shape"),
        ("wrong_x", "does not match the submitted scan grid"),
    ],
)
def test_invalid_actual_work_is_rejected_before_on_point(case: str, message: str) -> None:
    observed: list[LivePoint] = []

    def script(cfg, run_id, sink, _attempt) -> None:
        emitted = point(run_id)
        if case == "foreign_run":
            emitted = point(RunId("20260808-180000-foreign-cafe"))
        elif case == "skipped_index":
            emitted = point(run_id, index=1, x=1.0)
        elif case == "over_budget":
            emitted = point(run_id, index=cfg.total_points, x=1.0)
        elif case == "wrong_shots":
            emitted = point(run_id, shots=9, counts=(4, 5))
        elif case == "empty_counts":
            emitted = point(run_id, counts=())
        elif case == "wrong_counts_type":
            object.__setattr__(emitted, "counts", [5, 5])
        elif case == "wrong_count_sum":
            object.__setattr__(emitted, "counts", (4, 4))
        elif case == "wrong_count_shape":
            object.__setattr__(emitted, "counts", (2, 3, 5))
        elif case == "wrong_x":
            emitted = point(run_id, x=0.25)
        sink(emitted)

    result = run_pipeline(ScriptedAdapter(script), config(), on_point=observed.append)

    assert result.terminal_state is TerminalState.FAILED
    assert result.completed_points == 0
    assert observed == []
    assert result.evidence.acceptance is not None
    assert message in result.evidence.acceptance.reasons[0]


def test_duplicate_point_is_rejected_without_republishing_it() -> None:
    observed: list[LivePoint] = []

    def script(_cfg, run_id, sink, _attempt) -> None:
        sink(point(run_id))
        sink(point(run_id))

    result = run_pipeline(ScriptedAdapter(script), config(), on_point=observed.append)

    assert result.terminal_state is TerminalState.FAILED
    assert result.completed_points == 1
    assert [item.index for item in observed] == [0]


@pytest.mark.parametrize("emitted_points", [0, 1])
def test_normal_adapter_return_requires_the_complete_scan_grid(
    emitted_points: int,
) -> None:
    def script(_cfg, run_id, sink, _attempt) -> None:
        if emitted_points:
            sink(point(run_id))

    adapter = ScriptedAdapter(script)
    result = run_pipeline(adapter, config())

    assert result.terminal_state is TerminalState.FAILED
    assert result.completed_points == emitted_points
    assert result.evidence.acceptance is not None
    assert "completing the submitted scan grid" in result.evidence.acceptance.reasons[0]
    # A missing point does not prove the adapter performed no external side
    # effect, so normal-return contract failures are never replayed.
    assert adapter.calls == 1


def test_shared_pipeline_rejects_unconsumed_or_conflicting_program_bindings() -> None:
    def script(_cfg, _run_id, _sink, _attempt) -> None:
        raise AssertionError("adapter execution must not start")

    unconsumed = ScriptedAdapter(script)
    result = run_pipeline(
        unconsumed,
        config(extras={"qasm": "qubit[1] q;"}),
    )
    assert result.terminal_state is TerminalState.FAILED
    assert unconsumed.calls == 0
    assert "does not accept program kind" in result.evidence.acceptance.reasons[0]

    conflicting = ScriptedAdapter(script)
    result = run_pipeline(
        conflicting,
        config(extras={
            "qasm": "qubit[1] q;",
            "backend_ref": "approved-program",
        }),
    )
    assert result.terminal_state is TerminalState.FAILED
    assert conflicting.calls == 0
    assert "conflicting program bindings" in result.evidence.acceptance.reasons[0]


def test_multi_axis_grid_uses_product_order_and_allows_typed_readout_subset() -> None:
    cfg = config(
        axes=(
            ScanAxis("raman", "time", 0.0, 1.0, 2),
            ScanAxis("raman", "phase", -1.0, 1.0, 3),
        ),
        qubits=(0, 1),
        analysis="snapshot",
    )

    def script(_cfg, run_id, sink, _attempt) -> None:
        coordinates = (
            (0.0, -1.0),
            (0.0, 0.0),
            (0.0, 1.0),
            (1.0, -1.0),
            (1.0, 0.0),
            (1.0, 1.0),
        )
        for index, values in enumerate(coordinates):
            assert sink(
                point(
                    run_id,
                    index=index,
                    x=values[0],
                    readout_qubits=(0,),
                    per_qubit_counts=((5, 5),),
                    coordinates=values,
                    axis_addresses=("raman.time", "raman.phase"),
                )
            )

    result = run_pipeline(
        ScriptedAdapter(script), cfg, analyzer_supports_nd=True,
    )

    assert result.terminal_state is TerminalState.COMPLETED
    assert result.completed_points == cfg.total_points == 6


@pytest.mark.parametrize("case", ["missing", "wrong_second_axis"])
def test_multi_axis_grid_requires_independent_complete_coordinates(case: str) -> None:
    cfg = config(
        axes=(
            ScanAxis("raman", "time", 0.0, 1.0, 2),
            ScanAxis("raman", "phase", -1.0, 1.0, 3),
        ),
        analysis="snapshot",
    )

    def script(_cfg, run_id, sink, _attempt) -> None:
        if case == "missing":
            sink(point(run_id))
        else:
            sink(
                point(
                    run_id,
                    coordinates=(0.0, 0.0),
                    axis_addresses=("raman.time", "raman.phase"),
                )
            )

    result = run_pipeline(
        ScriptedAdapter(script), cfg, analyzer_supports_nd=True,
    )

    assert result.terminal_state is TerminalState.FAILED
    assert result.completed_points == 0
    reason = result.evidence.acceptance.reasons[0]
    assert (
        "axis addresses" in reason
        if case == "missing"
        else "coordinate does not match" in reason
    )


def test_readout_qubits_must_fit_the_reserved_operation_qubit_selection() -> None:
    """A backend may not silently publish readout outside the reserved qubits."""

    def script(_cfg, run_id, sink, _attempt) -> None:
        sink(
            point(
                run_id,
                counts=(3, 2, 2, 3),
                readout_qubits=(0, 1),
                per_qubit_counts=((5, 5), (5, 5)),
            )
        )

    result = run_pipeline(
        ScriptedAdapter(script),
        config(axes=(ScanAxis("raman", "time", 0.0, 0.0, 1),)),
    )

    assert result.terminal_state is TerminalState.FAILED
    assert result.completed_points == 0
    assert "readout qubits exceed" in result.evidence.acceptance.reasons[0]


def test_service_dense_shape_reservation_caps_plugin_output_before_publication() -> None:
    observed: list[LivePoint] = []

    def script(_cfg, run_id, sink, _attempt) -> None:
        sink(
            point(
                run_id,
                counts=(3, 2, 2, 3),
                readout_qubits=(0, 1),
                per_qubit_counts=((5, 5), (5, 5)),
            )
        )

    result = run_pipeline(
        ScriptedAdapter(script),
        config(axes=(ScanAxis("raman", "time", 0.0, 0.0, 1),)),
        on_point=observed.append,
        max_count_bins_per_point=2,
    )

    assert result.terminal_state is TerminalState.FAILED
    assert result.completed_points == 0
    assert observed == []
    assert result.evidence.acceptance is not None
    assert "service reservation" in result.evidence.acceptance.reasons[0]


def test_service_readout_identity_must_be_declared_by_run_config() -> None:
    observed: list[LivePoint] = []

    def script(_cfg, run_id, sink, _attempt) -> None:
        sink(
            point(
                run_id,
                readout_qubits=(1,),
                per_qubit_counts=((5, 5),),
            )
        )

    result = run_pipeline(
        ScriptedAdapter(script),
        config(),
        on_point=observed.append,
        max_count_bins_per_point=2,
    )

    assert result.terminal_state is TerminalState.FAILED
    assert result.completed_points == 0
    assert observed == []
    assert result.evidence.acceptance is not None
    assert "readout qubits exceed" in result.evidence.acceptance.reasons[0]


def test_service_photon_histogram_reservation_caps_plugin_output() -> None:
    observed: list[LivePoint] = []

    def script(_cfg, run_id, sink, _attempt) -> None:
        sink(
            point(
                run_id,
                readout_qubits=(0,),
                per_qubit_counts=((5, 5),),
                per_qubit_photon_histograms=((10,) + (0,) * 64,),
            )
        )

    result = run_pipeline(
        ScriptedAdapter(script),
        config(axes=(ScanAxis("raman", "time", 0.0, 0.0, 1),)),
        on_point=observed.append,
        max_count_bins_per_point=2,
        max_photon_histogram_bins_per_qubit=64,
    )

    assert result.terminal_state is TerminalState.FAILED
    assert result.completed_points == 0
    assert observed == []
    assert result.evidence.acceptance is not None
    assert "photon histogram exceeds" in result.evidence.acceptance.reasons[0]


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("nan_y", "finite numeric"),
        ("bad_marginal", "LivePoint contract"),
        ("bad_photon", "LivePoint contract"),
        ("bad_threshold", "LivePoint contract"),
    ],
)
def test_mutated_typed_readout_fields_are_revalidated_before_publication(
    case: str,
    message: str,
) -> None:
    observed: list[LivePoint] = []

    def script(_cfg, run_id, sink, _attempt) -> None:
        emitted = point(
            run_id,
            readout_qubits=(0,),
            per_qubit_counts=((5, 5),),
        )
        if case == "nan_y":
            object.__setattr__(emitted, "y", float("nan"))
        elif case == "bad_marginal":
            object.__setattr__(emitted, "per_qubit_counts", ((9, 9),))
        elif case == "bad_photon":
            object.__setattr__(emitted, "per_qubit_photon_histograms", ((5, -1, 6),))
        elif case == "bad_threshold":
            object.__setattr__(emitted, "per_qubit_photon_histograms", ((5, 5),))
            object.__setattr__(emitted, "photon_count_threshold", -7)
        sink(emitted)

    result = run_pipeline(ScriptedAdapter(script), config(), on_point=observed.append)

    assert result.terminal_state is TerminalState.FAILED
    assert result.completed_points == 0
    assert observed == []
    assert result.evidence.acceptance is not None
    assert message in result.evidence.acceptance.reasons[0]


def test_livepoint_subclass_cannot_override_the_published_event() -> None:
    observed: list[LivePoint] = []

    class ForgedEventPoint(LivePoint):
        def to_event(self):
            return {
                "type": "point",
                "run_id": "20260808-180000-foreign-cafe",
                "index": 999,
                "shots": 999,
                "counts": [999],
            }

    def script(_cfg, run_id, sink, _attempt) -> None:
        sink(
            ForgedEventPoint(
                run_id=run_id,
                index=0,
                x=0.0,
                y=0.5,
                shots=10,
                counts=(5, 5),
            )
        )

    result = run_pipeline(ScriptedAdapter(script), config(), on_point=observed.append)

    assert result.terminal_state is TerminalState.FAILED
    assert result.completed_points == 0
    assert observed == []
    assert result.evidence.acceptance is not None
    assert "exact LivePoint" in result.evidence.acceptance.reasons[0]


def test_adapter_cannot_swallow_baseexception_from_point_publication() -> None:
    class FatalPublication(BaseException):
        pass

    def script(_cfg, run_id, sink, _attempt) -> None:
        try:
            sink(point(run_id))
        except BaseException:
            pass

    def fail_publication(_point: LivePoint) -> None:
        raise FatalPublication("durable callback aborted")

    result = run_pipeline(
        ScriptedAdapter(script),
        config(),
        on_point=fail_publication,
    )

    assert result.terminal_state is TerminalState.FAILED
    assert result.completed_points == 0
    assert result.evidence.acceptance is not None
    assert "Point publication failed" in result.evidence.acceptance.reasons[0]


@pytest.mark.parametrize(
    "analysis_result",
    [
        {"r_squared": float("nan"), "amplitude": float("nan")},
        {"r_squared": float("inf")},
        {},
    ],
)
def test_nonfinite_or_empty_analysis_output_fails_the_run(analysis_result) -> None:
    def script(_cfg, run_id, sink, _attempt) -> None:
        sink(point(run_id))
        sink(point(run_id, index=1, x=1.0))

    result = run_pipeline(
        ScriptedAdapter(script),
        config(),
        analyzer=lambda _xs, _ys: analysis_result,
    )

    assert result.terminal_state is TerminalState.FAILED
    assert result.fit == {}
    assert result.evidence.acceptance is not None
    assert "Analysis failed" in result.evidence.acceptance.reasons[0]


def test_analyzer_exception_fails_terminal_and_evidence_consistently() -> None:
    def script(_cfg, run_id, sink, _attempt) -> None:
        sink(point(run_id))
        sink(point(run_id, index=1, x=1.0))

    probe_value = "synthetic-" + "redaction-probe"
    diagnostic = "to" + "ken=" + probe_value + " path=/" + "private/fit.json"

    def fail_analysis(_xs, _ys):
        raise RuntimeError(diagnostic)

    result = run_pipeline(
        ScriptedAdapter(script),
        config(),
        analyzer=fail_analysis,
    )

    assert result.terminal_state is TerminalState.FAILED
    assert result.evidence.terminal_state == TerminalState.FAILED.value
    assert result.evidence.acceptance is not None
    assert result.evidence.acceptance.reasons == ("Analysis failed unexpectedly.",)
    assert probe_value not in str(result.evidence.to_dict())


def test_retained_sink_is_closed_before_pipeline_returns() -> None:
    retained: list[Callable[[LivePoint], bool]] = []
    observed: list[LivePoint] = []

    def script(_cfg, run_id, sink, _attempt) -> None:
        retained.append(sink)
        sink(point(run_id))
        raise Fault(
            kind=FaultKind.TIMEOUT,
            user_message="injected failure after one point",
            suggested_action="do not retry",
        )

    adapter = ScriptedAdapter(script)
    result = run_pipeline(adapter, config(), on_point=observed.append)
    assert result.terminal_state is TerminalState.FAILED
    assert [item.index for item in observed] == [0]
    with pytest.raises(Fault, match="execution boundary closed"):
        retained[0](point(result.run_id, index=1, x=1.0))
    assert [item.index for item in observed] == [0]


def test_retained_sink_is_atomically_closed_on_success() -> None:
    retained: list[Callable[[LivePoint], bool]] = []
    observed: list[LivePoint] = []

    def script(_cfg, run_id, sink, _attempt) -> None:
        retained.append(sink)
        sink(point(run_id))
        sink(point(run_id, index=1, x=1.0))

    result = run_pipeline(
        ScriptedAdapter(script), config(), on_point=observed.append,
    )

    assert result.terminal_state is TerminalState.COMPLETED
    with pytest.raises(Fault, match="execution boundary closed"):
        retained[0](point(result.run_id, index=1, x=1.0))
    assert [item.index for item in observed] == [0, 1]


def test_concurrent_duplicate_sink_calls_are_serialized_and_fail_closed() -> None:
    observed: list[LivePoint] = []

    def script(_cfg, run_id, sink, _attempt) -> None:
        barrier = threading.Barrier(3)

        def publish() -> None:
            barrier.wait(timeout=2)
            try:
                sink(point(run_id))
            except Fault:
                pass

        workers = [threading.Thread(target=publish) for _index in range(2)]
        for worker in workers:
            worker.start()
        barrier.wait(timeout=2)
        for worker in workers:
            worker.join(timeout=2)

    result = run_pipeline(ScriptedAdapter(script), config(), on_point=observed.append)

    assert result.terminal_state is TerminalState.FAILED
    assert [item.index for item in observed] == [0]
    assert result.evidence.acceptance is not None
    assert "duplicate" in result.evidence.acceptance.reasons[0]


def test_scan_x_allows_small_numeric_rounding_tolerance() -> None:
    def script(_cfg, run_id, sink, _attempt) -> None:
        sink(point(run_id, x=5e-10))
        sink(point(run_id, index=1, x=1.0 + 5e-10))

    result = run_pipeline(ScriptedAdapter(script), config())

    assert result.terminal_state is TerminalState.COMPLETED
    assert result.completed_points == 2


def test_retry_before_any_point_is_still_allowed() -> None:
    def script(_cfg, run_id, sink, attempt) -> None:
        if attempt == 1:
            raise Fault(
                kind=FaultKind.TIMEOUT,
                user_message="transport timed out before execution",
                suggested_action="retry",
            )
        sink(point(run_id))
        sink(point(run_id, index=1, x=1.0))

    adapter = ScriptedAdapter(script)
    result = run_pipeline(adapter, config(), retry=RetryPolicy(max_attempts=2))

    assert result.terminal_state is TerminalState.COMPLETED
    assert result.completed_points == 2
    assert adapter.calls == 2


def test_subprocess_pre_point_side_effect_is_not_retried(tmp_path: Path) -> None:
    marker = tmp_path / "pre-point-side-effect.log"
    adapter = subprocess_adapter(
        "retry_probe",
        timeout_s=0.3,
        terminate_grace_s=0.05,
    )
    cfg = config(
        adapter=adapter.name,
        extras={
            "worker_mode": "side_effect_then_silence",
            "marker_path": str(marker),
        },
    )

    try:
        result = run_pipeline(adapter, cfg, retry=RetryPolicy(max_attempts=3))
        starts = marker.read_text(encoding="utf-8").splitlines()
    finally:
        marker.unlink(missing_ok=True)

    assert result.terminal_state is TerminalState.FAILED
    assert result.completed_points == 0
    assert starts == ["started"]


def test_silent_subprocess_observes_cancel_without_retry(tmp_path: Path) -> None:
    marker = tmp_path / "silent-cancel.log"
    adapter = subprocess_adapter(
        "cancel_probe",
        timeout_s=2.0,
        terminate_grace_s=0.05,
    )
    cfg = config(
        adapter=adapter.name,
        extras={
            "worker_mode": "side_effect_then_silence",
            "marker_path": str(marker),
        },
    )
    cancelled = threading.Event()

    def cancel_after_worker_starts() -> None:
        deadline = time.monotonic() + 1.0
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        cancelled.set()

    watcher = threading.Thread(target=cancel_after_worker_starts, daemon=True)
    watcher.start()
    started = time.monotonic()
    try:
        result = run_pipeline(
            adapter,
            cfg,
            retry=RetryPolicy(max_attempts=3),
            cancel=cancelled.is_set,
        )
        elapsed = time.monotonic() - started
        starts = (
            marker.read_text(encoding="utf-8").splitlines()
            if marker.exists()
            else []
        )
    finally:
        cancelled.set()
        watcher.join(timeout=1.0)
        marker.unlink(missing_ok=True)

    assert not watcher.is_alive()
    assert result.terminal_state is TerminalState.INTERRUPTED
    assert starts == ["started"]
    assert elapsed < 1.0


def test_sink_from_prior_retry_attempt_cannot_publish_during_next_attempt() -> None:
    retained: list[Callable[[LivePoint], bool]] = []
    observed: list[LivePoint] = []

    def script(_cfg, run_id, sink, attempt) -> None:
        if attempt == 1:
            retained.append(sink)
            raise Fault(
                kind=FaultKind.TIMEOUT,
                user_message="retry before work",
                suggested_action="retry",
            )
        retained[0](point(run_id))

    adapter = ScriptedAdapter(script)
    result = run_pipeline(
        adapter,
        config(),
        on_point=observed.append,
        retry=RetryPolicy(max_attempts=2),
    )

    assert result.terminal_state is TerminalState.FAILED
    assert result.completed_points == 0
    assert observed == []
    assert adapter.calls == 2
    assert result.evidence.acceptance is not None
    assert "inactive retry attempt" in result.evidence.acceptance.reasons[0]


def test_retryable_fault_after_emitted_point_fails_closed_without_resend() -> None:
    observed: list[LivePoint] = []

    def script(_cfg, run_id, sink, _attempt) -> None:
        sink(point(run_id))
        raise Fault(
            kind=FaultKind.TIMEOUT,
            user_message="transport timed out after point execution",
            suggested_action="reconcile before retry",
        )

    adapter = ScriptedAdapter(script)
    result = run_pipeline(
        adapter,
        config(),
        on_point=observed.append,
        retry=RetryPolicy(max_attempts=3),
    )

    assert result.terminal_state is TerminalState.FAILED
    assert result.completed_points == 1
    assert [item.index for item in observed] == [0]
    assert adapter.calls == 1


def test_persistence_fault_after_emitted_point_is_not_retried() -> None:
    def script(_cfg, run_id, sink, _attempt) -> None:
        try:
            sink(point(run_id))
        except Fault:
            # A plug-in cannot turn a failed persistence callback into success.
            pass

    def persistence_failure(_point: LivePoint) -> None:
        raise Fault(
            kind=FaultKind.INFRA,
            user_message="point persistence failed",
            suggested_action="reconcile storage before retry",
        )

    adapter = ScriptedAdapter(script)
    result = run_pipeline(
        adapter,
        config(),
        on_point=persistence_failure,
        retry=RetryPolicy(max_attempts=3),
    )

    assert result.terminal_state is TerminalState.FAILED
    assert result.completed_points == 0
    assert adapter.calls == 1


def test_adapter_cannot_swallow_a_sink_guard_violation() -> None:
    def script(_cfg, run_id, sink, _attempt) -> None:
        try:
            sink(point(run_id, x=0.5))
        except Fault:
            pass
        raise Fault(
            kind=FaultKind.TIMEOUT,
            user_message="adapter tried to hide the guard violation",
            suggested_action="retry",
        )

    result = run_pipeline(ScriptedAdapter(script), config())

    assert result.terminal_state is TerminalState.FAILED
    assert result.completed_points == 0
    assert result.evidence.acceptance is not None
    assert "scan grid" in result.evidence.acceptance.reasons[0]
