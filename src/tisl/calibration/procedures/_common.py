"""Validation helpers shared by the built-in procedure kinds."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from ...contracts import NodeSpec, Predicate
from . import ValidationContext

_AXIS_FIELDS = frozenset({"address", "start", "stop", "points", "explicit_values"})
_RUN_FIELDS = frozenset({"axis", "adapter", "shots", "seed", "experiment_model"})


def _is_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(float(value))


def check_run_block(node: NodeSpec, ctx: ValidationContext, *, single_point: bool) -> list[str]:
    """Validate ``procedure.run`` for kinds that submit one scan / one point."""
    problems: list[str] = []
    assert node.procedure is not None
    run = node.procedure.run
    unknown = sorted(set(run) - _RUN_FIELDS)
    if unknown:
        problems.append(f"{node.node_id}: run has unknown fields {unknown}")
    adapter = run.get("adapter")
    if adapter is not None and adapter not in ctx.adapter_ids:
        problems.append(f"{node.node_id}: run.adapter {adapter!r} is not a registered adapter")
    shots = run.get("shots")
    if shots is not None and (isinstance(shots, bool) or not isinstance(shots, int) or shots <= 0):
        problems.append(f"{node.node_id}: run.shots must be a positive integer")
    seed = run.get("seed")
    if seed is not None and (isinstance(seed, bool) or not isinstance(seed, int) or seed < 0):
        problems.append(f"{node.node_id}: run.seed must be a non-negative integer (RunConfig contract)")
    model = run.get("experiment_model")
    if model is not None:
        parameters = ctx.model_parameters(str(model))
        if parameters is None:
            problems.append(f"{node.node_id}: run.experiment_model {model!r} is not a registered synthetic model")
        else:
            unknown_truth = sorted(set(node.procedure.synthetic_truth) - set(parameters))
            if unknown_truth:
                problems.append(
                    f"{node.node_id}: synthetic_truth {unknown_truth} are not parameters of model {model!r}"
                )
    elif node.procedure.synthetic_truth:
        problems.append(f"{node.node_id}: synthetic_truth requires run.experiment_model")

    axis = run.get("axis")
    if not isinstance(axis, Mapping):
        problems.append(f"{node.node_id}: run.axis is required and must be an object")
        return problems
    unknown_axis = sorted(set(axis) - _AXIS_FIELDS)
    if unknown_axis:
        problems.append(f"{node.node_id}: run.axis has unknown fields {unknown_axis}")
    address = axis.get("address")
    if not isinstance(address, str) or not address.strip():
        problems.append(f"{node.node_id}: run.axis.address is required")
    else:
        try:
            resolved = ctx.resolve_address(address, node.scope)
        except ValueError as exc:
            problems.append(f"{node.node_id}: run.axis.address {address!r}: {exc}")
        else:
            if resolved not in ctx.addresses:
                problems.append(
                    f"{node.node_id}: run.axis.address {address!r} (as {resolved!r}) does not resolve on "
                    f"profile {ctx.profile_id!r}"
                )
    explicit = axis.get("explicit_values")
    points = axis.get("points")
    if explicit is not None:
        if not isinstance(explicit, (list, tuple)) or not explicit or not all(_is_number(v) for v in explicit):
            problems.append(f"{node.node_id}: run.axis.explicit_values must be a non-empty numeric array")
        elif points is not None and points != len(explicit):
            problems.append(f"{node.node_id}: run.axis.points must equal len(explicit_values)")
        n_points = len(explicit) if isinstance(explicit, (list, tuple)) else 0
    else:
        for name in ("start", "stop"):
            if not _is_number(axis.get(name)):
                problems.append(f"{node.node_id}: run.axis.{name} must be a finite number")
        if isinstance(points, bool) or not isinstance(points, int) or points < 1:
            problems.append(f"{node.node_id}: run.axis.points must be a positive integer")
            n_points = 0
        else:
            n_points = points
    if single_point and n_points != 1:
        problems.append(f"{node.node_id}: a check measures exactly one point (got {n_points})")
    return problems


def check_analysis(node: NodeSpec, ctx: ValidationContext, *, default: str | None) -> tuple[list[str], frozenset[str] | None]:
    """Validate ``analysis`` against the fitter registry; return (problems, output names)."""
    assert node.procedure is not None
    analysis = node.procedure.analysis or default
    if analysis is None:
        return [f"{node.node_id}: analysis is required"], None
    outputs = ctx.fitter_outputs(analysis)
    if outputs is None:
        return [f"{node.node_id}: analysis {analysis!r} is not a registered fitter"], None
    problems: list[str] = []
    if ctx.fitter_input_kind(analysis) == "joint_counts" and node.scope.value != "per_pair":
        problems.append(
            f"{node.node_id}: analysis {analysis!r} needs joint two-qubit counts, so the node must be per_pair"
        )
    minimum = ctx.fitter_min_points(analysis)
    axis = node.procedure.run.get("axis")
    if minimum is not None and isinstance(axis, Mapping):
        explicit = axis.get("explicit_values")
        n_points = len(explicit) if isinstance(explicit, (list, tuple)) else axis.get("points")
        if isinstance(n_points, int) and not isinstance(n_points, bool) and n_points < minimum:
            problems.append(
                f"{node.node_id}: analysis {analysis!r} needs at least {minimum} points, run.axis has {n_points}"
            )
    return problems, outputs


def check_predicate_fields(
    node: NodeSpec, predicates: tuple[Predicate, ...], outputs: frozenset[str] | None, what: str,
) -> list[str]:
    if outputs is None:
        return []
    return [
        f"{node.node_id}: {what} field {predicate.field!r} is not an output of the analysis {sorted(outputs)}"
        for predicate in predicates
        if predicate.field not in outputs
    ]


def check_updates(
    node: NodeSpec, ctx: ValidationContext, *, sources: frozenset[str] | None, source_what: str,
) -> list[str]:
    """Shared update checks: strategy exists, its parameters are complete, source is known."""
    assert node.procedure is not None
    problems: list[str] = []
    for update in node.procedure.updates:
        if update.strategy not in ctx.strategy_names:
            problems.append(f"{node.node_id}: update {update.target}: strategy {update.strategy!r} is not registered")
        else:
            declared = ctx.strategy_parameters(update.strategy) or ((), ())
            required, optional = declared
            missing = sorted(set(required) - set(update.parameters))
            if missing:
                problems.append(
                    f"{node.node_id}: update {update.target}: strategy {update.strategy!r} requires parameters {missing}"
                )
            unknown = sorted(set(update.parameters) - set(required) - set(optional))
            if unknown:
                problems.append(
                    f"{node.node_id}: update {update.target}: strategy {update.strategy!r} does not declare "
                    f"parameters {unknown} (known: {sorted(set(required) | set(optional))})"
                )
        if sources is not None and update.source not in sources:
            problems.append(
                f"{node.node_id}: update {update.target}: source {update.source!r} is not {source_what} "
                f"{sorted(sources)}"
            )
    return problems


# --- execution helpers shared by scan_fit / check -------------------------------------

import math as _math  # noqa: E402

from ...contracts import (  # noqa: E402
    ClaimLevel,
    DataSource,
    NodeOutcome,
    Proposal,
    RunConfig,
    RunResult,
    ScanAxis,
    Verdict,
)
from .. import strategies as _strategies  # noqa: E402
from . import ExecutionContext, NodeInstanceRef, SubmitFailure, SubmitPort  # noqa: E402


def data_source_of(result: RunResult) -> DataSource:
    """Map a run's evidence grade to the calibration data-source vocabulary."""
    level = result.evidence.claim_level
    if level in (ClaimLevel.ELECTRICALLY_VERIFIED, ClaimLevel.PHYSICAL_ION_VERIFIED):
        return DataSource.REAL
    if level is ClaimLevel.PHOTON_SIMULATED:
        return DataSource.PHOTON_SIM
    return DataSource.SOFTWARE_SIM


