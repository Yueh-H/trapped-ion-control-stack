"""Declarative calibration graph loader — fail closed, all errors at once.

A graph document (``tisl.autocal-graph/v1``) is data.  Everything it names must
already exist somewhere authoritative: schedule addresses on the declared
profile, fitters and their output fields, synthetic models and their parameters,
adapters, strategies, procedure kinds.  The loader checks all of it *before*
anything runs and reports every problem in one pass, so a graph that drifts from
the registries fails at load time instead of producing a plausible-looking
candidate from a field no fitter ever emitted.

Rule ids (V1–V13) match ``docs/AUTOCAL_DESIGN.html`` §5.2 and the tests.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import Any

from ..analysis import fits
from ..compiler import compile_sequence, default_sequence, profile_store
from ..contracts import (
    CalibrationContractError,
    NodeSpec,
    Predicate,
    Scope,
    is_strict_identifier,
    scoped_key,
    sha256_of,
)
from ..contracts.schedule import addresses as schedule_addresses
from ..registry import all_descriptors as adapter_descriptors
from ..simulation import experiment_catalog
from . import procedures, strategies
from .graph import CalibrationGraph, CalibrationGraphError

GRAPH_SCHEMA_VERSION = "tisl.autocal-graph/v1"
GRAPH_DIR_ENV = "TISL_AUTOCAL_GRAPH_DIR"
BUNDLED_PACKAGE = "tisl.calibration.graphs"
DEFAULT_GRAPH_ID = "reference"

_TOP_LEVEL_FIELDS = frozenset({"schema_version", "graph_id", "profile_id", "defaults", "nodes", "_notes"})
_DEFAULTS_FIELDS = frozenset({"adapter", "shots", "seed"})

#: The circuit used to materialise a profile's reference schedule for address
#: resolution.  Only the address *vocabulary* matters (globals, qubit, channel,
#: block, gate scopes), not the circuit's meaning.
_REFERENCE_QASM = (
    'OPENQASM 2.0;\ninclude "qelib1.inc";\nqreg q[2];\ncreg c[2];\n'
    "h q[0];\ncx q[0],q[1];\nmeasure q -> c;\n"
)


class GraphValidationError(ValueError):
    """The graph document is invalid; ``errors`` holds every problem found."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = list(errors)
        super().__init__(
            "calibration graph validation failed:\n" + "\n".join(f"  - {item}" for item in errors)
        )


@dataclass(frozen=True, slots=True)
class LoadedGraph:
    graph_id: str
    profile_id: str
    defaults: dict[str, Any]
    graph: CalibrationGraph
    sha256: str
    warnings: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    source: str = ""

    def shots_per_submission(self, node: NodeSpec) -> int:
        """Total shots one submission of ``node`` costs: shots per point × points."""
        procedure = node.procedure
        if procedure is None or not procedure.run:
            return 0
        per_point = int(procedure.run.get("shots") or self.defaults.get("shots") or 100)
        axis = procedure.run.get("axis") or {}
        explicit = axis.get("explicit_values")
        points = len(explicit) if isinstance(explicit, (list, tuple)) else int(axis.get("points") or 1)
        return per_point * max(points, 1)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": GRAPH_SCHEMA_VERSION,
            "graph_id": self.graph_id,
            "profile_id": self.profile_id,
            "defaults": dict(self.defaults),
            "graph_sha256": self.sha256,
            "warnings": list(self.warnings),
            "notes": list(self.notes),
            "nodes": [self.graph.nodes[node_id].to_dict() for node_id in self.graph.topological_order],
        }


# --- registry views (the only place the loader touches the outside world) ------

def available_profiles() -> dict[str, Any]:
    """Bundled *and* external (``TISL_PROFILE_DIR``) device profiles — the same set the
    compiler resolves, so an external graph can target an external machine profile."""
    return dict(profile_store.available())


def reference_addresses(profile_id: str) -> frozenset[str]:
    """Scan-address vocabulary of ``profile_id``'s reference schedule.

    Not cached: the available profile set is environment-dependent, and one
    compile per graph load is cheap.
    """
    profile = available_profiles()[profile_id]
    schedule = compile_sequence(default_sequence(_REFERENCE_QASM), profile)
    return frozenset(schedule_addresses(schedule))


def _fitter_outputs(name: str) -> frozenset[str] | None:
    if name not in fits.names():
        return None
    return fits.describe(name).output_names


def _fitter_input_kind(name: str) -> str | None:
    return fits.describe(name).input_kind if name in fits.names() else None


def _fitter_min_points(name: str) -> int | None:
    return fits.describe(name).min_points if name in fits.names() else None


