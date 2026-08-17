"""Conformance kits for the three AutoCal extension points.

Anyone who registers a fitter, a procedure kind or ships a graph document can
run these against their own package's tests; the same kit is what this
repository runs over the built-ins.  A kit returns a report or raises
``AssertionError`` with the first violated promise — no other outcome.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ..analysis import fits
from ..contracts import NodeSpec, ProcedureSpec
from . import dag, procedures

FITTER_CONFORMANCE_SCHEMA = "tisl.fitter-conformance/v1"
GRAPH_CONFORMANCE_SCHEMA = "tisl.graph-conformance/v1"

#: A smooth two-period cosine on [0, 1] — every built-in fitter accepts it.
PROBE_XS: tuple[float, ...] = tuple(i / 32.0 for i in range(33))
PROBE_YS: tuple[float, ...] = tuple(
    0.5 + 0.45 * math.cos(2.0 * math.pi * 2.0 * x) for x in PROBE_XS
)


@dataclass(frozen=True, slots=True)
class FitterConformanceReport:
    name: str
    declared: bool
    outputs: tuple[str, ...]
    deterministic: bool
    rejects_degenerate_input: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": FITTER_CONFORMANCE_SCHEMA,
            "name": self.name,
            "declared": self.declared,
            "outputs": list(self.outputs),
            "deterministic": self.deterministic,
            "rejects_degenerate_input": self.rejects_degenerate_input,
        }


def check_fitter(name: str) -> FitterConformanceReport:
    """Promises: declared outputs are produced, all finite, r² in [0, 1], same
    input → same result, and fewer points than ``min_points`` raises."""
    registered = fits.get(name)
    descriptor = fits.describe(name)
    xs, ys = list(PROBE_XS), list(PROBE_YS)
    first = registered.fitter(xs, ys)
    second = registered.fitter(list(PROBE_XS), list(PROBE_YS))
    # Declared outputs must be present on every successful fit; a fitter may add
    # conditional extras (they are simply not referenceable from a graph).
    missing = sorted(descriptor.output_names - set(first))
    assert not missing, f"{name}: declared outputs {missing} were not produced on the probe dataset"
    for key, value in first.items():
        assert isinstance(value, (int, float)) and not isinstance(value, bool), f"{name}.{key} is not numeric"
        assert math.isfinite(float(value)), f"{name}.{key} is not finite"
    if "r_squared" in first:
        assert 0.0 <= first["r_squared"] <= 1.0, f"{name}: r_squared out of range"
    deterministic = first == second
    assert deterministic, f"{name}: two identical fits returned different results"
    # One point fewer than declared (zero points when min_points == 1) must be a
    # typed rejection — a ValueError, never a plausible result and never a crash.
    short = descriptor.min_points - 1
    try:
        registered.fitter(xs[:short], ys[:short])
    except ValueError:
        rejects = True
    except Exception as exc:  # noqa: BLE001 - report the crash class explicitly
        raise AssertionError(
            f"{name}: {short} points crashed with {type(exc).__name__} instead of a ValueError rejection"
        ) from exc
    else:
        rejects = False
    assert rejects, f"{name}: accepted {short} points although min_points={descriptor.min_points}"
    return FitterConformanceReport(
        name=name,
        declared=not descriptor.inferred,
        outputs=tuple(sorted(first)),
        deterministic=deterministic,
        rejects_degenerate_input=rejects,
    )


def _empty_context() -> procedures.ValidationContext:
    return procedures.ValidationContext(
        profile_id="conformance-probe",
        addresses=frozenset(),
        fitter_outputs=lambda _name: None,
        fitter_input_kind=lambda _name: None,
        fitter_min_points=lambda _name: None,
        model_parameters=lambda _name: None,
        adapter_ids=frozenset(),
        strategy_names=frozenset(),
        strategy_parameters=lambda _name: None,
    )


def check_procedure_kind(
    kind: str,
    *,
    node: NodeSpec | None = None,
    context: procedures.ValidationContext | None = None,
) -> dict[str, Any]:
    """Promises: the kind describes itself, and ``validate()`` is total — it returns
    a tuple of problem strings for any node (a bare one by default) and never raises."""
    registered = procedures.get(kind)
    descriptor = registered.describe()
    assert descriptor.kind == kind, f"{kind}: descriptor kind mismatch {descriptor.kind!r}"
    assert descriptor.summary.strip(), f"{kind}: descriptor needs a summary"
    probe = node if node is not None else NodeSpec("conformance_probe", procedure=ProcedureSpec(kind))
    try:
        problems = registered.validate(probe, context if context is not None else _empty_context())
    except Exception as exc:  # noqa: BLE001 - the promise under test is exactly "never raises"
        raise AssertionError(f"{kind}: validate() raised {type(exc).__name__}: {exc}") from exc
    assert isinstance(problems, tuple) and all(isinstance(item, str) for item in problems), (
        f"{kind}: validate() must return a tuple of strings"
    )
    return {**descriptor.to_dict(), "probe_problems": list(problems)}


def check_graph_document(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Promises: the document loads under the full validator, its hash is stable,
    and every scope target instantiates without error."""
    loaded = dag.parse_graph(payload)
    again = dag.parse_graph(payload)
    assert loaded.sha256 == again.sha256, "graph hash is not stable across loads"
    graph = loaded.graph
    global_instances = graph.instantiate()
    pair_instances = graph.instantiate(pair=(0, 1))
    qubit_targets = tuple(
        node_id for node_id in graph.topological_order
        if graph.nodes[node_id].scope.value != "per_pair"
    )
    qubit_instances = graph.instantiate(qubit_targets, qubit=0) if qubit_targets else None
    return {
        "schema_version": GRAPH_CONFORMANCE_SCHEMA,
        "graph_id": loaded.graph_id,
        "graph_sha256": loaded.sha256,
        "node_count": len(graph.nodes),
        "warnings": list(loaded.warnings),
        "instances_global": len(global_instances.instances),
        "instances_pair_0_1": len(pair_instances.instances),
        "instances_qubit_0": 0 if qubit_instances is None else len(qubit_instances.instances),
    }


__all__ = [
    "FITTER_CONFORMANCE_SCHEMA",
    "GRAPH_CONFORMANCE_SCHEMA",
    "PROBE_XS",
    "PROBE_YS",
    "FitterConformanceReport",
    "check_fitter",
    "check_graph_document",
    "check_procedure_kind",
]
