"""Deterministic calibration dependency graph: topology, scope instantiation, freshness.

This module deliberately models only dependencies, scope and freshness.  It does
not know how a calibration is measured (``procedures``), how a value is stored
(``store`` / ``repository``) or how a plan is executed (``runner``).  Nodes are
the pure :class:`~tisl.contracts.NodeSpec` records from ``contracts``; the graph
adds validation (unique ids, resolvable dependencies, scope monotonicity, no
cycles) and the two derived views every other layer needs: a topological order
and per-scope instances.
"""

from __future__ import annotations

from dataclasses import dataclass

from typing import Any

from ..contracts import NodeSpec, Scope, scoped_key


def CalibrationNode(  # noqa: N802 - kept as the historical constructor name
    node_id: str,
    depends_on: tuple[str, ...] = (),
    valid_hours: float | None = None,
    **fields: Any,
) -> NodeSpec:
    """Legacy constructor: a node whose id *is* the key it produces.

    Declarative graphs spell ``produces`` out; this shim keeps the older
    ``CalibrationNode("raman.t_pi_us", valid_hours=8)`` form working by filling
    ``produces=(node_id,)`` when the caller did not declare any.
    """
    if not fields.get("produces"):
        fields["produces"] = (node_id,)
    return NodeSpec(node_id, tuple(depends_on), valid_hours, **fields)


class CalibrationGraphError(ValueError):
    """The declared calibration dependency graph is invalid."""


@dataclass(frozen=True, slots=True)
class CalibrationState:
    """The freshness-relevant snapshot produced when one key was calibrated."""

    content_hash: str
    recorded_at_h: float
    upstream_hashes: tuple[tuple[str, str], ...] = ()

    def upstream_hash(self, key: str) -> str | None:
        return dict(self.upstream_hashes).get(key)


@dataclass(frozen=True, slots=True)
class NodeInstance:
    """A node bound to a concrete scope (``rabi_pi_time[q3]``, ``ms_gate_time[q0_q1]``)."""

    node: NodeSpec
    qubit: int | None = None
    pair: tuple[int, int] | None = None

    def __post_init__(self) -> None:
        if self.qubit is not None and self.pair is not None:
            raise CalibrationGraphError("a node instance is scoped to a qubit or a pair, not both")
        if self.pair is not None:
            low, high = sorted((int(self.pair[0]), int(self.pair[1])))
            if low == high:
                raise CalibrationGraphError(f"pair members must differ, got {self.pair!r}")
            object.__setattr__(self, "pair", (low, high))

    @property
    def label(self) -> str:
        if self.qubit is not None:
            return f"q{self.qubit}"
        if self.pair is not None:
            return f"q{self.pair[0]}_q{self.pair[1]}"
        return ""

    @property
    def instance_id(self) -> str:
        label = self.label
        return f"{self.node.node_id}[{label}]" if label else self.node.node_id

    @property
    def scope_required(self) -> bool:
        """True when this instance is unscoped but its node is per_qubit / per_pair —
        its keys are templates that cannot be resolved without a qubit or pair."""
        return self.qubit is None and self.pair is None and self.node.scope is not Scope.GLOBAL

    def scoped_keys(self) -> tuple[str, ...]:
        """The concrete parameter keys this instance produces (single naming rule: contracts).

        An unscoped instance of a scoped node returns its key *templates* verbatim so
        callers can name what is missing; freshness treats such instances as
        ``unverified(scope_required)`` rather than pretending a base value exists.
        """
        if self.scope_required:
            return tuple(self.node.produces)
        return tuple(
            scoped_key(base, qubit=self.qubit, pair=self.pair)
            for base in self.node.produces
        )


@dataclass(frozen=True, slots=True)
class InstantiatedGraph:
    """Instances in topological order plus the instance-level dependency table."""

    instances: tuple[NodeInstance, ...]
    dependencies: dict[str, tuple[str, ...]]

    def by_id(self, instance_id: str) -> NodeInstance:
        for instance in self.instances:
            if instance.instance_id == instance_id:
                return instance
        raise KeyError(instance_id)

    def effective_dependencies(self, instance_id: str) -> tuple[str, ...]:
        """Dependencies with check-only instances looked *through*.

        A check node produces no keys, so it can neither carry a content hash nor
        go stale itself; if it sat opaquely between two calibrations it would sever
        propagation (``doppler_freq → state_prep_check → qubit_freq``).  Freshness
        and upstream-hash snapshots therefore use the nearest producing ancestors.
        """
        seen: set[str] = set()
        result: list[str] = []

        def walk(current: str) -> None:
            for dep_id in self.dependencies.get(current, ()):
                if dep_id in seen:
                    continue
                seen.add(dep_id)
                if self.by_id(dep_id).node.produces:
                    result.append(dep_id)
                else:
                    walk(dep_id)

        walk(instance_id)
        return tuple(result)