def _model_parameters(model_id: str) -> frozenset[str] | None:
    for entry in experiment_catalog():
        if entry["model_id"] == model_id:
            return frozenset(str(item["parameter_id"]) for item in entry["parameters"])
    return None


def _strategy_parameters(name: str) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    if name not in strategies.names():
        return None
    descriptor = strategies.describe(name)
    return descriptor.required, descriptor.optional


def validation_context(
    profile_id: str,
    *,
    addresses: frozenset[str] | None = None,
    ancestor_produces: frozenset[str] = frozenset(),
) -> procedures.ValidationContext:
    return procedures.ValidationContext(
        profile_id=profile_id,
        addresses=reference_addresses(profile_id) if addresses is None else addresses,
        fitter_outputs=_fitter_outputs,
        fitter_input_kind=_fitter_input_kind,
        fitter_min_points=_fitter_min_points,
        model_parameters=_model_parameters,
        adapter_ids=frozenset(adapter_descriptors()),
        strategy_names=frozenset(strategies.names()),
        strategy_parameters=_strategy_parameters,
        ancestor_produces=ancestor_produces,
    )


# --- parsing -----------------------------------------------------------------------

def graph_sha256(payload: Mapping[str, Any]) -> str:
    """Content hash of a graph document (canonical JSON); stamped on every plan and report."""
    return sha256_of(dict(payload))


def parse_graph(payload: Mapping[str, Any], *, source: str = "<memory>") -> LoadedGraph:
    """Validate a graph document and return the loaded graph, or raise with every error."""
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(payload, Mapping):
        raise GraphValidationError([f"{source}: graph document must be a JSON object"])

    # V1 — schema and unknown fields
    if payload.get("schema_version") != GRAPH_SCHEMA_VERSION:
        raise GraphValidationError([
            f"{source}: schema_version must be {GRAPH_SCHEMA_VERSION!r}, got {payload.get('schema_version')!r}"
        ])
    unknown = sorted(set(payload) - _TOP_LEVEL_FIELDS)
    if unknown:
        errors.append(f"unknown top-level fields {unknown}; known: {sorted(_TOP_LEVEL_FIELDS)}")
    graph_id = payload.get("graph_id")
    if not isinstance(graph_id, str) or not is_strict_identifier(graph_id.replace("-", "_")):
        errors.append(f"graph_id {graph_id!r} must be a lowercase identifier (dashes allowed)")
        graph_id = str(graph_id)
    profile_id = payload.get("profile_id")
    profiles = available_profiles()
    if not isinstance(profile_id, str) or profile_id not in profiles:
        errors.append(
            f"profile_id {profile_id!r} is not an available device profile {sorted(profiles)}"
        )
        raise GraphValidationError(errors)
    defaults = payload.get("defaults")
    if defaults is None:
        defaults = {}
    if not isinstance(defaults, Mapping):
        errors.append("defaults must be a JSON object")
        defaults = {}
    else:
        unknown_defaults = sorted(set(defaults) - _DEFAULTS_FIELDS)
        if unknown_defaults:
            errors.append(f"defaults has unknown fields {unknown_defaults}")
        adapter = defaults.get("adapter")
        if adapter is not None and adapter not in adapter_descriptors():
            errors.append(f"defaults.adapter {adapter!r} is not a registered adapter")
        shots = defaults.get("shots")
        if shots is not None and (isinstance(shots, bool) or not isinstance(shots, int) or shots <= 0):
            errors.append("defaults.shots must be a positive integer")
        seed = defaults.get("seed")
        if seed is not None and (isinstance(seed, bool) or not isinstance(seed, int) or seed < 0):
            errors.append("defaults.seed must be a non-negative integer (RunConfig contract)")
    notes_raw = payload.get("_notes")
    if notes_raw is None:
        notes_raw = []
    if not isinstance(notes_raw, (list, tuple)) or any(not isinstance(item, str) for item in notes_raw):
        errors.append("_notes must be an array of strings")
        notes_raw = []
    notes = tuple(str(item) for item in notes_raw)

    # V2 — nodes: structure via contracts, strict identifiers for declarative graphs
    raw_nodes = payload.get("nodes")
    if not isinstance(raw_nodes, list) or not raw_nodes:
        errors.append("nodes must be a non-empty array")
        raise GraphValidationError(errors)
    specs: list[NodeSpec] = []
    for index, raw in enumerate(raw_nodes):
        try:
            spec = NodeSpec.from_dict(raw)
        except (CalibrationContractError, TypeError, ValueError) as exc:
            # contracts convert every malformed shape to CalibrationContractError; the
            # broader net keeps one bad external file from aborting ``available()``.
            errors.append(f"nodes[{index}]: {exc}")
            continue
        if not is_strict_identifier(spec.node_id):
            errors.append(f"nodes[{index}]: node_id {spec.node_id!r} must match ^[a-z][a-z0-9_]*$")
        specs.append(spec)
    if errors:
        raise GraphValidationError(errors)

    # V3 / V4 — dependency resolution, self-dependency, cycles, scope monotonicity
    try:
        graph = CalibrationGraph(tuple(specs))
    except CalibrationGraphError as exc:
        raise GraphValidationError(errors + [str(exc)]) from exc

    addresses = reference_addresses(profile_id)
    for spec in specs:
        errors += _validate_node(spec, graph, addresses, profile_id, warnings)
    # V14 — a produced key template is owned by exactly one node of that scope; two owners
    # would write the same scoped key and silently overwrite each other's calibration.
    owners: dict[tuple[str, str], list[str]] = {}
    for spec in specs:
        for key in spec.produces:
            owners.setdefault((spec.scope.value, key), []).append(spec.node_id)
    for (scope, key), node_ids in sorted(owners.items()):
        if len(node_ids) > 1:
            errors.append(f"produced key {key!r} ({scope}) is owned by more than one node: {node_ids}")

    if errors:
        raise GraphValidationError(errors)
    return LoadedGraph(
        graph_id=graph_id,
        profile_id=profile_id,
        defaults=dict(defaults),
        graph=graph,
        sha256=graph_sha256(payload),
        warnings=tuple(warnings),
        notes=notes,
        source=source,
    )


