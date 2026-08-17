"""Bounded AutoCal preview and commit core.

Recipes are the *preview-level projection* of the bundled declarative graph:
every node that submits a run and produces a parameter is one recipe (its first
update's target and source field, its TTL, its r² acceptance threshold).  There
is no second list to drift from the graph.  Recipes only produce simulated
previews.  Commit deliberately requires a typed, server-side trusted measurement
object and still rejects a simulated candidate.  No request dictionary can
promote itself to real evidence.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any

from ..contracts import CalibrationEntry, CalibrationRejected, DataSource, scoped_key
from . import dag
from .graph import CalibrationGraph
from .store import CalibrationStore, MIN_FIT_QUALITY

SCHEMA_VERSION = "tisl.autocal/v1"


class AutoCalibrationError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Recipe:
    recipe_id: str
    target_key: str          # a key *template* for per_qubit / per_pair recipes ({q}, {i}/{j})
    fit_field: str
    valid_hours: float
    min_quality: float = MIN_FIT_QUALITY
    schema_version: str = SCHEMA_VERSION
    scope: str = "global"
    graph_id: str = ""
    graph_sha256: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "recipe_id": self.recipe_id,
            "target_key": self.target_key,
            "fit_field": self.fit_field,
            "valid_hours": self.valid_hours,
            "min_quality": self.min_quality,
            "scope": self.scope,
            "graph_id": self.graph_id,
            "graph_sha256": self.graph_sha256,
        }


def recipes_from(loaded: dag.LoadedGraph) -> tuple[Recipe, ...]:
    """Project a loaded graph onto recipes: one per node that submits a run and
    produces a parameter (kind-agnostic — no kind id is consulted, only the shape)."""
    recipes: list[Recipe] = []
    for node_id in loaded.graph.topological_order:
        node = loaded.graph.nodes[node_id]
        procedure = node.procedure
        if procedure is None or not procedure.run or not node.produces or not procedure.updates:
            continue
        update = procedure.updates[0]
        threshold = next(
            (predicate.value for predicate in procedure.accept_when
             if predicate.field == "r_squared" and predicate.op in (">=", ">")),
            MIN_FIT_QUALITY,
        )
        assert node.valid_hours is not None  # V5: producing nodes declare a TTL
        recipes.append(Recipe(
            recipe_id=node_id, target_key=update.target, fit_field=update.source,
            valid_hours=float(node.valid_hours), min_quality=threshold,
            scope=node.scope.value, graph_id=loaded.graph_id, graph_sha256=loaded.sha256,
        ))
    return tuple(recipes)


#: The bundled reference graph is the single truth behind the legacy recipe / graph
#: surfaces.  Loading validates it (rules V1–V13), so a drifted graph fails at import.
REFERENCE_GRAPH: dag.LoadedGraph = dag.builtin()[dag.DEFAULT_GRAPH_ID]
RECIPES: dict[str, Recipe] = {recipe.recipe_id: recipe for recipe in recipes_from(REFERENCE_GRAPH)}
RABI_PI_TIME = RECIPES["rabi_pi_time"]
DEFAULT_GRAPH: CalibrationGraph = REFERENCE_GRAPH.graph


@dataclass(frozen=True, slots=True)
class Quality:
    r_squared: float
    accepted: bool
    threshold: float

    def to_dict(self) -> dict[str, float | bool]:
        return {
            "r_squared": self.r_squared,
            "accepted": self.accepted,
            "threshold": self.threshold,
        }


@dataclass(frozen=True, slots=True)
class Provenance:
    run_id: str
    data_source: DataSource
    content_hash: str
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, str]:
        return {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "data_source": self.data_source.value,
            "content_hash": self.content_hash,
        }


@dataclass(frozen=True, slots=True)
class Candidate:
    recipe_id: str
    key: str
    value: float
    quality: Quality
    provenance: Provenance
    valid_hours: float
    scope: str = "global"
    scoped: bool = True  # False when a per_qubit / per_pair recipe was previewed without a scope

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": SCHEMA_VERSION,
            "recipe_id": self.recipe_id,
            "key": self.key,
            "value": self.value,
            "quality": self.quality.to_dict(),
            "provenance": self.provenance.to_dict(),
            "valid_hours": self.valid_hours,
            "scope": self.scope,
            "scoped": self.scoped,
            "commit_eligible": False,
            "does_not_prove": [
                "the true value of any physical calibration parameter",
                "that a simulated candidate is safe to persist",
            ],
        }


@dataclass(frozen=True, slots=True)
class TrustedEvidence:
    """Capability object created by a trusted server-side measurement boundary."""

    run_id: str
    content_hash: str
    data_source: DataSource = DataSource.REAL

    def __post_init__(self) -> None:
        if self.data_source is not DataSource.REAL:
            raise CalibrationRejected("trusted evidence must be real hardware evidence")


def recipe_catalog() -> tuple[Recipe, ...]:
    return tuple(RECIPES.values())


def preview(
    recipe_id: str,
    fit: dict[str, Any],
    *,
    run_id: str,
    content_hash: str,
    qubit: int | None = None,
    pair: tuple[int, int] | None = None,
) -> Candidate:
    """Create a simulated candidate from a declared fit document, never a commit token.

    ``qubit`` / ``pair`` bind a per_qubit / per_pair recipe's key template to a concrete
    key; without them the candidate keeps the template and says so (``scoped=False``).
    """
    try:
        recipe = RECIPES[recipe_id]
    except KeyError as exc:
        raise AutoCalibrationError(f"unknown recipe {recipe_id!r}") from exc
    if qubit is not None and pair is not None:
        raise AutoCalibrationError("pass qubit or pair, not both")
    if recipe.scope == "global" and (qubit is not None or pair is not None):
        raise AutoCalibrationError(f"recipe {recipe_id!r} is global; it takes no qubit or pair")
    if recipe.scope == "per_pair" and qubit is not None:
        raise AutoCalibrationError(f"recipe {recipe_id!r} is per_pair; pass pair=(i, j)")
    if recipe.scope == "per_qubit" and pair is not None:
        raise AutoCalibrationError(f"recipe {recipe_id!r} is per_qubit; pass qubit=n, not a pair")
    key = recipe.target_key
    scoped = True
    if recipe.scope != "global":
        if qubit is None and pair is None:
            scoped = False
        else:
            try:
                key = scoped_key(recipe.target_key, qubit=qubit, pair=pair)
            except ValueError as exc:
                raise AutoCalibrationError(str(exc)) from exc
    try:
        raw_value = fit[recipe.fit_field] if recipe.fit_field in fit else fit["value"]
        value = float(raw_value)
        r_squared = float(fit["r_squared"])
    except (KeyError, TypeError, ValueError) as exc:
        raise AutoCalibrationError("fit requires finite 'value' and 'r_squared'") from exc
    if not (math.isfinite(value) and math.isfinite(r_squared)):
        raise AutoCalibrationError("fit values must be finite")
    quality = Quality(r_squared=r_squared, accepted=r_squared >= recipe.min_quality,
                      threshold=recipe.min_quality)
    return Candidate(
        recipe_id=recipe.recipe_id, key=key, value=value, quality=quality,
        provenance=Provenance(run_id=run_id, data_source=DataSource.SOFTWARE_SIM,
                              content_hash=content_hash), valid_hours=recipe.valid_hours,
        scope=recipe.scope, scoped=scoped,
    )


def commit(
    candidate: Candidate, evidence: TrustedEvidence, store: CalibrationStore, *, now_h: float,
) -> CalibrationEntry:
    """Persist only a quality-approved candidate measured by trusted real evidence."""
    if not isinstance(evidence, TrustedEvidence):
        raise CalibrationRejected("commit requires server-side TrustedEvidence, not a request dictionary")
    if not candidate.scoped or "{" in candidate.key:
        raise CalibrationRejected(
            f"candidate key {candidate.key!r} is an unbound scope template; preview with qubit or pair "
            "so the value names one concrete parameter before it can be committed"
        )
    if candidate.provenance.data_source is not DataSource.REAL:
        raise CalibrationRejected("simulated preview candidates can never be committed")
    if not candidate.quality.accepted:
        raise CalibrationRejected("candidate quality did not pass the recipe threshold")
    if candidate.provenance.run_id != evidence.run_id or candidate.provenance.content_hash != evidence.content_hash:
        raise CalibrationRejected("candidate provenance does not match trusted evidence")
    entry = CalibrationEntry(
        key=candidate.key, value=candidate.value, data_source=evidence.data_source,
        r_squared=candidate.quality.r_squared, measured_by_run=evidence.run_id,
        valid_hours=candidate.valid_hours, recorded_at_h=now_h,
    )
    return store.propose(entry)


__all__ = [
    "AutoCalibrationError", "Candidate", "DEFAULT_GRAPH", "Provenance", "Quality", "RABI_PI_TIME",
    "RECIPES", "REFERENCE_GRAPH", "Recipe", "SCHEMA_VERSION", "TrustedEvidence", "commit", "preview",
    "recipe_catalog", "recipes_from",
]
