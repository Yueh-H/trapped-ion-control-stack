"""``derive``: no measurement — compute ``produces`` from upstream parameters.

Some parameters are relations, not observations (a gate time implied by a
detuning through a declared loop count).  A derive node submits nothing; when an
upstream value changes its content hash, the node becomes stale and re-deriving
is free.  Its ``updates[].source`` must be a key produced by an ancestor, and the
coefficients live in the JSON, reviewable.
"""

from __future__ import annotations

from ...contracts import DataSource, NodeOutcome, NodeSpec, Proposal, RunConfig, Verdict
from .. import strategies
from . import ExecutionContext, NodeInstanceRef, ProcedureDescriptor, SubmitPort, ValidationContext, register
from ._common import check_updates

#: Weakest-first: a derived value is only as trustworthy as its least trustworthy source.
_SOURCE_RANK = (DataSource.MANUAL, DataSource.SOFTWARE_SIM, DataSource.PHOTON_SIM, DataSource.REAL)
_CLAIM_OF_SOURCE = {
    DataSource.MANUAL: "implemented", DataSource.SOFTWARE_SIM: "software_simulated",
    DataSource.PHOTON_SIM: "photon_simulated", DataSource.REAL: "electrically_verified",
}

KIND = "derive"


class Derive:
    kind = KIND

    def describe(self) -> ProcedureDescriptor:
        return ProcedureDescriptor(
            kind=KIND,
            summary="Compute produces from ancestor parameters through a strategy; submits no run.",
            submits_runs=False,
            fields=("updates",),
        )

    def validate(self, node: NodeSpec, ctx: ValidationContext) -> tuple[str, ...]:
        procedure = node.procedure
        assert procedure is not None
        problems: list[str] = []
        if not node.produces:
            problems.append(f"{node.node_id}: {KIND} must declare produces")
        if not procedure.updates:
            problems.append(f"{node.node_id}: {KIND} must declare at least one update")
        if procedure.run:
            problems.append(f"{node.node_id}: {KIND} submits no run; remove the run block")
        if procedure.analysis is not None:
            problems.append(f"{node.node_id}: {KIND} has no analysis")
        if procedure.accept_when:
            problems.append(f"{node.node_id}: {KIND} has no measured quantities to judge; remove accept_when")
        if procedure.synthetic_truth:
            problems.append(f"{node.node_id}: {KIND} has no synthetic model; remove synthetic_truth")
        if not node.depends_on:
            problems.append(f"{node.node_id}: {KIND} must depend on the nodes that produce its sources")
        problems += check_updates(
            node, ctx, sources=ctx.ancestor_produces, source_what="produced by an ancestor node",
        )
        return tuple(problems)

    def plan(self, instance: NodeInstanceRef, ctx: ExecutionContext) -> tuple[RunConfig, ...]:
        return ()

    def execute(self, instance: NodeInstanceRef, ctx: ExecutionContext, submit: SubmitPort) -> NodeOutcome:
        node = instance.node
        procedure = node.procedure
        assert procedure is not None
        if ctx.dry_run:
            # Nothing upstream is staged during a dry run, so the only honest answer is
            # *what* would be derived from *which* keys — not a fabricated value.
            sources_note = ", ".join(f"{u.target} <- {u.strategy}({instance.key(u.source)})" for u in procedure.updates)
            return NodeOutcome(notes=(f"dry_run: derive would propose {sources_note}",))
        quantities: dict[str, float] = {}
        sources: list[DataSource] = []
        missing: list[str] = []
        for update in procedure.updates:
            key = instance.key(update.source)
            record = ctx.read(key)
            if record is None:
                missing.append(key)
                continue
            quantities[update.source] = record.value
            sources.append(record.data_source)
        if missing:
            return NodeOutcome(
                quantities=quantities, verdict=Verdict(False, tuple(f"missing upstream value {k}" for k in missing)),
                fault_kind="stale_data", fault_message=f"upstream values missing: {missing}",
            )
        weakest = min(sources, key=_SOURCE_RANK.index) if sources else DataSource.SOFTWARE_SIM
        proposals: list[Proposal] = []
        notes: list[str] = []
        for update in procedure.updates:
            value = strategies.apply(update.strategy, quantities, update)
            if value is None:
                notes.append(f"{update.target}: strategy {update.strategy!r} declined to propose")
                continue
            proposals.append(Proposal(
                key=instance.key(update.target), value=value, data_source=weakest,
                valid_hours=float(node.valid_hours or 0.0) or 1.0, procedure_kind=KIND,
                node_id=node.node_id, graph_sha256=ctx.graph_sha256, maintain_id=ctx.maintain_id,
                upstream_hashes=ctx.upstream_hashes, scope_kind=instance.scope_kind,
                scope_label=instance.scope_label,
            ))
        if not proposals:
            return NodeOutcome(quantities=quantities, verdict=Verdict(False, tuple(notes)),
                               fault_kind="fit_failed", fault_message="derive produced no proposal", notes=tuple(notes))
        return NodeOutcome(quantities=quantities, proposals=tuple(proposals), verdict=Verdict(True),
                           claim_level=_CLAIM_OF_SOURCE[weakest], notes=tuple(notes))


register(Derive())
