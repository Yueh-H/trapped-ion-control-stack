"""ARTIQ-like experiment hooks executed on the existing run lifecycle."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..contracts import LifecycleEvent, Phase, RunId, TerminalState
from ..contracts.device_api import JsonValue, json_safe
from .device_registry import BoundDevice, DeviceRegistry
from .lifecycle import RunLifecycle


STAGES = ("build", "prepare", "run", "analyze")


@dataclass(frozen=True, slots=True)
class StageTrace:
    stage: str
    status: str
    error: str = ""

    def to_dict(self) -> dict[str, JsonValue]:
        return {"stage": self.stage, "status": self.status, "error": self.error}


@dataclass(frozen=True, slots=True)
class ExperimentRunResult:
    run_id: RunId
    terminal_state: TerminalState
    trace: tuple[StageTrace, ...]
    events: tuple[LifecycleEvent, ...]
    analysis: JsonValue = None
    error: dict[str, str] | None = None

    @property
    def succeeded(self) -> bool:
        return self.terminal_state is TerminalState.COMPLETED

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "run_id": str(self.run_id),
            "terminal_state": self.terminal_state.value,
            "trace": [entry.to_dict() for entry in self.trace],
            "events": [event.to_event() for event in self.events],
            "analysis": json_safe(self.analysis),
            "error": json_safe(self.error),
        }


class Experiment:
    """Subclassable experiment with familiar device binding and four hooks."""

    _device_registry: DeviceRegistry | None = None

    def get_device(self, name: str) -> BoundDevice:
        if self._device_registry is None:
            raise RuntimeError("experiment is not bound to a device registry")
        return self._device_registry.get_device(name)

    def setattr_device(self, name: str, attribute: str | None = None) -> BoundDevice:
        if self._device_registry is None:
            raise RuntimeError("experiment is not bound to a device registry")
        return self._device_registry.setattr_device(self, name, attribute)

    def build(self) -> None:
        """Bind devices and derive static experiment configuration."""

    def prepare(self) -> None:
        """Perform host-side preparation before execution."""

    def run(self) -> None:
        """Execute the experiment body."""

    def analyze(self) -> JsonValue:
        """Return a JSON-safe analysis payload."""
        return None


class ExperimentRuntime:
    """Runs experiment hooks while emitting the canonical lifecycle events."""

    def __init__(self, devices: DeviceRegistry, *, now: Callable[[], str]) -> None:
        self._devices = devices
        self._now = now

    def execute(
        self,
        experiment: Experiment,
        *,
        run_id: RunId | None = None,
        label: str = "experiment",
    ) -> ExperimentRunResult:
        run_id = run_id or RunId.mint(label, now=self._now())
        events: list[LifecycleEvent] = []
        trace: list[StageTrace] = []
        lifecycle = RunLifecycle(run_id, sink=events.append)
        experiment._device_registry = self._devices
        analysis: JsonValue = None
        error: dict[str, str] | None = None
        terminal = TerminalState.FAILED
        current_stage = "build"

        try:
            lifecycle.to(Phase.PREPARING, stage="build")
            for stage in ("build", "prepare"):
                current_stage = stage
                self._invoke(experiment, stage, trace)
            lifecycle.to(Phase.PREPARED)
            lifecycle.to(Phase.RUNNING, stage="run")
            current_stage = "run"
            self._invoke(experiment, "run", trace)
            lifecycle.to(Phase.FINALIZING, stage="analyze")
            current_stage = "analyze"
            analysis = self._invoke(
                experiment,
                "analyze",
                trace,
                result_validator=lambda value: json_safe(value, path="analysis"),
            )
            terminal = TerminalState.COMPLETED
        except Exception as exc:  # noqa: BLE001 -- runtime must always produce a failed outcome
            if not trace or trace[-1].stage != current_stage or trace[-1].status != "failed":
                trace.append(StageTrace(current_stage, "failed", str(exc)))
            error = {"type": type(exc).__name__, "message": str(exc), "stage": current_stage}
            terminal = TerminalState.FAILED
        finally:
            completed_or_failed = {entry.stage for entry in trace}
            for stage in STAGES:
                if stage not in completed_or_failed:
                    trace.append(StageTrace(stage, "skipped"))
            lifecycle.settle(terminal, error=error)

        return ExperimentRunResult(
            run_id=run_id,
            terminal_state=terminal,
            trace=tuple(trace),
            events=tuple(events),
            analysis=analysis,
            error=error,
        )

    @staticmethod
    def _invoke(
        experiment: Experiment,
        stage: str,
        trace: list[StageTrace],
        *,
        result_validator: Callable[[Any], Any] | None = None,
    ) -> Any:
        hook = getattr(experiment, stage, None)
        if not callable(hook):
            exc = TypeError(f"experiment hook {stage!r} is not callable")
            trace.append(StageTrace(stage, "failed", str(exc)))
            raise exc
        try:
            value = hook()
            if result_validator is not None:
                value = result_validator(value)
        except Exception as exc:
            trace.append(StageTrace(stage, "failed", str(exc)))
            raise
        trace.append(StageTrace(stage, "completed"))
        return value
