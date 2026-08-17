"""Maintain planner — the stale ancestor chain of a target, in dependency order.

Kelly et al. 2018 §III.6 ``maintain``, deliberately reduced: no ``check_data``
middle layer (a stale node is simply scheduled), and the plan is only *derived*
here — executing it is the runner's job after a human (or ``--yes``) confirms.

Check-only ancestors of a planned node are scheduled too (role ``check``): a
check gates what comes after it through its verdict, so recalibrating a node
without re-running the check it depends on would silently drop that gate.  A
check-only *target* (a verify node) is always scheduled.
"""

from __future__ import annotations

from ..contracts import MaintainBudget, MaintainPlan, NodeState, PlannedNode, View
from .dag import LoadedGraph
from .graph import CalibrationGraphError, InstantiatedGraph, NodeInstance
from .repository import CalibrationRepository
from .staleness import evaluate


class PlanError(ValueError):
    """The requested plan is impossible (unknown target, wrong scope) or exceeds the budget."""


def plan_maintain(
    loaded: LoadedGraph,
    target: str,
    repository: CalibrationRepository,
    *,
    view: View,
    now: float,
    qubit: int | None = None,
    pair: tuple[int, int] | None = None,
    force: bool = False,
    budget: MaintainBudget | None = None,
) -> MaintainPlan:
    graph = loaded.graph
    if pair is not None:
        low, high = sorted((int(pair[0]), int(pair[1])))
        if low == high:
            raise PlanError(f"pair members must differ, got {pair!r}")
        pair = (low, high)  # canonical (min, max) — the same rule scoped_key uses
    if target not in graph.nodes:
        raise PlanError(f"unknown calibration node {target!r}; known: {sorted(graph.nodes)}")
    if graph.nodes[target].scope.value == "per_pair" and pair is None:
        raise PlanError(f"target {target!r} is a per_pair node; pass pair=(i, j)")
    if graph.nodes[target].scope.value == "per_qubit" and qubit is None and pair is None:
        raise PlanError(f"target {target!r} is a per_qubit node; pass qubit=n (or pair=(i, j))")
    budget = budget or MaintainBudget()
    try:
        instantiated = graph.instantiate((target,), qubit=qubit, pair=pair)
    except CalibrationGraphError as exc:
        raise PlanError(str(exc)) from exc
    statuses = evaluate(instantiated, repository, view=view, now=now)

    planned: list[PlannedNode] = []
    fresh: list[str] = []
    unverified: list[str] = []
    check_only: list[str] = []
    warnings: list[str] = []
    for instance in instantiated.instances:
        status = statuses[instance.instance_id]
        node = instance.node
        if status.state is NodeState.CHECK_ONLY:
            check_only.append(instance.instance_id)
            continue
        if status.state is NodeState.UNVERIFIED:
            # ``force`` may pull a *manual* (operator-seeded) node back under automation —
            # that is precisely how a value leaves ``unverified``.  Nodes without a
            # procedure, or scoped nodes evaluated without a scope, cannot be forced.
            forceable = force and node.procedure is not None and not instance.scope_required
            if not forceable:
                unverified.append(instance.instance_id)
                if node.procedure is None:
                    warnings.append(f"{instance.instance_id}: no procedure — cannot be recalibrated automatically")
                continue
            planned.append(_planned(instance, ("forced (leaves unverified)",)))
            continue
        if force and node.procedure is not None:
            reasons = status.reasons if status.is_stale else ("forced",)
            planned.append(_planned(instance, reasons))
        elif status.is_stale:
            planned.append(_planned(instance, status.reasons))
        else:
            fresh.append(instance.instance_id)

    # Checks: the target itself when it is check-only, plus check-only ancestors of
    # anything planned.  Ordered as instantiate() ordered them (dependencies first).
    planned_ids = {item.instance_id for item in planned}
    checks: list[PlannedNode] = []
    for instance in instantiated.instances:
        if statuses[instance.instance_id].state is not NodeState.CHECK_ONLY:
            continue
        if instance.node.procedure is None:
            continue
        is_target = instance.node.node_id == target
        gates_planned = any(
            instance.instance_id in _ancestor_instances(instantiated, item_id) for item_id in planned_ids
        )
        if is_target or gates_planned:
            checks.append(_planned(instance, ("check for downstream calibrations",) if not is_target else ("target",), role="check"))
    ordered = _in_topological_order(instantiated, planned + checks)
    check_only = [item for item in check_only if item not in {c.instance_id for c in checks}]

    # Worst-case cost: every attempt of every node, and for a loop node the whole
    # segment from ``back_to`` to the loop node re-runs on each extra iteration.
    base_runs: list[int] = []
    base_shots: list[int] = []
    for item in ordered:
        node = graph.nodes[item.node_id]
        procedure = node.procedure
        assert procedure is not None
        submits = 1 if procedure.run else 0
        runs = submits * procedure.max_attempts
        base_runs.append(runs)
        base_shots.append(runs * loaded.shots_per_submission(node))
    estimated_runs = sum(base_runs)
    estimated_shots = sum(base_shots)
    for index, item in enumerate(ordered):
        node = graph.nodes[item.node_id]
        if node.loop is None:
            continue
        back = next(
            (i for i in range(index - 1, -1, -1)
             if ordered[i].node_id == node.loop.back_to
             and (ordered[i].scope_label == item.scope_label or ordered[i].scope_kind == "global")),
            index,
        )
        extra = node.loop.max_iterations - 1
        estimated_runs += extra * sum(base_runs[back:index + 1])
        estimated_shots += extra * sum(base_shots[back:index + 1])
    scope_label = f"q{pair[0]}_q{pair[1]}" if pair is not None else f"q{qubit}" if qubit is not None else ""
    plan = MaintainPlan(
        target=target, scope_label=scope_label, view=view, graph_id=loaded.graph_id,
        graph_sha256=loaded.sha256, now=now, planned=tuple(ordered),
        skipped_fresh=tuple(fresh), skipped_unverified=tuple(unverified),
        skipped_check_only=tuple(check_only), warnings=tuple(warnings),
        estimated_runs=estimated_runs, estimated_shots=estimated_shots, budget=budget,
    )
    if estimated_runs > budget.max_runs or estimated_shots > budget.max_shots:
        raise PlanError(
            f"plan needs up to {estimated_runs} runs / {estimated_shots} shots, over the budget "
            f"({budget.max_runs} runs / {budget.max_shots} shots); narrow the target or raise the budget"
        )
    return plan


