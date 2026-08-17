"""Node freshness — computed, never stored (AUTOCAL_DESIGN §3.1, §7.1).

Given the graph instances (topological order), a repository view and a wall-clock
``now``, decide for every instance whether it is ``fresh``, ``stale``,
``unverified`` or ``check_only`` and *why*.  Reasons follow the Optimus
``check_state`` criteria: (a) ``ttl_expired``, (b) ``upstream_hash_changed``
(content hash, not timestamps), (c) ``missing``, (d) ``upstream_stale`` /
``upstream_missing``.  ``unverified`` (manual values, no procedure) neither
counts as fresh nor propagates staleness; ``check_only`` nodes are neutral for
themselves and *transparent* for propagation (dependents look through them to
the nearest producing ancestors).

The engine here never imports a concrete procedure kind (A7); it only asks
whether a node *has* a procedure.
"""

from __future__ import annotations

from collections.abc import Mapping

from ..contracts import DataSource, NodeState, NodeStatus, ValueRecord, View
from .graph import InstantiatedGraph, NodeInstance
from .repository import CalibrationRepository


def evaluate(
    instantiated: InstantiatedGraph,
    repository: CalibrationRepository,
    *,
    view: View,
    now: float,
) -> dict[str, NodeStatus]:
    """Freshness of every instance under ``view`` at wall-clock ``now`` (epoch seconds)."""
    statuses: dict[str, NodeStatus] = {}
    for instance in instantiated.instances:
        statuses[instance.instance_id] = _evaluate_one(instance, instantiated, repository, statuses, view=view, now=now)
    return statuses


def _evaluate_one(
    instance: NodeInstance,
    instantiated: InstantiatedGraph,
    repository: CalibrationRepository,
    statuses: Mapping[str, NodeStatus],
    *,
    view: View,
    now: float,
) -> NodeStatus:
    node = instance.node
    keys = instance.scoped_keys()
    if not node.produces:
        return NodeStatus(instance.instance_id, node.node_id, NodeState.CHECK_ONLY, view, keys=keys,
                          notes=("check-only node: judged when run, never stale",))
    if node.procedure is None:
        return NodeStatus(
            instance.instance_id, node.node_id, NodeState.UNVERIFIED, view, keys=keys,
            reasons=("no_procedure: this node cannot be recalibrated automatically",),
        )
    if instance.scope_required:
        return NodeStatus(
            instance.instance_id, node.node_id, NodeState.UNVERIFIED, view, keys=keys,
            reasons=(f"scope_required: evaluate with qubit= or pair= to resolve {list(keys)}",),
        )
    entries: dict[str, ValueRecord] = repository.snapshot(keys, view=view)
    present = [entries[key] for key in keys if key in entries]
    if present and len(present) == len(keys) and all(e.data_source is DataSource.MANUAL for e in present):
        return NodeStatus(
            instance.instance_id, node.node_id, NodeState.UNVERIFIED, view, keys=keys,
            reasons=tuple(f"manual({key}): operator-seeded value, not verified by a procedure" for key in keys),
        )
    reasons: list[str] = []
    notes: list[str] = []
    for key in keys:
        entry = entries.get(key)
        if entry is None:
            reasons.append(f"missing({key})")
            continue
        if entry.data_source is DataSource.MANUAL:
            notes.append(f"manual({key}) alongside calibrated keys")
        age_h = (now - entry.recorded_at) / 3600.0
        if age_h > entry.valid_hours:
            reasons.append(f"ttl_expired({key}): {age_h:.1f}h > {entry.valid_hours:g}h")
    for dep_id in instantiated.effective_dependencies(instance.instance_id):
        dep_status = statuses.get(dep_id)
        if dep_status is None:  # pragma: no cover - instantiate() guarantees topological order
            continue
        if dep_status.state is NodeState.STALE:
            root = dep_status.reasons[0] if dep_status.reasons else "?"
            reasons.append(f"upstream_stale({dep_id}: {root})")
            continue
        if dep_status.state is NodeState.UNVERIFIED:
            notes.append(f"upstream_unverified({dep_id})")
            continue
        if dep_status.state is NodeState.CHECK_ONLY:
            continue
        for dep_key in dep_status.keys:
            current = repository.latest(dep_key, view=view)
            if current is None:
                reasons.append(f"upstream_missing({dep_key})")
                continue
            for entry in present:
                recorded = dict(entry.upstream_hashes).get(dep_key)
                if recorded != current.content_hash:
                    reasons.append(f"upstream_hash_changed({dep_key})")
                    break
    state = NodeState.STALE if reasons else NodeState.FRESH
    return NodeStatus(
        instance.instance_id, node.node_id, state, view,
        reasons=tuple(dict.fromkeys(reasons)), notes=tuple(dict.fromkeys(notes)), keys=keys,
    )


def summarize(statuses: Mapping[str, NodeStatus]) -> dict[str, int]:
    counts = {state.value: 0 for state in NodeState}
    for status in statuses.values():
        counts[status.state.value] += 1
    return counts


__all__ = ["evaluate", "summarize"]
