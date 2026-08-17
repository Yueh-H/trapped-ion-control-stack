"""Procedure kinds: the registry behind a calibration node's body.

A node's shell (dependencies, scope, freshness) is understood by the graph engine;
its body — *how* the calibration is measured and turned into proposals — is a
``kind`` resolved through this registry.  The engine never imports a concrete
kind (architecture rule A7); it only asks the registry to ``describe`` and
``validate`` a node.  Execution (``plan`` / ``execute``) joins the contract in
the runner phase; validation lives here so the graph loader can fail closed on
kind-specific mistakes before anything runs.

Adding a kind = one module that calls :func:`register`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from ...contracts import (
    CalibrationContractError,
    NodeOutcome,
    NodeSpec,
    RunConfig,
    RunResult,
    Scope,
    ValueRecord,
    View,
    has_literal_qubit_address,
    scoped_key,
)

_PLACEHOLDER_QUBIT = "{q}"
_PLACEHOLDER_PAIR = ("{i}", "{j}")


def resolve_address(template: str, scope: Scope) -> str:
    """Substitute scope placeholders with a sample scope, rejecting placeholders that
    do not belong to ``scope`` (a global node cannot carry ``{q}``)."""
    has_qubit = _PLACEHOLDER_QUBIT in template
    has_pair = any(token in template for token in _PLACEHOLDER_PAIR)
    if scope is Scope.GLOBAL and (has_qubit or has_pair):
        raise CalibrationContractError(f"{template!r}: a global node cannot carry scope placeholders")
    if scope is not Scope.GLOBAL and has_literal_qubit_address(template):
        raise CalibrationContractError(
            f"{template!r}: a {scope} node must address qubits through a placeholder, not a fixed index"
        )
    if scope is Scope.PER_QUBIT:
        if has_pair:
            raise CalibrationContractError(f"{template!r}: a per_qubit node cannot carry pair placeholders")
        return template.replace(_PLACEHOLDER_QUBIT, "0")
    if scope is Scope.PER_PAIR:
        if has_qubit:
            raise CalibrationContractError(f"{template!r}: a per_pair node cannot carry the {{q}} placeholder")
        return template.replace(_PLACEHOLDER_PAIR[0], "0").replace(_PLACEHOLDER_PAIR[1], "1")
    return template


class ProcedureKindError(ValueError):
    """A procedure kind is unknown or registered twice."""


@dataclass(frozen=True, slots=True)
class ProcedureDescriptor:
    kind: str
    summary: str
    submits_runs: bool
    fields: tuple[str, ...]
    #: Analysis used when the node declares none (``None`` = analysis is required or absent).
    default_analysis: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "summary": self.summary,
            "submits_runs": self.submits_runs,
            "fields": list(self.fields),
            "default_analysis": self.default_analysis,
        }


@dataclass(frozen=True, slots=True)
class ValidationContext:
    """Everything a kind may consult while validating one node.

    All lookups are injected callables / frozen sets so kinds stay ignorant of
    where registries live and tests can validate without the real profile.
    """

    profile_id: str
    addresses: frozenset[str]
    fitter_outputs: Callable[[str], frozenset[str] | None]
    fitter_input_kind: Callable[[str], str | None]
    fitter_min_points: Callable[[str], int | None]
    model_parameters: Callable[[str], frozenset[str] | None]
    adapter_ids: frozenset[str]
    strategy_names: frozenset[str]
    #: name -> (required, optional) parameter names, or None for an unknown strategy
    strategy_parameters: Callable[[str], tuple[tuple[str, ...], tuple[str, ...]] | None]
    ancestor_produces: frozenset[str] = field(default_factory=frozenset)

    def resolve_address(self, template: str, scope: Scope) -> str:
        """Bind an address template to a sample scope (q=0 / pair 0,1) for resolution.

        Only placeholders are substituted; the storage suffix (``.q0``) is *not*
        added because it is not part of the schedule address vocabulary.
        """
        return resolve_address(template, scope)


class SubmitFailure(RuntimeError):
    """The submit port could not produce a completed ``RunResult``.

    ``fault_kind`` is a ``core.faults.FaultKind`` value; the runner decides retry
    from its intrinsic retryability.  Kinds stay strings here so contracts and
    procedures never import ``core``.
    """

    def __init__(self, fault_kind: str, message: str) -> None:
        super().__init__(message)
        self.fault_kind = fault_kind


SubmitPort = Callable[[RunConfig], RunResult]


@dataclass(frozen=True, slots=True)
class NodeInstanceRef:
    """The scope binding a kind needs at execution time (mirrors ``graph.NodeInstance``)."""

    node: NodeSpec
    instance_id: str
    qubit: int | None = None
    pair: tuple[int, int] | None = None

    @property
    def scope_kind(self) -> str:
        if self.qubit is not None:
            return "qubit"
        if self.pair is not None:
            return "pair"
        return "global"

    @property
    def scope_label(self) -> str:
        if self.qubit is not None:
            return f"q{self.qubit}"
        if self.pair is not None:
            return f"q{self.pair[0]}_q{self.pair[1]}"
        return ""

    def key(self, template: str) -> str:
        return scoped_key(template, qubit=self.qubit, pair=self.pair)

    def qubits(self) -> tuple[int, ...]:
        if self.qubit is not None:
            return (self.qubit,)
        if self.pair is not None:
            return self.pair
        return (0,)


@dataclass(frozen=True, slots=True)
class ExecutionContext:
    """Everything a kind may consult while planning / executing one instance."""

    profile_id: str
    defaults: Mapping[str, Any]
    view: View
    now: float
    graph_sha256: str
    maintain_id: str
    dry_run: bool
    read: Callable[[str], ValueRecord | None]           # latest value for a scoped key under ``view``
    upstream_hashes: tuple[tuple[str, str], ...] = ()   # snapshot the runner took for this instance
    adapter_override: str | None = None
    seed_override: int | None = None


class ProcedureKind(Protocol):
    kind: str

    def describe(self) -> ProcedureDescriptor: ...

    def validate(self, node: NodeSpec, ctx: ValidationContext) -> tuple[str, ...]:
        """Return kind-specific problems for ``node``; an empty tuple means valid."""
        ...

    def plan(self, instance: NodeInstanceRef, ctx: ExecutionContext) -> tuple[RunConfig, ...]:
        """The runs this instance *would* submit (dry-run visible; empty for derive)."""
        ...

    def execute(self, instance: NodeInstanceRef, ctx: ExecutionContext, submit: SubmitPort) -> NodeOutcome:
        """Run the procedure and return a NodeOutcome.  Never raises for run failures."""
        ...


_REGISTRY: dict[str, ProcedureKind] = {}


def register(kind: ProcedureKind) -> None:
    if kind.kind in _REGISTRY:
        raise ProcedureKindError(f"procedure kind {kind.kind!r} is already registered")
    _REGISTRY[kind.kind] = kind


def get(name: str) -> ProcedureKind:
    try:
        return _REGISTRY[name]
    except KeyError:
        raise ProcedureKindError(
            f"unknown procedure kind {name!r}; known: {sorted(_REGISTRY)}"
        ) from None


def names() -> list[str]:
    return sorted(_REGISTRY)


def catalog() -> list[dict[str, object]]:
    return [_REGISTRY[name].describe().to_dict() for name in names()]


# Built-in kinds register themselves on import, exactly like ``analysis.fits``.
from . import check as _check  # noqa: E402,F401
from . import derive as _derive  # noqa: E402,F401
from . import scan_fit as _scan_fit  # noqa: E402,F401

__all__ = [
    "ExecutionContext",
    "NodeInstanceRef",
    "ProcedureDescriptor",
    "SubmitFailure",
    "SubmitPort",
    "resolve_address",
    "ProcedureKind",
    "ProcedureKindError",
    "ValidationContext",
    "catalog",
    "get",
    "names",
    "register",
]