def build_run_config(instance: NodeInstanceRef, ctx: ExecutionContext) -> RunConfig:
    """node.procedure.run (+ graph defaults, + overrides) → the RunConfig to submit."""
    node = instance.node
    procedure = node.procedure
    assert procedure is not None
    run = procedure.run
    axis = run["axis"]
    address = resolve_address_for(instance, str(axis["address"]))
    block, param = address.rsplit(".", 1)
    explicit = axis.get("explicit_values")
    if explicit is not None:
        values = tuple(float(v) for v in explicit)
        scan_axis = ScanAxis(block, param, values[0], values[-1], len(values), explicit_values=values)
    else:
        scan_axis = ScanAxis(block, param, float(axis["start"]), float(axis["stop"]), int(axis["points"]))
    adapter = ctx.adapter_override or run.get("adapter") or ctx.defaults.get("adapter") or "sim"
    shots = int(run.get("shots") or ctx.defaults.get("shots") or 100)
    seed = ctx.seed_override if ctx.seed_override is not None else run.get("seed", ctx.defaults.get("seed"))
    extras: dict[str, Any] = {}
    if run.get("experiment_model") is not None:
        extras["experiment_model"] = run["experiment_model"]
    if procedure.synthetic_truth:
        extras["model_parameters"] = dict(procedure.synthetic_truth)
    analysis = procedure.analysis
    if analysis is None:
        from . import get as _get_kind

        analysis = _get_kind(procedure.kind).describe().default_analysis or "snapshot"
    return RunConfig(
        profile_id=ctx.profile_id,
        adapter=str(adapter),
        axes=(scan_axis,),
        shots=shots,
        qubits=instance.qubits(),
        seed=None if seed is None else int(seed),
        analysis=analysis,
        label=f"autocal-{instance.node.node_id}",
        extras=extras,
    )


