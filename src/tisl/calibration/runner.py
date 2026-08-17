"""Maintain runner — executes a plan through the node execution state machine (§3.3, §8).

Scope buckets run in plan order (global → member qubits → pair).  Every planned
instance is one small state machine: ``skip_if`` before RUNNING, bounded retries
only for faults whose ``FaultKind`` is intrinsically retryable, bounded loops
back to an ancestor when ``exit_when`` is not met, cancellation converging to
``interrupted``, and ``stop_on_error`` aborting the rest after a non-retryable
failure.  Successful proposals are staged through the repository's guards
(bounds / max_delta / drift); a rejected proposal is a failed calibration, not a
silent drop.  Everything is journaled; the report states its evidence grade.

The engine never imports a concrete procedure kind (A7); kinds are resolved
through the registry by name and drive one transition each.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

from ..contracts import (
    ClaimLevel,
    MaintainBudget,
    MaintainPlan,
    MaintainReport,
    NodeExecOutcome,
    NodeExecPhase,
    NodeExecutionRecord,
    NodeOutcome,
    NodeSpec,
    PlannedNode,
    Proposal,
    ProposalGuards,
    RunResult,
    Tier,
    ValueRecord,
    Verdict,
    View,
)
from ..core.faults import FaultKind
from .dag import LoadedGraph
from .graph import InstantiatedGraph, NodeInstance
from .procedures import ExecutionContext, NodeInstanceRef, SubmitFailure, SubmitPort, get as get_kind
from .repository import SqliteCalibrationRepository

Clock = Callable[[], float]
CancelFlag = Callable[[], bool]

_OUTCOME_RANK = {"completed": 0, "failed": 1, "interrupted": 2}  # stop-wins when merging
_CLAIM_ORDER = [level.value for level in ClaimLevel]


def _never_cancel() -> bool:
    return False


def _refuse_submit(cfg: object) -> RunResult:
    """The port a dry run hands to kinds: submitting is a contract violation, not a run."""
    raise SubmitFailure(FaultKind.CONFIG.value, "dry run: submission is not permitted")


@dataclass
class _Ledger:
    records: list[NodeExecutionRecord] = field(default_factory=list)
    quantities: dict[str, dict[str, float]] = field(default_factory=dict)  # instance_id → last quantities
    staged: list[str] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)
    runs_used: int = 0
    shots_used: int = 0
    claim_levels: list[str] = field(default_factory=list)


class MaintainRunner:
    """Bind a loaded graph, a repository and a submit port; then ``run(plan)``."""

    def __init__(
        self,
        loaded: LoadedGraph,
        repository: SqliteCalibrationRepository,
        submit: SubmitPort,
        *,
        clock: Clock,
        actor: str = "maintain",
        adapter_override: str | None = None,
        seed_override: int | None = None,
    ) -> None:
        self._loaded = loaded
        self._repository = repository
        self._submit = submit
        self._clock = clock
        self._actor = actor
        self._adapter_override = adapter_override
        self._seed_override = seed_override

    # --- public --------------------------------------------------------------------

    def run(
        self,
        plan: MaintainPlan,
        *,
        dry_run: bool = False,
        stop_on_error: bool = True,
        cancel: CancelFlag | None = None,
        budget: MaintainBudget | None = None,
    ) -> MaintainReport:
        cancel = cancel or _never_cancel
        budget = budget or plan.budget
        maintain_id = f"maintain-{uuid.uuid4().hex[:12]}"
        started = self._clock()
        instantiated = self._loaded.graph.instantiate(
            (plan.target,), qubit=_qubit_of(plan), pair=_pair_of(plan),
        )
        self._repository.begin_maintain(
            maintain_id=maintain_id, target=plan.target, scope_label=plan.scope_label, view=plan.view,
            graph_sha256=plan.graph_sha256, started_at=started, plan=plan.to_dict(),
        )
        ledger = _Ledger()
        outcome = "completed"
        not_started: list[str] = []
        pending = list(plan.planned)
        index = 0
        iterations: dict[str, int] = {}
        aborted = False
        while index < len(pending):
            item = pending[index]
            if aborted:
                not_started.append(item.instance_id)
                index += 1
                continue
            if cancel():
                self._record(ledger, maintain_id, item, NodeExecOutcome.STOPPED, NodeOutcome(), 1,
                             iterations.get(item.instance_id, 0), self._clock())
                outcome = "interrupted"
                aborted = True
                index += 1
                continue
            if self._clock() - started > budget.max_wall_s:
                self._record(ledger, maintain_id, item, NodeExecOutcome.FAILED,
                             NodeOutcome(fault_kind=FaultKind.CONFIG.value,
                                         fault_message="maintain wall-clock budget exhausted before this node"),
                             1, iterations.get(item.instance_id, 0), self._clock())
                outcome = "failed"
                aborted = True
                index += 1
                continue
            instance = instantiated.by_id(item.instance_id)
            if self._skip(instance, ledger):
                self._record(ledger, maintain_id, item, NodeExecOutcome.SKIPPED,
                             NodeOutcome(notes=("skip_if satisfied",)), 1,
                             iterations.get(item.instance_id, 0), self._clock())
                index += 1
                continue
            final, verdict_ok = self._attempts(instance, item, instantiated, maintain_id, plan, dry_run, ledger,
                                               iterations.get(item.instance_id, 0), cancel, budget, started)
            if final is NodeExecOutcome.STOPPED:
                outcome = "interrupted"
                aborted = True
                index += 1
                continue
            if final is NodeExecOutcome.FAILED:
                outcome = "failed"
                if stop_on_error:
                    aborted = True
                index += 1
                continue
            # T3-3 — bounded loop back to an ancestor when exit_when is not met
            loop = instance.node.loop
            if loop is not None and not dry_run:
                quantities = ledger.quantities.get(item.instance_id, {})
                if not all(predicate.evaluate(quantities) for predicate in loop.exit_when):
                    done = iterations.get(item.instance_id, 0)
                    if done + 1 < loop.max_iterations:
                        back_index = _index_of_ancestor(pending, instantiated, item, loop.back_to, index)
                        if back_index is not None:
                            iterations[item.instance_id] = done + 1
                            index = back_index
                            continue
                    self._record(ledger, maintain_id, item, NodeExecOutcome.FAILED,
                                 NodeOutcome(quantities=quantities, fault_kind=FaultKind.FAILED_ACCEPTANCE.value,
                                             fault_message="loop exit_when not met within max_iterations",
                                             verdict=Verdict(False, ("exit_when not met",))),
                                 1, done + 1, self._clock())
                    outcome = "failed"
                    if stop_on_error:
                        aborted = True
            index += 1
        ended = self._clock()
        notes: list[str] = []
        if ended - started > budget.max_wall_s and outcome == "completed":
            outcome = "failed"
            notes.append(f"wall-clock budget {budget.max_wall_s:g}s exceeded ({ended - started:.1f}s); the last run finished late")
        claim = min(ledger.claim_levels, key=_CLAIM_ORDER.index) if ledger.claim_levels else (
            ClaimLevel.PLANNED_ONLY.value if dry_run else ClaimLevel.IMPLEMENTED.value
        )
        report = MaintainReport(
            maintain_id=maintain_id, plan=plan, dry_run=dry_run, started_at=started, ended_at=ended,
            outcome=outcome, claim_level=claim, records=tuple(ledger.records),
            runs_used=ledger.runs_used, shots_used=ledger.shots_used,
            staged=tuple(ledger.staged), rejected=tuple(ledger.rejected), not_started=tuple(not_started),
            notes=tuple(notes),
        )
        self._repository.end_maintain(
            maintain_id=maintain_id, ended_at=ended, outcome=outcome, claim_level=claim, report=report.to_dict(),
        )
        return report

    # --- one instance -------------------------------------------------------------------

    def _attempts(
        self,
        instance: NodeInstance,
        item: PlannedNode,
        instantiated: InstantiatedGraph,
        maintain_id: str,
        plan: MaintainPlan,
        dry_run: bool,
        ledger: _Ledger,
        iteration: int,
        cancel: CancelFlag,
        budget: MaintainBudget,
        maintain_started: float,
    ) -> tuple[NodeExecOutcome, bool]:
        node = instance.node
        procedure = node.procedure
        assert procedure is not None
        kind = get_kind(procedure.kind)
        submits = kind.describe().submits_runs
        ref = NodeInstanceRef(node=node, instance_id=instance.instance_id, qubit=instance.qubit, pair=instance.pair)
        for attempt in range(1, procedure.max_attempts + 1):
            if cancel():
                self._record(ledger, maintain_id, item, NodeExecOutcome.STOPPED, NodeOutcome(), attempt, iteration, self._clock())
                return NodeExecOutcome.STOPPED, False
            started = self._clock()
            # Execution always reads the *effective* world (staged if present, else baseline):
            # values staged earlier in this maintain must be visible to later nodes, whatever
            # view was used to decide staleness.
            context = ExecutionContext(
                profile_id=self._loaded.profile_id, defaults=self._loaded.defaults, view=View.STAGED,
                now=started, graph_sha256=plan.graph_sha256, maintain_id=maintain_id, dry_run=dry_run,
                read=lambda key: self._repository.latest(key, view=View.STAGED),
                upstream_hashes=self._upstream_hashes(instance, instantiated),
                adapter_override=self._adapter_override, seed_override=self._seed_override,
            )
            if dry_run:
                # A dry run never reaches execute(): the kind only says what it *would* submit,
                # the port refuses submissions outright, and nothing is staged.
                planned = tuple(config.to_dict() for config in kind.plan(ref, context))
                note = "dry_run: no run submitted" + ("" if submits else " (this kind derives, it does not measure)")
                self._record(ledger, maintain_id, item, NodeExecOutcome.SUCCEEDED,
                             NodeOutcome(planned_runs=planned, notes=(note,)), attempt, iteration, started)
                return NodeExecOutcome.SUCCEEDED, True
            if submits:
                # T3-2 budget: reserve the run *and its shots* before submitting; a failed
                # submission still spent them.
                shots = _shots_of(node, self._loaded)
                if ledger.runs_used + 1 > budget.max_runs or ledger.shots_used + shots > budget.max_shots:
                    which = "run" if ledger.runs_used + 1 > budget.max_runs else "shot"
                    self._record(ledger, maintain_id, item, NodeExecOutcome.FAILED,
                                 NodeOutcome(fault_kind=FaultKind.CONFIG.value,
                                             fault_message=f"maintain {which} budget exhausted before this submission"),
                                 attempt, iteration, started)
                    return NodeExecOutcome.FAILED, False
                ledger.runs_used += 1
                ledger.shots_used += shots
            outcome = kind.execute(ref, context, self._submit)
            if outcome.claim_level and outcome.run_ids:
                ledger.claim_levels.append(outcome.claim_level)
            ledger.quantities[instance.instance_id] = dict(outcome.quantities)
            if self._clock() - maintain_started > budget.max_wall_s and not outcome.failed:
                self._record(ledger, maintain_id, item, NodeExecOutcome.FAILED,
                             NodeOutcome(quantities=outcome.quantities, run_ids=outcome.run_ids,
                                         claim_level=outcome.claim_level, fault_kind=FaultKind.CONFIG.value,
                                         fault_message="maintain wall-clock budget exceeded during this node; result not staged"),
                             attempt, iteration, started)
                return NodeExecOutcome.FAILED, False
            if outcome.failed:
                fault = _fault_kind(outcome.fault_kind)
                retry = fault.retryable and attempt < procedure.max_attempts
                self._record(ledger, maintain_id, item, NodeExecOutcome.FAILED, outcome, attempt, iteration, started,
                             phase=NodeExecPhase.RUNNING if retry else NodeExecPhase.FINALIZED)
                if retry:
                    continue
                return NodeExecOutcome.FAILED, False
            staged, rejected = self._stage(outcome, node, ledger)
            if rejected:
                failed = NodeOutcome(
                    quantities=outcome.quantities, proposals=outcome.proposals, run_ids=outcome.run_ids,
                    claim_level=outcome.claim_level, fault_kind=FaultKind.FAILED_ACCEPTANCE.value,
                    fault_message=f"proposals rejected by the store guards: {rejected}",
                    verdict=Verdict(False, tuple(f"rejected {key}" for key in rejected)),
                )
                self._record(ledger, maintain_id, item, NodeExecOutcome.FAILED, failed, attempt, iteration, started,
                             staged=staged, rejected=rejected)
                return NodeExecOutcome.FAILED, False
            self._record(ledger, maintain_id, item, NodeExecOutcome.SUCCEEDED, outcome, attempt, iteration, started,
                         staged=staged)
            return NodeExecOutcome.SUCCEEDED, True
        return NodeExecOutcome.FAILED, False  # pragma: no cover - loop always returns

    def _stage(self, outcome: NodeOutcome, node: NodeSpec, ledger: _Ledger) -> tuple[tuple[str, ...], tuple[str, ...]]:
        staged: list[str] = []
        rejected: list[str] = []
        procedure = node.procedure
        assert procedure is not None
        guards_by_target = {
            update.target: ProposalGuards(bounds=update.bounds, max_delta=update.max_delta,
                                          drift_threshold=update.drift_threshold)
            for update in procedure.updates
        }
        batch: list[tuple[Proposal, ProposalGuards | None]] = []
        for proposal in outcome.proposals:
            template = next((u.target for u in procedure.updates if _matches(u.target, proposal.key)), None)
            batch.append((proposal, guards_by_target.get(template or "", None)))
        if not batch:
            return (), ()
        records: tuple[ValueRecord, ...] = self._repository.propose_all(batch, actor=self._actor, now=self._clock())
        for record in records:
            if record.tier is Tier.STAGED:
                staged.append(record.key)
                ledger.staged.append(record.key)
            else:
                rejected.append(record.key)
                ledger.rejected.append(record.key)
        return tuple(staged), tuple(rejected)

    def _skip(self, instance: NodeInstance, ledger: _Ledger) -> bool:
        skip = instance.node.skip_if
        if skip is None:
            return False
        matched = [
            quantities for instance_id, quantities in ledger.quantities.items()
            if instance_id == skip.node or instance_id.startswith(f"{skip.node}[")
        ]
        return bool(matched) and all(skip.predicate.evaluate(quantities) for quantities in matched)

    def _upstream_hashes(
        self, instance: NodeInstance, instantiated: InstantiatedGraph,
    ) -> tuple[tuple[str, str], ...]:
        pairs: list[tuple[str, str]] = []
        for dep_id in instantiated.effective_dependencies(instance.instance_id):
            for key in instantiated.by_id(dep_id).scoped_keys():
                current = self._repository.latest(key, view=View.STAGED)
                if current is not None:
                    pairs.append((key, current.content_hash))
        return tuple(sorted(pairs))

    def _record(
        self, ledger: _Ledger, maintain_id: str, item: PlannedNode, final: NodeExecOutcome, outcome: NodeOutcome,
        attempt: int, iteration: int, started: float, *, phase: NodeExecPhase = NodeExecPhase.FINALIZED,
        staged: tuple[str, ...] = (), rejected: tuple[str, ...] = (),
    ) -> None:
        ended = self._clock()
        record = NodeExecutionRecord(
            instance_id=item.instance_id, node_id=item.node_id, attempt=attempt, iteration=iteration,
            phase=phase, outcome=final, fault_kind=outcome.fault_kind, fault_message=outcome.fault_message,
            run_ids=outcome.run_ids, quantities=dict(outcome.quantities), verdict=outcome.verdict,
            staged_keys=staged, rejected_keys=rejected, started_at=started, ended_at=ended,
            notes=outcome.notes, planned_runs=outcome.planned_runs,
        )
        ledger.records.append(record)
        self._repository.record_node_outcome(
            maintain_id=maintain_id, instance_id=item.instance_id, node_id=item.node_id, attempt=attempt,
            iteration=iteration, phase=phase.value, outcome=final.value, fault_kind=outcome.fault_kind,
            run_ids=outcome.run_ids, quantities=dict(outcome.quantities), verdict=outcome.verdict.to_dict(),
            started_at=started, ended_at=ended,
        )


def _fault_kind(value: str | None) -> FaultKind:
    try:
        return FaultKind(value)
    except ValueError:
        return FaultKind.INFRA  # unknown classes are treated as transient, the conservative legacy choice


def _matches(template: str, key: str) -> bool:
    if "{" not in template:
        return key == template or key.startswith(f"{template}.q")
    prefix = template.split("{", 1)[0]
    return key.startswith(prefix)


def _shots_of(node: NodeSpec, loaded: LoadedGraph) -> int:
    return loaded.shots_per_submission(node)


def _qubit_of(plan: MaintainPlan) -> int | None:
    label = plan.scope_label
    return int(label[1:]) if label.startswith("q") and "_" not in label else None


def _pair_of(plan: MaintainPlan) -> tuple[int, int] | None:
    label = plan.scope_label
    if "_" not in label:
        return None
    first, second = label.split("_")
    return int(first[1:]), int(second[1:])


def _index_of_ancestor(
    pending: list[PlannedNode], instantiated: InstantiatedGraph, item: PlannedNode, back_to: str, current: int,
) -> int | None:
    for index in range(current - 1, -1, -1):
        candidate = pending[index]
        if candidate.node_id == back_to and (
            candidate.scope_label == item.scope_label or candidate.scope_kind == "global"
        ):
            return index
    return None


__all__ = ["MaintainRunner"]
