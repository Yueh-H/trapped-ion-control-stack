"""Registry of deterministic, software-only experiment signal models.

These functions provide shaped synthetic data for exercising orchestration,
analysis, evidence, and GUI paths.  Their parameters are declared truths, not
calibrations inferred from a physical device.  Adding a model is one registry
entry and does not add a new execution lane.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

ProbabilityModel = Callable[[float, Mapping[str, Any]], float]


class SyntheticExperimentError(ValueError):
    """A synthetic experiment id or one of its declared parameters is invalid."""


@dataclass(frozen=True, slots=True)
class SyntheticExperiment:
    model_id: str
    label: str
    summary: str
    probability: ProbabilityModel
    parameters: tuple[dict[str, Any], ...] = ()
    correlated_readout: bool = False
    #: ``probability`` is the *even-parity* probability of a two-qubit joint readout:
    #: even shots split between |00> and |11>, odd shots between |01> and |10>.
    parity_readout: bool = False

    def evaluate(self, x: float, parameters: Mapping[str, Any]) -> float:
        value = float(self.probability(float(x), parameters))
        if not math.isfinite(value):
            raise SyntheticExperimentError(
                f"synthetic model {self.model_id!r} produced a non-finite probability"
            )
        return min(1.0, max(0.0, value))

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "label": self.label,
            "summary": self.summary,
            "correlated_readout": self.correlated_readout,
            "parity_readout": self.parity_readout,
            "parameters": [dict(parameter) for parameter in self.parameters],
        }


_REGISTRY: dict[str, SyntheticExperiment] = {}


def register(spec: SyntheticExperiment) -> None:
    if not spec.model_id or spec.model_id in _REGISTRY:
        raise SyntheticExperimentError(f"duplicate or empty synthetic model {spec.model_id!r}")
    _REGISTRY[spec.model_id] = spec


def get(model_id: str) -> SyntheticExperiment:
    try:
        return _REGISTRY[model_id]
    except KeyError:
        raise SyntheticExperimentError(
            f"unknown synthetic experiment {model_id!r}; known: {sorted(_REGISTRY)}"
        ) from None


def catalog() -> list[dict[str, Any]]:
    return [_REGISTRY[key].to_dict() for key in sorted(_REGISTRY)]


def _number(
    parameters: Mapping[str, Any],
    name: str,
    default: float,
    *,
    positive: bool = False,
) -> float:
    raw = parameters.get(name, default)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise SyntheticExperimentError(f"model parameter {name!r} must be numeric")
    value = float(raw)
    if not math.isfinite(value) or (positive and value <= 0.0):
        qualifier = "positive and finite" if positive else "finite"
        raise SyntheticExperimentError(f"model parameter {name!r} must be {qualifier}")
    return value


def _rabi(x: float, parameters: Mapping[str, Any]) -> float:
    t_pi = _number(parameters, "t_pi", 4.2, positive=True)
    contrast = _number(parameters, "contrast", 1.0)
    offset = _number(parameters, "offset", 0.0)
    return offset + contrast * math.sin(math.pi * x / (2.0 * t_pi)) ** 2


def _ramsey(x: float, parameters: Mapping[str, Any]) -> float:
    period = _number(parameters, "period", 4.0, positive=True)
    center = _number(parameters, "center", 0.0)
    contrast = _number(parameters, "contrast", 0.9)
    phase = _number(parameters, "phase_rad", 0.0)
    return 0.5 + 0.5 * contrast * math.cos(
        2.0 * math.pi * (x - center) / period + phase
    )


def _lorentzian(x: float, parameters: Mapping[str, Any]) -> float:
    center = _number(parameters, "center", 0.0)
    half_width = _number(parameters, "half_width", 2.0, positive=True)
    contrast = _number(parameters, "contrast", 0.9)
    offset = _number(parameters, "offset", 0.03)
    return offset + contrast / (1.0 + ((x - center) / half_width) ** 2)


def _decay(x: float, parameters: Mapping[str, Any]) -> float:
    tau = _number(parameters, "tau", 5.0, positive=True)
    amplitude = _number(parameters, "amplitude", 0.9)
    offset = _number(parameters, "offset", 0.05)
    origin = _number(parameters, "origin", 0.0)
    return offset + amplitude * math.exp(-max(0.0, x - origin) / tau)


def _parity_fringe(x: float, parameters: Mapping[str, Any]) -> float:
    """Even-parity probability of a two-qubit parity fringe versus analysis phase (turns):
    P_even = 1/2 + contrast/2 * cos(2*pi*cycles*x + phase_rad)."""
    contrast = _number(parameters, "contrast", 0.9)
    cycles = _number(parameters, "cycles", 1.0, positive=True)
    phase = _number(parameters, "phase_rad", 0.0)
    return 0.5 + 0.5 * contrast * math.cos(2.0 * math.pi * cycles * x + phase)


def _ms_population(x: float, parameters: Mapping[str, Any]) -> float:
    inversion_time = _number(parameters, "inversion_time", 313.0, positive=True)
    contrast = _number(parameters, "contrast", 0.94)
    offset = _number(parameters, "offset", 0.02)
    return offset + contrast * math.sin(
        math.pi * x / (2.0 * inversion_time)
    ) ** 2


register(SyntheticExperiment(
    "rabi", "Rabi population", "Single-qubit population oscillation versus pulse duration.",
    _rabi, parameters=(
        {"parameter_id": "t_pi", "kind": "float", "default": 4.2,
         "minimum": 1e-6, "maximum": 1e6, "unit": "µs"},
        {"parameter_id": "contrast", "kind": "float", "default": 1.0,
         "minimum": 0.0, "maximum": 1.0, "step": 0.01},
        {"parameter_id": "offset", "kind": "float", "default": 0.0,
         "minimum": 0.0, "maximum": 1.0, "step": 0.01},
    ),
))
register(SyntheticExperiment(
    "ramsey", "Ramsey fringe", "Detuning-domain Ramsey fringe with declared contrast and period.",
    _ramsey, parameters=(
        {"parameter_id": "period", "kind": "float", "default": 4.0,
         "minimum": 1e-6, "maximum": 1e6, "unit": "kHz axis units"},
        {"parameter_id": "center", "kind": "float", "default": 0.0, "unit": "kHz"},
        {"parameter_id": "contrast", "kind": "float", "default": 0.9,
         "minimum": 0.0, "maximum": 1.0, "step": 0.01},
        {"parameter_id": "phase_rad", "kind": "float", "default": 0.0,
         "minimum": -6.283185307, "maximum": 6.283185307, "unit": "rad"},
    ),
))
register(SyntheticExperiment(
    "lorentzian", "Spectroscopy line", "Single Lorentzian excitation line on a declared baseline.",
    _lorentzian, parameters=(
        {"parameter_id": "center", "kind": "float", "default": 0.0, "unit": "kHz"},
        {"parameter_id": "half_width", "kind": "float", "default": 2.0,
         "minimum": 1e-6, "maximum": 1e6, "unit": "kHz"},
        {"parameter_id": "contrast", "kind": "float", "default": 0.9,
         "minimum": 0.0, "maximum": 1.0, "step": 0.01},
        {"parameter_id": "offset", "kind": "float", "default": 0.03,
         "minimum": 0.0, "maximum": 1.0, "step": 0.01},
    ),
))
register(SyntheticExperiment(
    "exponential_decay", "Population decay", "Single-exponential population/coherence decay.",
    _decay, parameters=(
        {"parameter_id": "tau", "kind": "float", "default": 5.0,
         "minimum": 1e-6, "maximum": 1e9, "unit": "scan-axis time"},
        {"parameter_id": "amplitude", "kind": "float", "default": 0.9,
         "minimum": 0.0, "maximum": 1.0, "step": 0.01},
        {"parameter_id": "offset", "kind": "float", "default": 0.05,
         "minimum": 0.0, "maximum": 1.0, "step": 0.01},
        {"parameter_id": "origin", "kind": "float", "default": 0.0,
         "unit": "scan-axis time"},
    ),
))
register(SyntheticExperiment(
    "ms_population", "MS correlated population", "Correlated all-dark/all-bright population oscillation.",
    _ms_population, parameters=(
        {"parameter_id": "inversion_time", "kind": "float", "default": 313.0,
         "minimum": 1e-6, "maximum": 1e9, "unit": "µs"},
        {"parameter_id": "contrast", "kind": "float", "default": 0.94,
         "minimum": 0.0, "maximum": 1.0, "step": 0.01},
        {"parameter_id": "offset", "kind": "float", "default": 0.02,
         "minimum": 0.0, "maximum": 1.0, "step": 0.01},
    ), correlated_readout=True,
))
register(SyntheticExperiment(
    "parity_fringe", "Parity fringe", "Two-qubit parity oscillation versus analysis phase in turns.",
    _parity_fringe, parameters=(
        {"parameter_id": "contrast", "kind": "float", "default": 0.9,
         "minimum": 0.0, "maximum": 1.0, "step": 0.01},
        {"parameter_id": "cycles", "kind": "float", "default": 1.0,
         "minimum": 1e-6, "maximum": 100.0, "unit": "fringes per turn"},
        {"parameter_id": "phase_rad", "kind": "float", "default": 0.0,
         "minimum": -6.283185307, "maximum": 6.283185307, "unit": "rad"},
    ), parity_readout=True,
))


__all__ = [
    "SyntheticExperiment",
    "SyntheticExperimentError",
    "catalog",
    "get",
    "register",
]
