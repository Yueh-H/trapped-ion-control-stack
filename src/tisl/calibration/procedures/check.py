"""``check``: measure one point, judge it, produce nothing.

A check node participates in the graph as ``check_only``: it never proposes a
parameter and never propagates staleness, but its verdict can gate downstream
work through ``skip_if`` and it can be a loop's exit criterion.  Forcing checks
to be scans would fabricate a fit over a single point — exactly the kind of
plausible-but-meaningless result this platform refuses to produce.
"""

from __future__ import annotations

from ...contracts import NodeOutcome, NodeSpec, RunConfig
from . import ExecutionContext, NodeInstanceRef, ProcedureDescriptor, SubmitPort, ValidationContext, register
from ._common import build_run_config, measured_outcome, check_analysis, check_predicate_fields, check_run_block

KIND = "check"
DEFAULT_ANALYSIS = "snapshot"


class Check:
    kind = KIND

    def describe(self) -> ProcedureDescriptor:
        return ProcedureDescriptor(
            kind=KIND,
            summary="Measure exactly one point and judge it with accept_when; produces nothing.",
            submits_runs=True,
            fields=("run.axis", "analysis", "accept_when", "retry"),
            default_analysis=DEFAULT_ANALYSIS,
        )

    def validate(self, node: NodeSpec, ctx: ValidationContext) -> tuple[str, ...]:
        procedure = node.procedure
        assert procedure is not None
        problems: list[str] = []
        if node.produces:
            problems.append(f"{node.node_id}: {KIND} must not declare produces (it is check-only)")
        if procedure.updates:
            problems.append(f"{node.node_id}: {KIND} must not declare updates")
        if not procedure.accept_when:
            problems.append(f"{node.node_id}: {KIND} needs accept_when, otherwise it judges nothing")
        problems += check_run_block(node, ctx, single_point=True)
        analysis_problems, outputs = check_analysis(node, ctx, default=DEFAULT_ANALYSIS)
        problems += analysis_problems
        problems += check_predicate_fields(node, procedure.accept_when, outputs, "accept_when")
        return tuple(problems)

    def plan(self, instance: NodeInstanceRef, ctx: ExecutionContext) -> tuple[RunConfig, ...]:
        return (build_run_config(instance, ctx),)

    def execute(self, instance: NodeInstanceRef, ctx: ExecutionContext, submit: SubmitPort) -> NodeOutcome:
        return measured_outcome(instance, ctx, submit, propose=False)


register(Check())
