"""Small, deterministic calibration dependency graph.

This module deliberately models only freshness and ordering.  It does not know
how a calibration is measured or persisted; those concerns stay in ``autocal``
and ``store`` respectively.
"""

from __future__ import annotations

from dataclasses import dataclass


class CalibrationGraphError(ValueError):
    """The declared calibration dependency graph is invalid."""


@dataclass(frozen=True, slots=True)
class CalibrationNode:
    key: str
    dependencies: tuple[str, ...] = ()
    ttl_hours: float = 8.0

    def __post_init__(self) -> None:
        if not self.key:
            raise CalibrationGraphError("calibration key must not be empty")
        if self.ttl_hours <= 0:
            raise CalibrationGraphError(f"{self.key}: ttl_hours must be positive")


@dataclass(frozen=True, slots=True)
class CalibrationState:
    """The freshness-relevant snapshot produced when one node was calibrated."""

    content_hash: str
    recorded_at_h: float
    upstream_hashes: tuple[tuple[str, str], ...] = ()

    def upstream_hash(self, key: str) -> str | None:
        return dict(self.upstream_hashes).get(key)


class CalibrationGraph:
    def __init__(self, nodes: tuple[CalibrationNode, ...]) -> None:
        self.nodes = {node.key: node for node in nodes}
        if len(self.nodes) != len(nodes):
            raise CalibrationGraphError("calibration node keys must be unique")
        for node in nodes:
            unknown = set(node.dependencies) - set(self.nodes)
            if unknown:
                raise CalibrationGraphError(f"{node.key}: unknown dependencies {sorted(unknown)}")
        self._order = self._topological_order()

    def _topological_order(self) -> tuple[str, ...]:
        visiting: set[str] = set()
        visited: set[str] = set()
        result: list[str] = []

        def visit(key: str) -> None:
            if key in visiting:
                raise CalibrationGraphError(f"cycle detected at {key}")
            if key in visited:
                return
            visiting.add(key)
            for dependency in self.nodes[key].dependencies:
                visit(dependency)
            visiting.remove(key)
            visited.add(key)
            result.append(key)

        for key in self.nodes:
            visit(key)
        return tuple(result)

    @property
    def topological_order(self) -> tuple[str, ...]:
        return self._order

    def to_dict(
        self, states: dict[str, CalibrationState], *, now_h: float,
    ) -> dict[str, object]:
        return {
            "schema_version": "tisl.calibration-graph/v1",
            "nodes": [
                {
                    "key": key,
                    "dependencies": list(self.nodes[key].dependencies),
                    "ttl_hours": self.nodes[key].ttl_hours,
                    "stale_reasons": list(self.stale_reasons(key, states, now_h=now_h)),
                }
                for key in self._order
            ],
            "recalibration_plan": list(self.recalibration_plan(states, now_h=now_h)),
        }

    def stale_reasons(
        self, key: str, states: dict[str, CalibrationState], *, now_h: float,
    ) -> tuple[str, ...]:
        """Return explicit stale reasons; an empty tuple means fresh."""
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
            if now_h - state.recorded_at_h > node.ttl_hours:
                reasons.append("ttl_expired")
            for dependency in node.dependencies:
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


__all__ = ["CalibrationGraph", "CalibrationGraphError", "CalibrationNode", "CalibrationState"]