def _planned(instance: NodeInstance, reasons: tuple[str, ...], *, role: str = "calibrate") -> PlannedNode:
    return PlannedNode(
        instance_id=instance.instance_id, node_id=instance.node.node_id, reasons=tuple(reasons),
        scope_kind="qubit" if instance.qubit is not None else "pair" if instance.pair is not None else "global",
        scope_label=instance.label, role=role,
    )


def _ancestor_instances(instantiated: InstantiatedGraph, instance_id: str) -> set[str]:
    seen: set[str] = set()
    stack = list(instantiated.dependencies.get(instance_id, ()))
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        stack.extend(instantiated.dependencies.get(current, ()))
    return seen


def _in_topological_order(instantiated: InstantiatedGraph, items: list[PlannedNode]) -> list[PlannedNode]:
    order = {instance.instance_id: index for index, instance in enumerate(instantiated.instances)}
    return sorted(items, key=lambda item: order[item.instance_id])


def summarize(plan: MaintainPlan) -> list[str]:
    lines = [
        f"Maintain plan: target={plan.target} scope={plan.scope_label or 'global'} view={plan.view.value} "
        f"graph={plan.graph_id}@{plan.graph_sha256[:12]}"
    ]
    if plan.planned:
        lines.append(f"  {len(plan.planned)} node(s) in dependency order (≤ {plan.estimated_runs} runs):")
        for index, item in enumerate(plan.planned, 1):
            reason = item.reasons[0] if item.reasons else ""
            lines.append(f"    {index}. [{item.role}] {item.instance_id:<28} {reason}")
    else:
        lines.append("  nothing to do (the target chain is fresh)")
    if plan.skipped_fresh:
        lines.append(f"  fresh, skipped: {', '.join(plan.skipped_fresh)}")
    if plan.skipped_unverified:
        lines.append(f"  unverified, not triggered: {', '.join(plan.skipped_unverified)}")
    if plan.skipped_check_only:
        lines.append(f"  check-only, not gating anything planned: {', '.join(plan.skipped_check_only)}")
    for warning in plan.warnings:
        lines.append(f"  ! {warning}")
    return lines


__all__ = ["PlanError", "plan_maintain", "summarize"]
