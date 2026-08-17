"""Update strategies: the pure map from fitted quantities to a proposed parameter value.

A strategy never touches storage and never decides acceptance; it only turns
``quantities[source]`` into a number (or ``None`` when it declines to propose).
Bounds, ``max_delta`` and drift handling are applied afterwards by the runner,
identically for every strategy.  Every coefficient a strategy needs is declared in
the graph JSON (``updates[].parameters``) so it is reviewable in plain sight
instead of hidden in code.

Adding a strategy = one :func:`register` call, exactly like ``analysis.fits``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from ..contracts import UpdateSpec

Strategy = Callable[[Mapping[str, float], UpdateSpec], "float | None"]


@dataclass(frozen=True, slots=True)
class StrategyDescriptor:
    """Which ``parameters`` a strategy requires / accepts (validated at graph load)."""

    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()
    summary: str = ""


@dataclass(frozen=True, slots=True)
class RegisteredStrategy:
    apply: Strategy
    descriptor: StrategyDescriptor


_REGISTRY: dict[str, RegisteredStrategy] = {}


def register(name: str, strategy: Strategy, descriptor: StrategyDescriptor) -> None:
    if name in _REGISTRY:
        raise ValueError(f"strategy {name!r} is already registered")
    _REGISTRY[name] = RegisteredStrategy(apply=strategy, descriptor=descriptor)


def get(name: str) -> RegisteredStrategy:
    try:
        return _REGISTRY[name]
    except KeyError:
        raise KeyError(f"unknown strategy {name!r}; known: {sorted(_REGISTRY)}") from None


def names() -> list[str]:
    return sorted(_REGISTRY)


def describe(name: str) -> StrategyDescriptor:
    return get(name).descriptor


def apply(name: str, quantities: Mapping[str, float], spec: UpdateSpec) -> float | None:
    return get(name).apply(quantities, spec)


def _source(quantities: Mapping[str, float], spec: UpdateSpec) -> float | None:
    value = quantities.get(spec.source)
    if value is None or isinstance(value, bool):
        return None
    return float(value)


def _direct(quantities: Mapping[str, float], spec: UpdateSpec) -> float | None:
    return _source(quantities, spec)


def _offset(quantities: Mapping[str, float], spec: UpdateSpec) -> float | None:
    value = _source(quantities, spec)
    return None if value is None else value + spec.parameters.get("offset", 0.0)


def _scaled(quantities: Mapping[str, float], spec: UpdateSpec) -> float | None:
    value = _source(quantities, spec)
    if value is None:
        return None
    return value * spec.parameters.get("multiplier", 1.0) + spec.parameters.get("offset", 0.0)


def _inverse(quantities: Mapping[str, float], spec: UpdateSpec) -> float | None:
    value = _source(quantities, spec)
    if value is None or value == 0.0:
        return None
    return spec.parameters["numerator"] / value + spec.parameters.get("offset", 0.0)


def _conditional(quantities: Mapping[str, float], spec: UpdateSpec) -> float | None:
    """Propose only when the universal quality field clears ``threshold``."""
    quality = quantities.get("r_squared")
    if quality is None or isinstance(quality, bool) or float(quality) < spec.parameters["threshold"]:
        return None
    return _source(quantities, spec)


register("direct", _direct, StrategyDescriptor(summary="value = q[source]"))
register("offset", _offset, StrategyDescriptor(
    required=("offset",), summary="value = q[source] + offset",
))
register("scaled", _scaled, StrategyDescriptor(
    required=("multiplier",), optional=("offset",), summary="value = q[source] * multiplier + offset",
))
register("inverse", _inverse, StrategyDescriptor(
    required=("numerator",), optional=("offset",), summary="value = numerator / q[source] + offset",
))
register("conditional", _conditional, StrategyDescriptor(
    required=("threshold",), summary="value = q[source] only when q[r_squared] >= threshold",
))


__all__ = [
    "RegisteredStrategy",
    "Strategy",
    "StrategyDescriptor",
    "apply",
    "describe",
    "get",
    "names",
    "register",
]