def resolve_address_for(instance: NodeInstanceRef, template: str) -> str:
    """Bind an *address* template to the instance's scope (placeholders only, no suffix)."""
    if instance.qubit is not None:
        return template.replace("{q}", str(instance.qubit))
    if instance.pair is not None:
        return template.replace("{i}", str(instance.pair[0])).replace("{j}", str(instance.pair[1]))
    return template


def measured_outcome(
    instance: NodeInstanceRef, ctx: ExecutionContext, submit: SubmitPort, *, propose: bool,
) -> NodeOutcome:
    """Shared scan_fit / check execution: one run → quantities → verdict (→ proposals)."""
    node = instance.node
    procedure = node.procedure
    assert procedure is not None
    config = build_run_config(instance, ctx)
    if ctx.dry_run:
        return NodeOutcome(planned_runs=(config.to_dict(),), notes=("dry_run: no run submitted",))
    try:
        result = submit(config)
    except SubmitFailure as exc:
        return NodeOutcome(fault_kind=exc.fault_kind, fault_message=str(exc), planned_runs=(config.to_dict(),))
    run_id = str(result.run_id)
    quantities = {key: float(value) for key, value in result.fit.items()}
    if not quantities or any(not _math.isfinite(value) for value in quantities.values()):
        return NodeOutcome(
            quantities=quantities, run_ids=(run_id,), claim_level=result.evidence.claim_level.value,
            fault_kind="fit_failed", fault_message="the run produced no finite fitted quantities",
        )
    failed = [predicate for predicate in procedure.accept_when if not predicate.evaluate(quantities)]
    if failed:
        reasons = tuple(f"{p.field} {p.op} {p.value:g} not met (got {quantities.get(p.field)!r})" for p in failed)
        kind = "quality_low" if all(p.field == "r_squared" for p in failed) else "failed_acceptance"
        return NodeOutcome(
            quantities=quantities, verdict=Verdict(False, reasons), run_ids=(run_id,),
            claim_level=result.evidence.claim_level.value, fault_kind=kind,
            fault_message="; ".join(reasons),
        )
    proposals: list[Proposal] = []
    notes: list[str] = []
    if propose:
        source = data_source_of(result)
        for update in procedure.updates:
            value = _strategies.apply(update.strategy, quantities, update)
            if value is None:
                notes.append(f"{update.target}: strategy {update.strategy!r} declined to propose")
                continue
            proposals.append(Proposal(
                key=instance.key(update.target), value=value, data_source=source,
                valid_hours=float(node.valid_hours or 0.0) or 1.0,
                r_squared=quantities.get("r_squared"), measured_by_run=run_id,
                procedure_kind=procedure.kind, analysis=config.analysis, node_id=node.node_id,
                graph_sha256=ctx.graph_sha256, maintain_id=ctx.maintain_id,
                upstream_hashes=ctx.upstream_hashes, scope_kind=instance.scope_kind,
                scope_label=instance.scope_label,
            ))
    return NodeOutcome(
        quantities=quantities, proposals=tuple(proposals), verdict=Verdict(True), run_ids=(run_id,),
        claim_level=result.evidence.claim_level.value, notes=tuple(notes),
    )