class CalibrationGraph:
    def __init__(self, nodes: tuple[NodeSpec, ...]) -> None:
        self.nodes: dict[str, NodeSpec] = {}
        problems: list[str] = []
        for node in nodes:
            if not isinstance(node, NodeSpec):
                raise CalibrationGraphError("graph nodes must be NodeSpec instances")
            if node.node_id in self.nodes:
                problems.append(f"duplicate node id {node.node_id!r}")
                continue
            self.nodes[node.node_id] = node
        for node in self.nodes.values():
            unknown = [dep for dep in node.depends_on if dep not in self.nodes]
            if unknown:
                problems.append(f"{node.node_id}: unknown dependencies {unknown}")
            for dep in node.depends_on:
                if dep in self.nodes and self.nodes[dep].scope.rank > node.scope.rank:
                    problems.append(
                        f"{node.node_id} ({node.scope}) cannot depend on {dep} "
                        f"({self.nodes[dep].scope}): scope monotonicity violation"
                    )
        if problems:
            raise CalibrationGraphError("; ".join(problems))
        self._order = self._topological_order()

    # --- topology ----------------------------------------------------------

    def _topological_order(self, wanted: tuple[str, ...] | None = None) -> tuple[str, ...]:
        """Dependencies first.  Declaration order breaks ties, so the result is deterministic
        and follows the author's ordering rather than an alphabetical accident."""
        visiting: set[str] = set()
        visited: set[str] = set()
        result: list[str] = []

        def visit(key: str, path: tuple[str, ...]) -> None:
            if key in visiting:
                cycle = " -> ".join(path[path.index(key):] + (key,))
                raise CalibrationGraphError(f"cycle detected at {key}: {cycle}")
            if key in visited:
                return
            visiting.add(key)
            for dependency in self.nodes[key].depends_on:
                visit(dependency, path + (key,))
            visiting.remove(key)
            visited.add(key)
            result.append(key)

        for key in (self.nodes if wanted is None else wanted):
            visit(key, ())
        return tuple(result)

    @property
    def topological_order(self) -> tuple[str, ...]:
        return self._order

    def ancestors(self, node_id: str) -> tuple[str, ...]:
        """All prerequisites (transitively), dependencies first, excluding the node itself."""
        if node_id not in self.nodes:
            raise CalibrationGraphError(f"unknown calibration node {node_id!r}")
        return tuple(key for key in self._topological_order((node_id,)) if key != node_id)

    def closure(self, node_ids: tuple[str, ...]) -> tuple[str, ...]:
        """The requested nodes plus every ancestor, in dependency-first order."""
        for node_id in node_ids:
            if node_id not in self.nodes:
                raise CalibrationGraphError(f"unknown calibration node {node_id!r}")
        return self._topological_order(tuple(node_ids))

    # --- scope instantiation ---------------------------------------------

    def instantiate(
        self,
        node_ids: tuple[str, ...] | None = None,
        *,
        qubit: int | None = None,
        pair: tuple[int, int] | None = None,
    ) -> InstantiatedGraph:
        """Expand nodes into scope instances (dependency closure included).

        * pair target: per_pair nodes become one ``[qI_qJ]`` instance and their
          per_qubit prerequisites expand into both member ``[qN]`` instances;
        * qubit target: per_qubit nodes become ``[qN]``; per_pair nodes cannot be
          instantiated for a single qubit and are rejected;
        * no target: every node is evaluated once on its base keys.
        """
        if qubit is not None and pair is not None:
            raise CalibrationGraphError("instantiate: pass qubit or pair, not both")
        if pair is not None:
            low, high = sorted((int(pair[0]), int(pair[1])))
            if low == high:
                raise CalibrationGraphError(f"instantiate: pair members must differ, got {pair!r}")
            pair = (low, high)
        ordered = self._order if node_ids is None else self.closure(tuple(node_ids))

        def expand(node: NodeSpec) -> list[NodeInstance]:
            if node.scope is Scope.GLOBAL:
                return [NodeInstance(node)]
            if node.scope is Scope.PER_QUBIT:
                if pair is not None:
                    return [NodeInstance(node, qubit=member) for member in pair]
                if qubit is not None:
                    return [NodeInstance(node, qubit=int(qubit))]
                return [NodeInstance(node)]
            if pair is not None:
                return [NodeInstance(node, pair=pair)]
            if qubit is not None:
                raise CalibrationGraphError(
                    f"per_pair node {node.node_id!r} cannot be instantiated for a single qubit"
                )
            return [NodeInstance(node)]

        instances: list[NodeInstance] = []
        seen: set[str] = set()
        for node_id in ordered:
            for instance in expand(self.nodes[node_id]):
                if instance.instance_id not in seen:
                    seen.add(instance.instance_id)
                    instances.append(instance)

        dependencies: dict[str, tuple[str, ...]] = {}
        for instance in instances:
            dep_ids: list[str] = []
            for dep_id in instance.node.depends_on:
                dep_node = self.nodes[dep_id]
                if dep_node.scope is Scope.GLOBAL:
                    dep_ids.append(NodeInstance(dep_node).instance_id)
                elif dep_node.scope is Scope.PER_QUBIT:
                    if instance.pair is not None:
                        dep_ids.extend(
                            NodeInstance(dep_node, qubit=member).instance_id
                            for member in instance.pair
                        )
                    else:
                        dep_ids.append(NodeInstance(dep_node, qubit=instance.qubit).instance_id)
                else:
                    dep_ids.append(NodeInstance(dep_node, pair=instance.pair).instance_id)
            dependencies[instance.instance_id] = tuple(dep_ids)
        return InstantiatedGraph(instances=tuple(instances), dependencies=dependencies)

    # --- freshness (base-key view) ---------------------------------------

    def to_dict(
        self, states: dict[str, CalibrationState], *, now_h: float,
    ) -> dict[str, object]:
        return {
            "schema_version": "tisl.calibration-graph/v1",
            "nodes": [
                {
                    "key": key,
                    "node_id": key,
                    "title": self.nodes[key].title,
                    "scope": self.nodes[key].scope.value,
                    "produces": list(self.nodes[key].produces),
                    "dependencies": list(self.nodes[key].depends_on),
                    "ttl_hours": self.nodes[key].valid_hours,
                    "stale_reasons": list(self.stale_reasons(key, states, now_h=now_h)),
                }
                for key in self._order
            ],
            "recalibration_plan": list(self.recalibration_plan(states, now_h=now_h)),
        }

    def stale_reasons(
        self, key: str, states: dict[str, CalibrationState], *, now_h: float,
    ) -> tuple[str, ...]:
        """Return explicit stale reasons for one node (states keyed by node id); empty means fresh."""
        if key not in self.nodes:
            raise CalibrationGraphError(f"unknown calibration node {key!r}")
        return self._stale_reasons(key, states, now_h=now_h, memo={})

    def _stale_reasons(
        self, key: str, states: dict[str, CalibrationState], *, now_h: float,
        memo: dict[str, tuple[str, ...]],
    ) -> tuple[str, ...]:
        if key in memo:
            return memo[key]
        node = self.nodes[key]
        state = states.get(key)
        reasons: list[str] = []
        if state is None:
            reasons.append("missing")
        else:
            if node.valid_hours is not None and now_h - state.recorded_at_h > node.valid_hours:
                reasons.append("ttl_expired")
            for dependency in node.depends_on:
                dependency_state = states.get(dependency)
                if dependency_state is None:
                    reasons.append(f"upstream_missing:{dependency}")
                elif state.upstream_hash(dependency) != dependency_state.content_hash:
                    reasons.append(f"upstream_hash_changed:{dependency}")
                if self._stale_reasons(dependency, states, now_h=now_h, memo=memo):
                    reasons.append(f"upstream_stale:{dependency}")
        memo[key] = tuple(dict.fromkeys(reasons))
        return memo[key]

    def recalibration_plan(
        self, states: dict[str, CalibrationState], *, now_h: float,
    ) -> tuple[str, ...]:
        """Return stale nodes in dependency-first order."""
        return tuple(
            key for key in self._order
            if self.stale_reasons(key, states, now_h=now_h)
        )


__all__ = [
    "CalibrationGraph",
    "CalibrationGraphError",
    "CalibrationNode",
    "CalibrationState",
    "InstantiatedGraph",
    "NodeInstance",
]