def _sample(template: str, scope: Scope) -> str:
    """Address form of a key template under a sample scope (V6 helper)."""
    return procedures.resolve_address(template, scope)


def _scoped_probe(template: str, scope: Scope) -> str:
    """The storage key a real instance would get; raises on templates that cannot be scoped."""
    if scope is Scope.PER_QUBIT:
        return scoped_key(template, qubit=0)
    if scope is Scope.PER_PAIR:
        return scoped_key(template, pair=(0, 1))
    return scoped_key(template)


def _validate_node(
    spec: NodeSpec,
    graph: CalibrationGraph,
    addresses: frozenset[str],
    profile_id: str,
    warnings: list[str],
) -> list[str]:
    problems: list[str] = []
    ancestors = graph.ancestors(spec.node_id)

    # V5 — valid_hours: producing nodes must declare a TTL
    if spec.produces and spec.valid_hours is None:
        problems.append(f"{spec.node_id}: nodes that produce parameters must declare valid_hours")
    if spec.valid_hours is not None and spec.valid_hours > 168.0:
        warnings.append(f"{spec.node_id}: valid_hours {spec.valid_hours:g} exceeds one week")

    # V6 — produces are schedule addresses on the profile (after sample scope binding),
    # and they must survive the single scoped-key naming rule for a real instance.
    for key in spec.produces:
        try:
            resolved = _sample(key, spec.scope)
            _scoped_probe(key, spec.scope)
        except CalibrationContractError as exc:
            problems.append(f"{spec.node_id}: produces {key!r}: {exc}")
            continue
        if resolved not in addresses:
            problems.append(
                f"{spec.node_id}: produces {key!r} (as {resolved!r}) is not a scan address on profile {profile_id!r}"
            )

    procedure = spec.procedure
    if procedure is None:
        if spec.produces:
            warnings.append(f"{spec.node_id}: produces parameters but has no procedure (manual node)")
    else:
        # V7 — kind exists and kind-specific validation
        try:
            kind = procedures.get(procedure.kind)
        except procedures.ProcedureKindError as exc:
            problems.append(f"{spec.node_id}: {exc}")
        else:
            ancestor_produces = frozenset(
                key for ancestor in ancestors for key in graph.nodes[ancestor].produces
            )
            context = validation_context(
                profile_id, addresses=addresses, ancestor_produces=ancestor_produces,
            )
            problems.extend(kind.validate(spec, context))
        # V8 — declared produces == update targets (for kinds that update at all)
        if procedure.updates:
            targets = {update.target for update in procedure.updates}
            if targets != set(spec.produces):
                problems.append(
                    f"{spec.node_id}: produces {sorted(spec.produces)} and update targets "
                    f"{sorted(targets)} must be the same set"
                )

    # V11 — control-flow references
    if spec.skip_if is not None:
        problems += _validate_reference(spec, spec.skip_if.node, ancestors, graph, "skip_if.node")
        target = graph.nodes.get(spec.skip_if.node)
        if target is not None:
            problems += _predicate_fields_of(spec, (spec.skip_if.predicate,), target, "skip_if")
    if spec.loop is not None:
        problems += _validate_reference(spec, spec.loop.back_to, ancestors, graph, "loop.back_to")
        problems += _predicate_fields_of(spec, spec.loop.exit_when, spec, "loop.exit_when")

    if not spec.evidence and spec.depends_on:
        warnings.append(f"{spec.node_id}: no evidence notes for its dependency edges")
    return problems


