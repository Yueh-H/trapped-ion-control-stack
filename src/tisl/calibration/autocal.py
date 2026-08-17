"""Bounded AutoCal preview and commit core.

Recipes only produce simulated previews.  Commit deliberately requires a typed,
server-side trusted measurement object and still rejects a simulated candidate.
No request dictionary can promote itself to real evidence.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any

from ..contracts import CalibrationEntry, CalibrationRejected, DataSource
from .graph import CalibrationGraph, CalibrationNode
from .store import CalibrationStore, MIN_FIT_QUALITY

SCHEMA_VERSION = "tisl.autocal/v1"


class AutoCalibrationError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Recipe:
    recipe_id: str
    target_key: str
    fit_field: str
    valid_hours: float
    min_quality: float = MIN_FIT_QUALITY
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "recipe_id": self.recipe_id,
            "target_key": self.target_key,
            "fit_field": self.fit_field,
            "valid_hours": self.valid_hours,
            "min_quality": self.min_quality,
        }


RABI_PI_TIME = Recipe(
    "rabi_pi_time", "raman.t_pi_us", "t_pi", valid_hours=8.0,
)
MS_GATE_PHASE = Recipe(
    "ms_gate_angle_phase", "raman.ms_phase_turns", "phase_turns", valid_hours=4.0,
)
RECIPES: dict[str, Recipe] = {recipe.recipe_id: recipe for recipe in (RABI_PI_TIME, MS_GATE_PHASE)}
DEFAULT_GRAPH = CalibrationGraph((
    CalibrationNode(RABI_PI_TIME.target_key, valid_hours=RABI_PI_TIME.valid_hours),
    CalibrationNode(
        MS_GATE_PHASE.target_key,
        depends_on=(RABI_PI_TIME.target_key,),
        valid_hours=MS_GATE_PHASE.valid_hours,
    ),
))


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

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": SCHEMA_VERSION,
            "recipe_id": self.recipe_id,
            "key": self.key,
            "value": self.value,
            "quality": self.quality.to_dict(),
            "provenance": self.provenance.to_dict(),
            "valid_hours": self.valid_hours,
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


def preview(recipe_id: str, fit: dict[str, Any], *, run_id: str, content_hash: str) -> Candidate:
    """Create a simulated candidate from a declared fit document, never a commit token."""
    try:
        recipe = RECIPES[recipe_id]
    except KeyError as exc:
        raise AutoCalibrationError(f"unknown recipe {recipe_id!r}") from exc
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
        recipe_id=recipe.recipe_id, key=recipe.target_key, value=value, quality=quality,
        provenance=Provenance(run_id=run_id, data_source=DataSource.SOFTWARE_SIM,
                              content_hash=content_hash), valid_hours=recipe.valid_hours,
    )


def commit(
    candidate: Candidate, evidence: TrustedEvidence, store: CalibrationStore, *, now_h: float,
) -> CalibrationEntry:
    """Persist only a quality-approved candidate measured by trusted real evidence."""
    if not isinstance(evidence, TrustedEvidence):
        raise CalibrationRejected("commit requires server-side TrustedEvidence, not a request dictionary")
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
    "AutoCalibrationError", "Candidate", "DEFAULT_GRAPH", "MS_GATE_PHASE", "Provenance", "Quality", "RABI_PI_TIME",
    "RECIPES", "Recipe", "SCHEMA_VERSION", "TrustedEvidence", "commit", "preview", "recipe_catalog",
]
