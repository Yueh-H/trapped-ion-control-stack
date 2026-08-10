"""Shared execution runtime behind ``tisl-qasm`` and ``tisl-scan``."""

from __future__ import annotations

import copy
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import records, registry
from ..analysis import get as get_fitter
from ..contracts import (
    ControlInputError,
    PluginContractError,
    RunConfig,
    RunId,
    RunResult,
    resolve_control_program_binding,
    sha256_of_bytes,
)
from ..contracts.control_event import ControlStage
from ..contracts.circuit import CircuitParseError, parse_qasm
from ..core import Pipeline
from ..observability import Observation, ObservationContext, ObservationSink, ObservabilityHub
from ..public_errors import (
    GENERIC_INTERNAL_ERROR_MESSAGE,
    GENERIC_PRE_START_REJECTION_MESSAGE,
    public_exception_message,
)
from .transports import ControlEventStream


CONTROL_RESULT_SCHEMA = "tisl.control-result/v1"
CONTROL_REJECTION_SCHEMA = "tisl.control-rejection/v1"
MAX_INLINE_RESULT_POINTS = 16
CONTROL_EVENT_OVERHEAD_BUDGET = 64
CONTROL_PHOTON_HISTOGRAM_BINS_PER_QUBIT = 64
CONTROL_MAX_POINTS = 10_000
CONTROL_MAX_TOTAL_SHOTS = 5_000_000
CONTROL_MAX_DENSE_RESULT_CELLS = 1_000_000
CONTROL_MAX_PHOTON_HISTOGRAM_CELLS = 1_000_000
_PACKAGE_MODULE_PATH = Path(__file__).resolve()
_PACKAGE_REPOSITORY_ROOT = _PACKAGE_MODULE_PATH.parents[3]


class ControlProgramAdmissionError(ValueError):
    """The selected adapter cannot consume the request's bound program."""


class ControlShapeAdmissionError(ValueError):
    """The descriptor cannot consume the requested scan/analysis shape."""


class ControlWorkAdmissionError(ValueError):
    """The standalone control lane exceeds its global resource envelope."""


_SAFE_PUBLIC_REJECTION_TYPES: tuple[type[BaseException], ...] = (
    CircuitParseError,
    ControlInputError,
    ControlProgramAdmissionError,
    ControlShapeAdmissionError,
    ControlWorkAdmissionError,
    PluginContractError,
    registry.UnknownPluginError,
)


def public_rejection_message(
    exc: BaseException,
    *,
    additional_safe_types: tuple[type[BaseException], ...] = (),
    include_safe_details: bool = True,
    fallback: str = GENERIC_PRE_START_REJECTION_MESSAGE,
) -> str:
    """Project an exception into a bounded public message.

    Internal-failure boundaries must disable ``include_safe_details`` so even
    an exception with a normally public contract type cannot disclose a
    deployment-specific message.
    """

    safe_types = (
        _SAFE_PUBLIC_REJECTION_TYPES + additional_safe_types
        if include_safe_details
        else ()
    )
    return public_exception_message(
        exc,
        safe_types=safe_types,
        fallback=fallback,
    )