def _validate_reference(
    spec: NodeSpec, target: str, ancestors: tuple[str, ...], graph: CalibrationGraph, what: str,
) -> list[str]:
    if target not in graph.nodes:
        return [f"{spec.node_id}: {what} {target!r} is not a node"]
    if target not in ancestors:
        return [f"{spec.node_id}: {what} {target!r} must be an ancestor of the node"]
    if graph.nodes[target].scope.rank > spec.scope.rank:
        return [f"{spec.node_id}: {what} {target!r} has a wider scope than the node"]
    return []


def _predicate_fields_of(
    spec: NodeSpec, predicates: tuple[Predicate, ...], source: NodeSpec, what: str,
) -> list[str]:
    """Predicate fields must be outputs of the referenced node's analysis (when it has one)."""
    procedure = source.procedure
    if procedure is None:
        return [f"{spec.node_id}: {what} refers to {source.node_id!r}, which has no procedure to judge"]
    analysis = procedure.analysis
    if analysis is None:
        try:
            analysis = procedures.get(procedure.kind).describe().default_analysis
        except procedures.ProcedureKindError:
            return []  # V7 already reported the unknown kind
        if analysis is None:
            return [f"{spec.node_id}: {what} refers to {source.node_id!r}, which produces no measured quantities"]
    outputs = _fitter_outputs(analysis)
    if outputs is None:
        return []
    return [
        f"{spec.node_id}: {what} field {predicate.field!r} is not an output of {source.node_id!r}'s "
        f"analysis {sorted(outputs)}"
        for predicate in predicates
        if predicate.field not in outputs
    ]


# --- packaging -----------------------------------------------------------------------

def load_graph(path: str | Path) -> LoadedGraph:
    file_path = Path(path)
    try:
        payload = json.loads(file_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise GraphValidationError([f"{file_path}: invalid JSON: {exc}"]) from exc
    loaded = parse_graph(payload, source=str(file_path))
    if loaded.graph_id != file_path.stem:
        raise GraphValidationError([f"{file_path.name}: graph_id {loaded.graph_id!r} must match the file name"])
    return loaded


def builtin() -> dict[str, LoadedGraph]:
    root = files(BUNDLED_PACKAGE)
    result: dict[str, LoadedGraph] = {}
    for resource in sorted(root.iterdir(), key=lambda item: item.name):
        if not resource.name.endswith(".json"):
            continue
        loaded = parse_graph(json.loads(resource.read_text(encoding="utf-8")), source=resource.name)
        if loaded.graph_id != resource.name.removesuffix(".json"):
            raise GraphValidationError([f"{resource.name}: graph_id {loaded.graph_id!r} must match the file name"])
        result[loaded.graph_id] = loaded
    return result


def available(*, directory: str | Path | None = None) -> dict[str, LoadedGraph]:
    """Bundled graphs plus ``TISL_AUTOCAL_GRAPH_DIR``; a bundled id may never be shadowed (V13)."""
    result = builtin()
    target = directory if directory is not None else os.environ.get(GRAPH_DIR_ENV)
    if not target:
        return result
    external = Path(target)
    if not external.is_dir():
        raise GraphValidationError([f"calibration graph directory {external} does not exist"])
    for path_item in sorted(external.glob("*.json")):
        loaded = load_graph(path_item)
        if loaded.graph_id in result:
            raise GraphValidationError([
                f"calibration graph {loaded.graph_id!r} exists in bundled data and {external}; "
                "silent shadowing would make plan identity environment-dependent"
            ])
        result[loaded.graph_id] = loaded
    return result


def load(graph_id: str = DEFAULT_GRAPH_ID, *, directory: str | Path | None = None) -> LoadedGraph:
    graphs = available(directory=directory)
    try:
        return graphs[graph_id]
    except KeyError:
        raise GraphValidationError([
            f"unknown calibration graph {graph_id!r}; available={sorted(graphs)}"
        ]) from None


__all__ = [
    "BUNDLED_PACKAGE",
    "available_profiles",
    "DEFAULT_GRAPH_ID",
    "GRAPH_DIR_ENV",
    "GRAPH_SCHEMA_VERSION",
    "GraphValidationError",
    "LoadedGraph",
    "available",
    "builtin",
    "graph_sha256",
    "load",
    "load_graph",
    "parse_graph",
    "reference_addresses",
    "validation_context",
]
