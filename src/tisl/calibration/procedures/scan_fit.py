"""``scan_fit``: one axis scan → server-owned fit → strategy → parameter proposals.

The common case (most calibration nodes).  Its declaration is deliberately the
simplest of all kinds: a run block with one axis, an analysis name, updates
that map fitter outputs onto the node's ``produces``, and acceptance predicates
over those outputs.
"""

from __future__ import annotations

from ...contracts import NodeOutcome, NodeSpec, RunConfig
from . import ExecutionContext, NodeInstanceRef, ProcedureDescriptor, SubmitPort, ValidationContext, register
from ._common import build_run_config, measured_outcome, check_analysis, check_predicate_fields, check_run_block, check_updates

KIND = "scan_fit"


class ScanFit:
    kind = KIND

    def describe(self) -> ProcedureDescriptor:
        return ProcedureDescriptor(
            kind=KIND,
            summary="Scan one axis, fit with a registered analysis, map fitted quantities to parameters (or only verify).",
            submits_runs=True,
            fields=("run.axis", "analysis", "updates", "accept_when", "retry", "synthetic_truth"),
        )

    def validate(self, node: NodeSpec, ctx: ValidationContext) -> tuple[str, ...]:
        procedure = node.procedure
        assert procedure is not None
        problems: list[str] = []
        # A scan_fit that produces nothing is a *verify* node: it still scans and
        # fits, but only judges (accept_when / loop exit_when).  Producing without
        # updating, or updating without producing, is a declaration mistake.
        if bool(node.produces) != bool(procedure.updates):
            problems.append(
                f"{node.node_id}: {KIND} must declare produces and updates together "
                "(both, for a calibration) or neither (for a verify node)"
            )
        if not node.produces and not procedure.accept_when and node.loop is None:
            problems.append(f"{node.node_id}: a verify {KIND} needs accept_when or a loop to judge anything")
        problems += check_run_block(node, ctx, single_point=False)
        analysis_problems, outputs = check_analysis(node, ctx, default=None)
        problems += analysis_problems
        problems += check_updates(node, ctx, sources=outputs, source_what="an output of the analysis")
        problems += check_predicate_fields(node, procedure.accept_when, outputs, "accept_when")
        return tuple(problems)

    def plan(self, instance: NodeInstanceRef, ctx: ExecutionContext) -> tuple[RunConfig, ...]:
        return (build_run_config(instance, ctx),)

    def execute(self, instance: NodeInstanceRef, ctx: ExecutionContext, submit: SubmitPort) -> NodeOutcome:
        return measured_outcome(instance, ctx, submit, propose=True)


register(ScanFit())
