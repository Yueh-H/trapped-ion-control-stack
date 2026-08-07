"""Deterministic host-side parameter optimization for Rabi and MS controls.

This module optimizes declared software models.  It does not estimate a physical
device, consume measured data, or upgrade the evidence level of a run.  Both
strategies return the same JSON-safe result shape so the API and GUI do not need
strategy-specific response parsing.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable

from ..compiler import ms_gate
from ..compiler.profile_store import sha256 as profile_sha256
from ..contracts.device import DeviceProfile

CONTROL_OPTIMIZATION_SCHEMA = "tisl.control-optimization/v1"

# The Rabi objective is explicitly a sampled robustness certificate.  A handful
# of endpoints is unsafe here: the two-level response oscillates and can contain
# narrow internal zeros, especially at large (but valid) detuning spans.
RABI_ROBUSTNESS_PROBES = 2001


class ControlOptimizationError(ValueError):
    """A parameter optimization request or model input is invalid."""


@dataclass(frozen=True, slots=True)
class OptimizerParameter:
    parameter_id: str
    label: str
    kind: str
    default: int | float
    minimum: int | float
    maximum: int | float
    unit: str = ""
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "parameter_id": self.parameter_id,
            "label": self.label,
            "kind": self.kind,
            "default": self.default,
            "minimum": self.minimum,
            "maximum": self.maximum,
            "unit": self.unit,
            "description": self.description,
        }


@dataclass(frozen=True, slots=True)
class ScanBindingSpec:
    """Server-owned mapping from an optimizer result to a sequence block parameter.

    ``role="axis"`` produces a bounded sweep around the optimized value.  A
    ``setpoint`` updates the block parameter without multiplying the scan grid.
    Keeping this policy in the optimizer registry prevents the desktop client
    from guessing which physical-looking field a result happens to resemble.
    """

    source_parameter: str
    block_id: str
    parameter: str
    role: str
    unit: str = ""
    relative_half_span: float = 0.0
    absolute_half_span: float = 0.0
    points: int = 1
    minimum: float | None = None
    maximum: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_parameter": self.source_parameter,
            "block_id": self.block_id,
            "parameter": self.parameter,
            "role": self.role,
            "unit": self.unit,
            "range_policy": {
                "relative_half_span": self.relative_half_span,
                "absolute_half_span": self.absolute_half_span,
                "minimum": self.minimum,
                "maximum": self.maximum,
                "points": self.points,
            },
        }

    def resolve(self, best_parameters: dict[str, Any]) -> dict[str, Any]:
        value = best_parameters.get(self.source_parameter)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ControlOptimizationError(
                f"optimizer result {self.source_parameter!r} cannot be bound to Scan"
            )
        value = float(value)
        if not math.isfinite(value):
            raise ControlOptimizationError(
                f"optimizer result {self.source_parameter!r} must be finite"
            )
        resolved: dict[str, Any] = {
            "source_parameter": self.source_parameter,
            "block_id": self.block_id,
            "parameter": self.parameter,
            "role": self.role,
            "unit": self.unit,
            "value": value,
        }
        if self.role == "axis":
            half_span = max(abs(value) * self.relative_half_span, self.absolute_half_span)
            start, stop = value - half_span, value + half_span
            if self.minimum is not None:
                start = max(start, self.minimum)
                stop = max(stop, self.minimum)
            if self.maximum is not None:
                start = min(start, self.maximum)
                stop = min(stop, self.maximum)
            if not start < stop:
                raise ControlOptimizationError(
                    f"optimizer result {self.source_parameter!r} has a degenerate Scan range"
                )
            resolved.update(start=start, stop=stop, points=self.points)
        elif self.role != "setpoint":
            raise ControlOptimizationError(f"unsupported Scan binding role {self.role!r}")
        return resolved


@dataclass(frozen=True, slots=True)
class ControlOptimizerSpec:
    optimizer_id: str
    label: str
    description: str
    objective: str
    parameters: tuple[OptimizerParameter, ...]
    compatible_modalities: tuple[str, ...]
    scan_bindings: tuple[ScanBindingSpec, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "optimizer_id": self.optimizer_id,
            "label": self.label,
            "description": self.description,
            "objective": self.objective,
            "parameters": [item.to_dict() for item in self.parameters],
            "compatible_modalities": list(self.compatible_modalities),
            "scan_bindings": [item.to_dict() for item in self.scan_bindings],
        }


@dataclass(frozen=True, slots=True)
class OptimizationTracePoint:
    iteration: int
    objective: float
    parameters: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "iteration": self.iteration,
            "objective": self.objective,
            "parameters": self.parameters,
        }


@dataclass(frozen=True, slots=True)
class ControlOptimizationResult:
    optimizer_id: str
    profile_id: str
    profile_hash: str
    objective_name: str
    objective_direction: str
    before_objective: float
    after_objective: float
    initial_parameters: dict[str, Any]
    best_parameters: dict[str, Any]
    trace: tuple[OptimizationTracePoint, ...]
    curves: dict[str, tuple[dict[str, float], ...]]
    metrics: dict[str, float]
    simulation_model: str
    does_not_prove: tuple[str, ...]
    scan_bindings: tuple[dict[str, Any], ...] = ()
    schema_version: str = CONTROL_OPTIMIZATION_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        sign = 1.0 if self.objective_direction == "maximize" else -1.0
        improvement = sign * (self.after_objective - self.before_objective)
        return {
            "schema_version": self.schema_version,
            "optimizer_id": self.optimizer_id,
            "profile_id": self.profile_id,
            "profile_hash": self.profile_hash,
            "simulation_model": self.simulation_model,
            "objective": {
                "name": self.objective_name,
                "direction": self.objective_direction,
                "before": self.before_objective,
                "after": self.after_objective,
                "improvement": improvement,
            },
            "initial_parameters": self.initial_parameters,
            "best_parameters": self.best_parameters,
            "trace": [item.to_dict() for item in self.trace],
            "curves": {
                name: list(points) for name, points in sorted(self.curves.items())
            },
            "metrics": dict(sorted(self.metrics.items())),
            "scan_bindings": [dict(binding) for binding in self.scan_bindings],
            "does_not_prove": list(self.does_not_prove),
        }


RABI_OPTIMIZER = ControlOptimizerSpec(
    optimizer_id="rabi_pi_pulse",
    label="Rabi π pulse",
    description=(
        "Maximize the sampled worst-case population transfer over 2001 evenly spaced "
        "detuning probes and three declared amplitude-error probes."
    ),
    objective="sampled_worst_case_population_transfer",
    compatible_modalities=("microwave_nearfield", "raman_laser"),
    parameters=(
        OptimizerParameter("qubit", "Qubit", "int", 0, 0, 63),
        OptimizerParameter(
            "detuning_span_khz", "Detuning uncertainty", "float", 5.0, 0.0, 500.0,
            "kHz", "Symmetric detuning uncertainty used by the robustness objective.",
        ),
        OptimizerParameter(
            "amplitude_error_fraction", "Amplitude uncertainty", "float", 0.05, 0.0, 0.5,
            "fraction", "Symmetric fractional drive-amplitude uncertainty.",
        ),
        OptimizerParameter(
            "max_iterations", "Maximum iterations", "int", 60, 1, 500,
            description="Deterministic coordinate-search budget.",
        ),
    ),
    scan_bindings=(
        ScanBindingSpec(
            source_parameter="duration_us",
            block_id="gate_operation",
            parameter="duration_us",
            role="axis",
            unit="us",
            relative_half_span=0.20,
            absolute_half_span=0.10,
            points=31,
            minimum=0.001,
        ),
        ScanBindingSpec(
            source_parameter="amplitude",
            block_id="gate_operation",
            parameter="amplitude",
            role="setpoint",
            unit="fraction",
            minimum=0.05,
            maximum=1.0,
        ),
    ),
)

MS_OPTIMIZER = ControlOptimizerSpec(
    optimizer_id="ms_phase_robustness",
    label="MS gate robustness",
    description=(
        "Optimize piecewise-constant phases for phase-space closure over ±10% detuning."
    ),
    objective="worst_phase_space_closure_error",
    compatible_modalities=("raman_laser",),
    parameters=(
        OptimizerParameter(
            "segments", "Phase segments", "int", 4, 2, ms_gate.MAX_DDS_PROFILES,
            "profiles", "One segment consumes one single-tone DDS profile.",
        ),
    ),
    scan_bindings=(
        ScanBindingSpec(
            source_parameter="duration_us",
            block_id="gate_operation",
            parameter="duration_us",
            role="axis",
            unit="us",
            relative_half_span=0.10,
            absolute_half_span=0.10,
            points=31,
            minimum=0.001,
        ),
    ),
)


def _resolved_scan_bindings(
    spec: ControlOptimizerSpec,
    best_parameters: dict[str, Any],
) -> tuple[dict[str, Any], ...]:
    return tuple(binding.resolve(best_parameters) for binding in spec.scan_bindings)

def catalog() -> list[dict[str, Any]]:
    """Return the optimizer input schemas consumed by the API and GUI."""
    return [registration[0].to_dict() for registration in _REGISTRY.values()]


def optimize_control(
    optimizer_id: str,
    profile: DeviceProfile,
    parameters: dict[str, Any] | None = None,
) -> ControlOptimizationResult:
    """Run one registered deterministic parameter optimizer."""
    if not isinstance(optimizer_id, str):
        raise ControlOptimizationError("optimizer_id must be a string")
    if parameters is None:
        parameters = {}
    if not isinstance(parameters, dict):
        raise ControlOptimizationError("parameters must be a JSON object")
    try:
        spec, runner = _REGISTRY[optimizer_id]
    except KeyError:
        raise ControlOptimizationError(
            f"unknown control optimizer {optimizer_id!r}; available={sorted(_REGISTRY)}"
        ) from None
    if profile.modality not in spec.compatible_modalities:
        raise ControlOptimizationError(
            f"{optimizer_id} is incompatible with modality {profile.modality!r}; "
            f"compatible_modalities={list(spec.compatible_modalities)}"
        )
    return runner(profile, parameters)


def _validated_parameters(
    spec: ControlOptimizerSpec,
    payload: dict[str, Any],
) -> dict[str, int | float]:
    known = {item.parameter_id: item for item in spec.parameters}
    unknown = sorted(set(payload) - set(known))
    if unknown:
        raise ControlOptimizationError(
            f"{spec.optimizer_id}: unknown parameters {unknown}; available={sorted(known)}"
        )
    result: dict[str, int | float] = {}
    for parameter_id, parameter in known.items():
        value = payload.get(parameter_id, parameter.default)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ControlOptimizationError(
                f"{parameter_id} must be a JSON {parameter.kind}, got {value!r}"
            )
        number = float(value)
        if not math.isfinite(number):
            raise ControlOptimizationError(f"{parameter_id} must be finite")
        if number < parameter.minimum or number > parameter.maximum:
            raise ControlOptimizationError(
                f"{parameter_id}={number} outside [{parameter.minimum}, {parameter.maximum}]"
            )
        if parameter.kind == "int":
            if not number.is_integer():
                raise ControlOptimizationError(f"{parameter_id} must be an integer")
            result[parameter_id] = int(number)
        else:
            result[parameter_id] = number
    return result


def _rabi_reference(profile: DeviceProfile, qubit: int) -> tuple[float, float]:
    try:
        calibration = profile.calibration(qubit)
    except Exception as exc:
        raise ControlOptimizationError(str(exc)) from exc
    amplitude = float(calibration.get("drive_amplitude", 0.4))
    if not 0.0 < amplitude <= 1.0:
        raise ControlOptimizationError(
            f"q{qubit} drive_amplitude must be in (0, 1], got {amplitude}"
        )
    if "t_pi_us" in calibration:
        t_pi_us = float(calibration["t_pi_us"])
    elif "rabi_khz" in calibration:
        rabi_khz = float(calibration["rabi_khz"])
        if rabi_khz <= 0.0:
            raise ControlOptimizationError(f"q{qubit} rabi_khz must be positive")
        t_pi_us = 500.0 / rabi_khz
    else:
        raise ControlOptimizationError(
            f"q{qubit} needs t_pi_us or rabi_khz for Rabi optimization"
        )
    if not math.isfinite(t_pi_us) or t_pi_us <= 0.0:
        raise ControlOptimizationError(f"q{qubit} t_pi_us must be finite and positive")
    return t_pi_us, amplitude


def _rabi_probability(
    *,
    duration_us: float,
    amplitude: float,
    compensation_khz: float,
    detuning_error_khz: float,
    amplitude_error_fraction: float,
    reference_t_pi_us: float,
    reference_amplitude: float,
) -> float:
    omega = (
        math.pi / reference_t_pi_us
        * (amplitude / reference_amplitude)
        * (1.0 + amplitude_error_fraction)
    )
    delta = 2.0 * math.pi * (compensation_khz + detuning_error_khz) / 1000.0
    generalized = math.hypot(omega, delta)
    if generalized == 0.0:
        return 0.0
    return (omega / generalized) ** 2 * math.sin(generalized * duration_us / 2.0) ** 2


def _optimize_rabi(
    profile: DeviceProfile,
    payload: dict[str, Any],
) -> ControlOptimizationResult:
    values = _validated_parameters(RABI_OPTIMIZER, payload)
    qubit = int(values["qubit"])
    detuning_span = float(values["detuning_span_khz"])
    amplitude_error = float(values["amplitude_error_fraction"])
    max_iterations = int(values["max_iterations"])
    reference_t_pi, reference_amplitude = _rabi_reference(profile, qubit)

    detuning_probes = tuple(
        -detuning_span
        + 2.0 * detuning_span * index / (RABI_ROBUSTNESS_PROBES - 1)
        for index in range(RABI_ROBUSTNESS_PROBES)
    )
    amplitude_probes = (-amplitude_error, 0.0, amplitude_error)

    def objective(candidate: dict[str, float]) -> float:
        return min(
            _rabi_probability(
                duration_us=candidate["duration_us"],
                amplitude=candidate["amplitude"],
                compensation_khz=candidate["detuning_compensation_khz"],
                detuning_error_khz=detuning,
                amplitude_error_fraction=error,
                reference_t_pi_us=reference_t_pi,
                reference_amplitude=reference_amplitude,
            )
            for detuning in detuning_probes
            for error in amplitude_probes
        )

    initial = {
        "duration_us": reference_t_pi,
        "amplitude": reference_amplitude,
        "detuning_compensation_khz": 0.0,
    }
    best = dict(initial)
    best_objective = objective(best)
    evaluations = 1
    trace = [OptimizationTracePoint(0, best_objective, dict(best))]
    steps = {
        "duration_us": max(reference_t_pi * 0.25, 0.01),
        "amplitude": 0.15,
        "detuning_compensation_khz": max(detuning_span * 0.5, 0.1),
    }
    bounds = {
        "duration_us": (max(reference_t_pi * 0.1, 0.001), reference_t_pi * 3.0),
        "amplitude": (0.05, 1.0),
        "detuning_compensation_khz": (-max(detuning_span, 0.1), max(detuning_span, 0.1)),
    }

    for iteration in range(1, max_iterations + 1):
        candidate_best: tuple[float, dict[str, float]] | None = None
        for name in ("duration_us", "amplitude", "detuning_compensation_khz"):
            low, high = bounds[name]
            for direction in (1.0, -1.0):
                trial = dict(best)
                trial[name] = min(high, max(low, trial[name] + direction * steps[name]))
                if trial[name] == best[name]:
                    continue
                if name == "amplitude":
                    # Amplitude and duration share the pulse-area degeneracy.  Moving only
                    # one coordinate makes every intermediate π pulse worse and traps a
                    # coordinate search at the starting calibration.  Preserve nominal
                    # area for this candidate, then let duration refine independently.
                    trial["duration_us"] = min(
                        bounds["duration_us"][1],
                        max(
                            bounds["duration_us"][0],
                            best["duration_us"] * best["amplitude"] / trial["amplitude"],
                        ),
                    )
                value = objective(trial)
                evaluations += 1
                if candidate_best is None or value > candidate_best[0] + 1e-15:
                    candidate_best = (value, trial)
        if candidate_best is not None and candidate_best[0] > best_objective + 1e-12:
            best_objective, best = candidate_best
            trace.append(OptimizationTracePoint(iteration, best_objective, dict(best)))
        else:
            steps = {name: value / 2.0 for name, value in steps.items()}
        if (
            steps["duration_us"] < max(reference_t_pi * 1e-4, 1e-5)
            and steps["amplitude"] < 1e-4
            and steps["detuning_compensation_khz"] < 1e-4
        ):
            break

    def curve(candidate: dict[str, float]) -> tuple[dict[str, float], ...]:
        points = []
        for index in range(41):
            detuning = -detuning_span + 2.0 * detuning_span * index / 40.0
            points.append({
                "x": detuning,
                "y": _rabi_probability(
                    duration_us=candidate["duration_us"],
                    amplitude=candidate["amplitude"],
                    compensation_khz=candidate["detuning_compensation_khz"],
                    detuning_error_khz=detuning,
                    amplitude_error_fraction=0.0,
                    reference_t_pi_us=reference_t_pi,
                    reference_amplitude=reference_amplitude,
                ),
            })
        return tuple(points)

    return ControlOptimizationResult(
        optimizer_id=RABI_OPTIMIZER.optimizer_id,
        profile_id=profile.device_id,
        profile_hash=profile_sha256(profile),
        objective_name=RABI_OPTIMIZER.objective,
        objective_direction="maximize",
        before_objective=trace[0].objective,
        after_objective=best_objective,
        initial_parameters=initial,
        best_parameters=best,
        trace=tuple(trace),
        curves={"initial": curve(initial), "optimized": curve(best)},
        metrics={
            "amplitude_probe_count": float(len(amplitude_probes)),
            "detuning_probe_count": float(len(detuning_probes)),
            "evaluations": float(evaluations),
            "iterations": float(iteration),
            "reference_t_pi_us": reference_t_pi,
            "reference_amplitude": reference_amplitude,
        },
        simulation_model="analytic_two_level_rabi",
        scan_bindings=_resolved_scan_bindings(RABI_OPTIMIZER, best),
        does_not_prove=(
            "the true Rabi frequency, detuning, or amplitude response of a physical qubit",
            "physical pi-pulse fidelity, decoherence, leakage, crosstalk, or calibration drift",
            "the continuous worst case between the declared detuning and amplitude probes",
            "global optimality outside the declared deterministic search bounds",
        ),
    )


def _optimize_ms(
    profile: DeviceProfile,
    payload: dict[str, Any],
) -> ControlOptimizationResult:
    values = _validated_parameters(MS_OPTIMIZER, payload)
    segments = int(values["segments"])
    try:
        initial_spec = ms_gate.from_profile(profile)
        optimized_spec = ms_gate.optimise_phases(initial_spec, segments)
        initial_report = ms_gate.validate(initial_spec)
        optimized_report = ms_gate.validate(optimized_spec)
    except ms_gate.MSGateError as exc:
        raise ControlOptimizationError(str(exc)) from exc

    initial_parameters: dict[str, Any] = {
        "segments": len(initial_spec.segments),
        "phase_turns": [segment.phase_turns for segment in initial_spec.segments],
        "duration_us": initial_spec.gate_us,
    }
    best_parameters: dict[str, Any] = {
        "segments": len(optimized_spec.segments),
        "phase_turns": [segment.phase_turns for segment in optimized_spec.segments],
        "segment_duration_us": optimized_spec.segments[0].duration_us,
        "duration_us": optimized_spec.gate_us,
        "rabi_khz": optimized_report.rabi_khz,
        "tone_offset_khz": optimized_report.tone_offset_khz,
    }

    def curve(spec: ms_gate.MSGateSpec) -> tuple[dict[str, float], ...]:
        return tuple(
            {"x": offset, "y": closure}
            for offset, closure in ms_gate.robustness(spec, points=41)
        )

    return ControlOptimizationResult(
        optimizer_id=MS_OPTIMIZER.optimizer_id,
        profile_id=profile.device_id,
        profile_hash=profile_sha256(profile),
        objective_name=MS_OPTIMIZER.objective,
        objective_direction="minimize",
        before_objective=initial_report.worst_closure_over_detuning,
        after_objective=optimized_report.worst_closure_over_detuning,
        initial_parameters=initial_parameters,
        best_parameters=best_parameters,
        trace=(
            OptimizationTracePoint(
                0, initial_report.worst_closure_over_detuning, initial_parameters,
            ),
            OptimizationTracePoint(
                1, optimized_report.worst_closure_over_detuning, best_parameters,
            ),
        ),
        curves={"initial": curve(initial_spec), "optimized": curve(optimized_spec)},
        metrics={
            "closure_error": optimized_report.closure_error,
            "gate_us": optimized_report.gate_us,
            "optimizer_restarts": float(ms_gate.OPTIMISER_RESTARTS),
            "rabi_khz": optimized_report.rabi_khz,
            "segments": float(optimized_report.segments),
        },
        simulation_model="sampled_ms_phase_space",
        scan_bindings=_resolved_scan_bindings(MS_OPTIMIZER, best_parameters),
        does_not_prove=(
            "physical MS-gate fidelity or closure of a measured motional trajectory",
            "the true motional-mode frequency, Lamb-Dicke parameter, or drive strength",
            "decoherence, heating, spectator modes, off-resonant coupling, or calibration drift",
            "that a segmented DDS profile was loaded or executed by physical hardware",
        ),
    )


# A registration is one atomic catalog/runner entry.  Keeping both in the same
# table makes it impossible to advertise an optimizer that cannot be executed.
_REGISTRY: dict[
    str,
    tuple[
        ControlOptimizerSpec,
        Callable[[DeviceProfile, dict[str, Any]], ControlOptimizationResult],
    ],
] = {
    RABI_OPTIMIZER.optimizer_id: (RABI_OPTIMIZER, _optimize_rabi),
    MS_OPTIMIZER.optimizer_id: (MS_OPTIMIZER, _optimize_ms),
}


__all__ = [
    "CONTROL_OPTIMIZATION_SCHEMA",
    "ControlOptimizationError",
    "ControlOptimizationResult",
    "ScanBindingSpec",
    "RABI_ROBUSTNESS_PROBES",
    "catalog",
    "optimize_control",
]