def _utc_run_time() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def _repository_state(workdir: Path | None = None) -> tuple[str, bool]:
    repository_hint = (workdir or _PACKAGE_REPOSITORY_ROOT).resolve()
    try:
        repository_root_text = subprocess.run(
            [
                "git",
                "-C",
                str(repository_hint),
                "rev-parse",
                "--show-toplevel",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=2.0,
        ).stdout.strip()
        if not repository_root_text:
            return "", True
        repository_root = Path(repository_root_text).resolve()
        module_path = _PACKAGE_MODULE_PATH.relative_to(repository_root)
        subprocess.run(
            [
                "git",
                "-C",
                str(repository_root),
                "ls-files",
                "--error-unmatch",
                "--",
                str(module_path),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        commit = subprocess.run(
            ["git", "-C", str(repository_root), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=2.0,
        ).stdout.strip()
        if not commit:
            return "", True
        dirty = bool(
            subprocess.run(
                ["git", "-C", str(repository_root), "status", "--porcelain"],
                check=True,
                capture_output=True,
                text=True,
                timeout=2.0,
            ).stdout.strip()
        )
        return commit, dirty
    except (OSError, subprocess.SubprocessError, ValueError):
        return "", True


def _trusted_profile_sha256(cfg: RunConfig) -> str:
    """Hash a canonical profile document, never the surrounding run config."""

    spec = cfg.extras.get("profile")
    try:
        from ..compiler import profile_store
        from ..contracts.device import DeviceProfile

        if isinstance(spec, dict):
            profile = DeviceProfile.from_dict(spec)
        elif isinstance(spec, str):
            profile = profile_store.load(spec)
        else:
            return ""
        return profile_store.sha256(profile)
    except (TypeError, ValueError, profile_store.ProfileStoreError):
        return ""


def _rejection_payload(
    exc: BaseException,
    *,
    stream: ControlEventStream,
) -> dict[str, Any]:
    return {
        "schema": CONTROL_REJECTION_SCHEMA,
        "run_id": stream.run_id,
        "terminal_state": "rejected",
        "error_type": type(exc).__name__,
        "message": public_rejection_message(exc),
        "delivery": stream.delivery_status(),
    }


def _post_start_failure_payload(
    exc: BaseException,
    *,
    stream: ControlEventStream,
    cfg: RunConfig,
    persistence_requested: bool,
) -> dict[str, Any]:
    completed = stream.point_count
    return {
        "schema": CONTROL_RESULT_SCHEMA,
        "run_id": stream.run_id,
        "terminal_state": "failed",
        "completed_points": completed,
        "total_points": cfg.total_points,
        "is_partial": completed < cfg.total_points,
        "execution_may_have_occurred": True,
        "retry_safe": False,
        "persistence_status": "failed" if persistence_requested else "not_requested",
        "error_type": type(exc).__name__,
        "message": (
            "Execution or post-execution processing failed; inspect trusted diagnostics "
            "and reconcile device state before retrying."
        ),
        "delivery": stream.delivery_status(),
    }


@dataclass(frozen=True, slots=True)
class ControlRunReport:
    run_result: RunResult
    effective_config_sha256: str
    trace_id: str
    cancellation_reason: str | None
    points: tuple[dict[str, Any], ...]
    preflight: dict[str, Any]
    delivery: dict[str, int | bool | None]
    record_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        result = self.run_result
        return {
            "schema": CONTROL_RESULT_SCHEMA,
            "run_id": str(result.run_id),
            "terminal_state": result.terminal_state.value,
            "completed_points": result.completed_points,
            "total_points": result.total_points,
            "is_partial": result.is_partial,
            "fit": result.fit,
            "effective_config_sha256": self.effective_config_sha256,
            "trace_id": self.trace_id,
            "cancellation_reason": self.cancellation_reason,
            "preflight": self.preflight,
            "delivery": self.delivery,
            "points": list(self.points),
            "points_truncated": max(0, result.completed_points - len(self.points)),
            "record_path": self.record_path,
            "evidence_sha256": result.evidence.content_sha256(),
            "evidence": result.evidence.to_dict(),
        }


class _ObservationEventSink(ObservationSink):
    def __init__(self, stream: ControlEventStream) -> None:
        self._stream = stream

    def emit(self, observation: Observation) -> None:
        if observation.operation in {"preflight", "admission"}:
            stage = ControlStage.BEFORE
        elif observation.operation in {"analyze", "evidence"}:
            stage = ControlStage.AFTER
        else:
            stage = ControlStage.DURING
        # The hub exports asynchronously.  ``stage`` therefore describes the
        # delivery/lifecycle phase; the observation payload retains its own
        # operation and timestamps when delivery happens after that operation.
        self._stream.emit(
            "observation",
            stage,
            observation.to_dict(),
            clamp_stage_forward=True,
        )


class _CancellationProbe:
    def __init__(
        self,
        stream: ControlEventStream,
        *,
        cancel_event: threading.Event | None,
        deadline: float | None,
    ) -> None:
        self._stream = stream
        self._cancel_event = cancel_event
        self._deadline = deadline
        self._emitted = False
        self.reason: str | None = None
        self._lock = threading.Lock()

    def __call__(self) -> bool:
        reason: str | None = None
        if self._deadline is not None and time.monotonic() >= self._deadline:
            reason = "timeout"
        elif self._cancel_event is not None and self._cancel_event.is_set():
            reason = "requested"
        if reason is None:
            return False
        with self._lock:
            self.reason = self.reason or reason
            if not self._emitted:
                self._stream.emit(
                    "cancellation_requested",
                    ControlStage.DURING,
                    {"reason": self.reason},
                )
                self._emitted = True
        return True


class ControlRunner:
    """Run a canonical config and publish one before/during/after event stream."""

    def __init__(
        self,
        *,
        source_commit: str | None = None,
        dirty: bool | None = None,
        workdir: Path | None = None,
        now: Any = _utc_run_time,
    ) -> None:
        if (source_commit is None) != (dirty is None):
            raise ValueError("source_commit and dirty must be supplied together")
        if source_commit is None:
            source_commit, dirty = _repository_state(workdir)
        assert dirty is not None
        if type(source_commit) is not str:
            raise TypeError("source_commit must be a string")
        if type(dirty) is not bool:
            raise TypeError("dirty must be bool")
        if not callable(now):
            raise TypeError("now must be callable")
        self._source_commit = source_commit
        self._dirty = dirty
        self._now = now

    def run(
        self,
        cfg: RunConfig,
        stream: ControlEventStream,
        *,
        timeout_s: float | None = None,
        cancel_event: threading.Event | None = None,
        output_dir: Path | None = None,
    ) -> ControlRunReport:
        """Execute once and make every bound failure a terminal stream record."""

        # Validation can fail before the workload-dependent reservation below;
        # retain one slot so that failure has a terminal record.
        stream.reserve_events(1)
        try:
            return self._run_unprotected(
                cfg,
                stream,
                timeout_s=timeout_s,
                cancel_event=cancel_event,
                output_dir=output_dir,
            )
        except Exception as exc:
            try:
                if not stream.terminal_attempted:
                    if stream.run_id is None and isinstance(cfg, RunConfig):
                        stream.bind_run(str(RunId.mint(cfg.label, now=str(self._now()))))
                    post_start = stream.stage in {
                        ControlStage.DURING,
                        ControlStage.AFTER,
                    }
                    stream.emit(
                        "result" if post_start else "rejection",
                        ControlStage.AFTER,
                        (
                            _post_start_failure_payload(
                                exc,
                                stream=stream,
                                cfg=cfg,
                                persistence_requested=output_dir is not None,
                            )
                            if post_start and isinstance(cfg, RunConfig)
                            else _rejection_payload(exc, stream=stream)
                        ),
                    )
                    stream.flush()
            except Exception:
                # Preserve the execution/admission exception when a transport
                # itself is broken; callers can inspect the durable prefix.
                pass
            raise

    def _run_unprotected(
        self,
        cfg: RunConfig,
        stream: ControlEventStream,
        *,
        timeout_s: float | None = None,
        cancel_event: threading.Event | None = None,
        output_dir: Path | None = None,
    ) -> ControlRunReport:
        if not isinstance(cfg, RunConfig):
            raise TypeError("cfg must be a RunConfig")
        if timeout_s is not None and (
            isinstance(timeout_s, bool)
            or not isinstance(timeout_s, (int, float))
            or not 0.01 <= float(timeout_s) <= 86_400.0
        ):
            raise ValueError("timeout_s must be between 0.01 and 86400 seconds")
        if cancel_event is not None and not isinstance(cancel_event, threading.Event):
            raise TypeError("cancel_event must be threading.Event or null")

        canonical_cfg = registry.canonicalize_run_config(cfg)
        admitted_cfg = RunConfig(
            profile_id=canonical_cfg.profile_id,
            adapter=canonical_cfg.adapter,
            axes=canonical_cfg.axes,
            shots=canonical_cfg.shots,
            qubits=canonical_cfg.qubits,
            seed=canonical_cfg.seed,
            analysis=canonical_cfg.analysis,
            label=canonical_cfg.label,
            extras=copy.deepcopy(canonical_cfg.extras),
        )
        admitted_config_sha256 = admitted_cfg.sha256()
        cfg = RunConfig(
            profile_id=admitted_cfg.profile_id,
            adapter=admitted_cfg.adapter,
            axes=admitted_cfg.axes,
            shots=admitted_cfg.shots,
            qubits=admitted_cfg.qubits,
            seed=admitted_cfg.seed,
            analysis=admitted_cfg.analysis,
            label=admitted_cfg.label,
            extras=copy.deepcopy(admitted_cfg.extras),
        )
        run_id = RunId.mint(cfg.label, now=str(self._now()))
        stream.bind_run(str(run_id))
        descriptor = registry.plugin_descriptor(cfg.adapter)
        identity = registry.plugin_identity(cfg.adapter)
        capability = descriptor.capability
        program_kind, program_source = resolve_control_program_binding(cfg)
        expected_readout_qubits = (
            parse_qasm(program_source).lower().measured_qubits
            if program_kind == "qasm" and program_source is not None
            else None
        )
        work = {
            "points": cfg.total_points,
            "total_shots": cfg.total_points * cfg.shots,
            "dense_result_cells": cfg.total_points * (1 << len(cfg.qubits)),
            "photon_histogram_cells": (
                cfg.total_points * len(cfg.qubits) * CONTROL_PHOTON_HISTOGRAM_BINS_PER_QUBIT
            ),
        }
        global_limits = {
            "points": CONTROL_MAX_POINTS,
            "total_shots": CONTROL_MAX_TOTAL_SHOTS,
            "dense_result_cells": CONTROL_MAX_DENSE_RESULT_CELLS,
            "photon_histogram_cells": CONTROL_MAX_PHOTON_HISTOGRAM_CELLS,
        }
        exceeded = [name for name, value in work.items() if value > global_limits[name]]
        event_points = 0 if exceeded else cfg.total_points
        stream.reserve_events(event_points + CONTROL_EVENT_OVERHEAD_BUDGET)
        program_sha256 = (
            sha256_of_bytes(program_source.encode("utf-8")) if program_source is not None else None
        )
        stream.emit(
            "request",
            ControlStage.BEFORE,
            {
                "request_schema": cfg.extras.get("control_request_schema"),
                "mode": "one_shot" if not cfg.axes else "scan",
                "adapter": cfg.adapter,
                "profile_id": cfg.profile_id,
                "effective_config_sha256": admitted_config_sha256,
                "program_sha256": program_sha256,
                "program_kind": program_kind,
                "dimensions": cfg.dimensionality,
                "total_points": cfg.total_points,
                "shots_per_point": cfg.shots,
            },
        )
        stream.emit(
            "backend",
            ControlStage.BEFORE,
            {
                "adapter": cfg.adapter,
                "identity_sha256": identity.get("sha256"),
                "synthetic": capability.synthetic,
                "requires_human_approval": capability.requires_human_approval,
                "max_claim_level": capability.max_claim_level.value,
                "extra_limits": list(capability.extra_limits),
                "accepted_program_kinds": list(capability.accepted_program_kinds),
                "min_dimensions": capability.min_dimensions,
                "max_dimensions": capability.max_dimensions,
                "supports_explicit_axes": capability.supports_explicit_axes,
            },
        )
        program_admitted = program_kind in capability.accepted_program_kinds
        stream.emit(
            "admission",
            ControlStage.BEFORE,
            {
                "check": "declared_program_kind_support",
                "passed": program_admitted,
                "program_kind": program_kind,
                "accepted_program_kinds": list(capability.accepted_program_kinds),
            },
        )
        if not program_admitted:
            raise ControlProgramAdmissionError(
                f"adapter {cfg.adapter!r} does not accept program kind {program_kind!r}; "
                f"accepted={list(capability.accepted_program_kinds)}"
            )

        stream.emit(
            "admission",
            ControlStage.BEFORE,
            {
                "check": "control_work_limits",
                "passed": not exceeded,
                "work": work,
                "limits": global_limits,
                "exceeded": exceeded,
            },
        )
        if exceeded:
            raise ControlWorkAdmissionError(
                "standalone control request exceeds global limits for " + ", ".join(exceeded)
            )

        try:
            descriptor.validate_work(
                points=cfg.total_points,
                total_shots=cfg.total_points * cfg.shots,
                qubits=len(cfg.qubits),
                dense_result_cells=cfg.total_points * (1 << len(cfg.qubits)),
                photon_histogram_cells=(
                    cfg.total_points * len(cfg.qubits) * CONTROL_PHOTON_HISTOGRAM_BINS_PER_QUBIT
                ),
            )
        except Exception as exc:
            stream.emit(
                "admission",
                ControlStage.BEFORE,
                {
                    "check": "plugin_work_limits",
                    "passed": False,
                    "reason": public_rejection_message(exc),
                },
            )
            raise
        stream.emit(
            "admission",
            ControlStage.BEFORE,
            {"check": "plugin_work_limits", "passed": True},
        )

        try:
            upper = capability.max_dimensions
            if cfg.dimensionality < capability.min_dimensions or (
                upper is not None and cfg.dimensionality > upper
            ):
                raise ControlShapeAdmissionError(
                    f"adapter {cfg.adapter!r} accepts dimensionality "
                    f"{capability.min_dimensions}.."
                    f"{upper if upper is not None else 'unbounded'}, not "
                    f"{cfg.dimensionality}"
                )
            if not capability.supports_explicit_axes and any(
                axis.explicit_values is not None for axis in cfg.axes
            ):
                raise ControlShapeAdmissionError(
                    f"adapter {cfg.adapter!r} does not support explicit scan axes"
                )
            if cfg.dimensionality > 1 and cfg.analysis != "snapshot":
                raise ControlShapeAdmissionError(
                    f"analysis {cfg.analysis!r} has no declared N-D contract; use 'snapshot'"
                )
            try:
                analyzer = get_fitter(cfg.analysis)
            except KeyError as exc:
                raise ControlShapeAdmissionError(
                    f"analysis {cfg.analysis!r} is not supported"
                ) from exc
        except Exception as exc:
            stream.emit(
                "admission",
                ControlStage.BEFORE,
                {
                    "check": "scan_shape_and_analysis",
                    "passed": False,
                    "reason": public_rejection_message(exc),
                },
            )
            raise
        stream.emit(
            "admission",
            ControlStage.BEFORE,
            {"check": "scan_shape_and_analysis", "passed": True},
        )
        adapter = registry.get(cfg.adapter)

        root_context = ObservationContext.root().bind_run(str(run_id))
        observation_sink = _ObservationEventSink(stream)
        observability = ObservabilityHub(sinks=(observation_sink,))
        deadline = time.monotonic() + float(timeout_s) if timeout_s is not None else None
        cancellation = _CancellationProbe(
            stream,
            cancel_event=cancel_event,
            deadline=deadline,
        )
        inline_points: list[dict[str, Any]] = []
        preflight_payload: dict[str, Any] = {}
        if output_dir is not None:
            if not isinstance(output_dir, Path):
                raise TypeError("output_dir must be pathlib.Path or null")
            output_dir.mkdir(parents=True, exist_ok=True)
            if not output_dir.is_dir():
                raise ValueError("output_dir must identify a directory")

        def on_lifecycle(event: Any) -> None:
            if event.phase.value in {"created", "preparing", "prepared"}:
                stage = ControlStage.BEFORE
            elif event.phase.value == "running":
                stage = ControlStage.DURING
            else:
                stage = ControlStage.AFTER
            stream.emit("lifecycle", stage, event.to_event())

        def on_control(kind: str, payload: dict[str, object]) -> None:
            stage = (
                ControlStage.AFTER
                if kind == "hardware_safe_state"
                else ControlStage.BEFORE
                if kind == "hardware_readiness"
                else ControlStage.DURING
            )
            stream.emit("control", stage, {"kind": kind, "detail": payload})

        def on_preflight(payload: dict[str, object]) -> None:
            preflight_payload.clear()
            preflight_payload.update(payload)
            stream.emit("preflight", ControlStage.BEFORE, payload)

        def on_point(point: Any) -> None:
            event = point.to_event()
            stream.emit("point", ControlStage.DURING, event)
            if len(inline_points) < MAX_INLINE_RESULT_POINTS:
                inline_points.append(event)

        pipeline = Pipeline(
            adapter,
            now=self._now,
            analyzer=analyzer,
            analysis_version="control-script-v1",
            source_commit=self._source_commit,
            profile_sha256=_trusted_profile_sha256(cfg),
            effective_config_sha256=admitted_config_sha256,
            adapter_implementation=descriptor.implementation_version,
            adapter_identity_sha256=str(identity.get("sha256") or ""),
            dirty=self._dirty,
            on_event=on_lifecycle,
            on_point=on_point,
            on_preflight=on_preflight,
            on_control=on_control,
            cancel=cancellation,
            raw_writer=records.raw_writer(output_dir) if output_dir is not None else None,
            observability=observability,
            observation_context=root_context,
            max_count_bins_per_point=1 << len(cfg.qubits),
            max_photon_histogram_bins_per_qubit=(CONTROL_PHOTON_HISTOGRAM_BINS_PER_QUBIT),
            require_typed_readout=True,
            expected_readout_qubits=expected_readout_qubits,
            analyzer_supports_nd=(cfg.analysis == "snapshot"),
        )
        try:
            with observability.activate(root_context):
                result = pipeline.run(cfg, run_id=run_id)
            if cfg.sha256() != admitted_config_sha256:
                raise RuntimeError(
                    "adapter mutated the admitted RunConfig; execution result is not publishable"
                )
            observability.flush(timeout_s=2.0)
            snapshot = observability.snapshot(recent_event_limit=64)
            stream.emit(
                "observability_summary",
                ControlStage.AFTER,
                {
                    "trace_id": root_context.trace_id,
                    "recent_event_count": snapshot["recent_event_count"],
                    "active_alerts": snapshot["alerts"]["active_count"],
                    "export_queue": snapshot["export_queue"],
                },
            )
        finally:
            observability.close(timeout_s=2.0)

        record_path = (
            records.save(admitted_cfg, result, output_dir).name if output_dir is not None else None
        )
        report = ControlRunReport(
            run_result=result,
            effective_config_sha256=admitted_config_sha256,
            trace_id=root_context.trace_id,
            cancellation_reason=cancellation.reason,
            points=tuple(inline_points),
            preflight=preflight_payload,
            delivery=stream.delivery_status(),
            record_path=record_path,
        )
        stream.emit("result", ControlStage.AFTER, report.to_dict())
        stream.flush()
        return report


__all__ = [
    "CONTROL_RESULT_SCHEMA",
    "MAX_INLINE_RESULT_POINTS",
    "CONTROL_MAX_DENSE_RESULT_CELLS",
    "CONTROL_MAX_PHOTON_HISTOGRAM_CELLS",
    "CONTROL_MAX_POINTS",
    "CONTROL_MAX_TOTAL_SHOTS",
    "GENERIC_PRE_START_REJECTION_MESSAGE",
    "GENERIC_INTERNAL_ERROR_MESSAGE",
    "ControlProgramAdmissionError",
    "ControlRunReport",
    "ControlRunner",
    "ControlShapeAdmissionError",
    "ControlWorkAdmissionError",
    "public_rejection_message",
]
