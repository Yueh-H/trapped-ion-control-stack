"""``tisl autocal …`` — the operator surface of the declarative AutoCal layer.

Sub-commands: ``graph``, ``status``, ``plan``, ``maintain``, ``values``, ``seed``,
``accept``, ``export``, ``import``, ``store-verify``, ``store-backup``.

The store defaults to ``TISL_CALIBRATION_STORE_PATH`` or ``~/.tisl/calibration.sqlite3``
(outside any repository tree; calibration values are never published).  ``maintain``
prints the plan and, without ``--yes`` in a non-interactive session, refuses to run:
executing a plan submits experiments and stages values, and that decision stays with
a human.  Every command that finishes something states its evidence grade.

The submit port (how a RunConfig becomes a RunResult) is injected by ``tisl.cli``,
so this module never imports the top-level CLI or the service.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..contracts import MAINTAIN_DOES_NOT_PROVE, CalibrationRejected, MaintainBudget, View
from . import dag, planner, staleness
from .autocal import TrustedEvidence
from .procedures import SubmitPort
from .repository import CalibrationStoreError, SqliteCalibrationRepository
from .runner import MaintainRunner

STORE_PATH_ENV = "TISL_CALIBRATION_STORE_PATH"
DEFAULT_STORE_PATH = Path("~/.tisl/calibration.sqlite3")

SubmitFactory = Callable[[], SubmitPort]


def default_store_path() -> Path:
    configured = os.environ.get(STORE_PATH_ENV)
    if configured is not None and not configured.strip():
        raise ValueError(f"{STORE_PATH_ENV} must not be empty")
    return Path(configured).expanduser() if configured is not None else DEFAULT_STORE_PATH.expanduser()


def _repository(args: argparse.Namespace) -> SqliteCalibrationRepository:
    path = Path(args.store).expanduser() if args.store else default_store_path()
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    return SqliteCalibrationRepository(path)


def _scope(args: argparse.Namespace) -> tuple[int | None, tuple[int, int] | None]:
    qubit = getattr(args, "qubit", None)
    pair_raw = getattr(args, "pair", None)
    if qubit is not None and pair_raw is not None:
        raise SystemExit("pass --qubit or --pair, not both")
    pair = None
    if pair_raw is not None:
        try:
            first, second = (int(part) for part in pair_raw.split(","))
        except ValueError:
            raise SystemExit("--pair must be 'i,j'") from None
        pair = (first, second)
    return qubit, pair


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False))


def _evidence_footer(claim_level: str) -> None:
    print(f"evidence grade : {claim_level}")
    print("does not prove :")
    for item in MAINTAIN_DOES_NOT_PROVE:
        print(f"  - {item}")


# --- commands ------------------------------------------------------------------------

def cmd_graph(args: argparse.Namespace) -> int:
    loaded = dag.load(args.graph)
    if args.json:
        _print_json(loaded.to_dict())
        return 0
    print(f"graph {loaded.graph_id} profile={loaded.profile_id} sha256={loaded.sha256[:12]} nodes={len(loaded.graph.nodes)}")
    for node_id in loaded.graph.topological_order:
        node = loaded.graph.nodes[node_id]
        kind = node.procedure.kind if node.procedure else "manual"
        deps = ", ".join(node.depends_on) or "-"
        print(f"  {node_id:<20} {node.scope.value:<9} {kind:<9} produces={list(node.produces)} <- {deps}")
    for warning in loaded.warnings:
        print(f"  ! {warning}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    loaded = dag.load(args.graph)
    view = View(args.view)
    qubit, pair = _scope(args)
    node_ids: tuple[str, ...] | None = None if args.target is None else (args.target,)
    if node_ids is None and qubit is not None:
        node_ids = tuple(n for n in loaded.graph.topological_order if loaded.graph.nodes[n].scope.value != "per_pair")
    instantiated = loaded.graph.instantiate(node_ids, qubit=qubit, pair=pair)
    repository = _repository(args)
    try:
        statuses = staleness.evaluate(instantiated, repository, view=view, now=time.time())
    finally:
        repository.close()
    if args.json:
        _print_json({"view": view.value, "summary": staleness.summarize(statuses),
                     "instances": [statuses[i.instance_id].to_dict() for i in instantiated.instances]})
        return 0
    print(f"status view={view.value} graph={loaded.graph_id}@{loaded.sha256[:12]} store={repository.path}")
    for instance in instantiated.instances:
        status = statuses[instance.instance_id]
        detail = status.reasons[0] if status.reasons else (status.notes[0] if status.notes else "")
        print(f"  {instance.instance_id:<28} {status.state.value:<11} {detail}")
    print("  summary:", ", ".join(f"{k}={v}" for k, v in staleness.summarize(statuses).items()))
    return 0


def _plan(args: argparse.Namespace, repository: SqliteCalibrationRepository) -> tuple[dag.LoadedGraph, Any]:
    loaded = dag.load(args.graph)
    qubit, pair = _scope(args)
    budget = MaintainBudget(max_runs=args.budget_runs) if getattr(args, "budget_runs", None) else None
    plan = planner.plan_maintain(
        loaded, args.target, repository, view=View(args.view), now=time.time(),
        qubit=qubit, pair=pair, force=bool(getattr(args, "force", False)), budget=budget,
    )
    return loaded, plan


def cmd_plan(args: argparse.Namespace) -> int:
    repository = _repository(args)
    try:
        _, plan = _plan(args, repository)
    except planner.PlanError as exc:
        print(f"plan: {exc}", file=sys.stderr)
        return 2
    finally:
        repository.close()
    if args.json:
        _print_json(plan.to_dict())
    else:
        print("\n".join(planner.summarize(plan)))
    return 0


def cmd_maintain(args: argparse.Namespace, *, submit_factory: SubmitFactory) -> int:
    repository = _repository(args)
    try:
        try:
            loaded, plan = _plan(args, repository)
        except planner.PlanError as exc:
            print(f"maintain: {exc}", file=sys.stderr)
            return 2
        if not args.json:
            print("\n".join(planner.summarize(plan)))
        if plan.is_empty:
            if args.json:
                _print_json({"plan": plan.to_dict(), "report": None, "message": "nothing to do"})
            else:
                print("maintain: nothing to do")
            return 0
        if not args.dry_run and not args.yes:
            if not sys.stdin.isatty():
                print("maintain: a non-interactive session needs --yes (the plan submits experiments and stages values)")
                return 2
            answer = input(f"maintain: run these {len(plan.planned)} node(s)? [y/N]: ").strip().lower()
            if answer not in {"y", "yes"}:
                print("maintain: cancelled")
                return 2
        runner = MaintainRunner(
            loaded, repository, submit_factory(), clock=time.time, actor="cli",
            adapter_override=args.adapter, seed_override=args.seed,
        )
        report = runner.run(plan, dry_run=args.dry_run, stop_on_error=not args.no_stop_on_error)
    finally:
        repository.close()
    if args.json:
        _print_json({"plan": plan.to_dict(), "report": report.to_dict(), "message": report.outcome})
    else:
        print(f"maintain {report.maintain_id}: {report.outcome}{' (dry run)' if report.dry_run else ''} "
              f"runs={report.runs_used} shots={report.shots_used}")
        for record in report.records:
            extra = record.fault_message or ", ".join(record.staged_keys) or ""
            print(f"  {record.instance_id:<28} {record.status:<9} attempt={record.attempt} {extra}")
        if report.not_started:
            print(f"  not started: {', '.join(report.not_started)}")
        _evidence_footer(report.claim_level)
    return 0 if report.outcome == "completed" else 1


def cmd_values(args: argparse.Namespace) -> int:
    repository = _repository(args)
    try:
        if args.history:
            records = repository.history(args.key, limit=args.limit)
        else:
            latest = repository.latest(args.key, view=View(args.view))
            records = () if latest is None else (latest,)
    finally:
        repository.close()
    _print_json([record.to_dict() for record in records])
    return 0


def cmd_seed(args: argparse.Namespace) -> int:
    repository = _repository(args)
    try:
        record = repository.seed(args.key, args.value, actor="cli", now=time.time(),
                                 valid_hours=args.valid_hours, note=args.note or "")
    finally:
        repository.close()
    print(f"seeded {record.key} = {record.value:g} {record.unit} (tier={record.tier.value}, data_source={record.data_source.value})")
    print("note: manual values are unverified — they never trigger maintain and never enter the baseline")
    return 0


#: How a composition root proves a staged value was measured on real hardware.  The
#: bundled distribution has none: nothing here can mint TrustedEvidence from strings.
TrustedEvidenceProvider = Callable[[str, str], TrustedEvidence | None]


def cmd_accept(args: argparse.Namespace, *, trusted_evidence: TrustedEvidenceProvider | None) -> int:
    if trusted_evidence is None:
        print(
            "accept: refused: this distribution has no trusted-real measurement provider, so no "
            "command-line input can promote a value to baseline (the same rule as HTTP 409 on "
            "/autocalibration/commits)",
            file=sys.stderr,
        )
        return 1
    evidence = trusted_evidence(args.key, args.run_id)
    if evidence is None:
        print(f"accept: refused: the trusted provider does not vouch for {args.key} / run {args.run_id}", file=sys.stderr)
        return 1
    repository = _repository(args)
    try:
        record = repository.accept(args.key, evidence, actor="cli", now=time.time())
    except CalibrationRejected as exc:
        print(f"accept: refused: {exc}", file=sys.stderr)
        return 1
    finally:
        repository.close()
    print(f"accepted {record.key} = {record.value:g} into baseline (run {record.measured_by_run})")
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    repository = _repository(args)
    try:
        payload = repository.export_json()
    finally:
        repository.close()
    Path(args.path).write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    print(f"exported {len(payload['values'])} value row(s) to {args.path}")
    return 0


def cmd_import(args: argparse.Namespace) -> int:
    payload = json.loads(Path(args.path).read_text(encoding="utf-8"))
    repository = _repository(args)
    try:
        count = repository.import_json(payload, actor="cli")
    except CalibrationStoreError as exc:
        print(f"import: refused: {exc}", file=sys.stderr)
        return 1
    finally:
        repository.close()
    print(f"imported {count} value row(s)")
    return 0


def cmd_store_verify(args: argparse.Namespace) -> int:
    repository = _repository(args)
    try:
        report = repository.verify()
    finally:
        repository.close()
    _print_json(report)
    return 0 if report["ok"] else 1


def cmd_store_backup(args: argparse.Namespace) -> int:
    repository = _repository(args)
    try:
        repository.backup(args.path)
    finally:
        repository.close()
    print(f"backup written to {args.path}")
    return 0


# --- parser ------------------------------------------------------------------------------

def add_autocal_parser(
    sub: Any, *, submit_factory: SubmitFactory, trusted_evidence: TrustedEvidenceProvider | None = None,
) -> None:
    """Attach ``autocal`` to the top-level ``tisl`` sub-parser.

    ``trusted_evidence`` is the only way ``accept`` can succeed; the bundled CLI passes
    none, so ``accept`` always refuses there.
    """
    root = sub.add_parser("autocal", help="declarative calibration graph: status, plan, maintain, values")
    commands = root.add_subparsers(dest="autocal_command", required=True)

    def common(parser: argparse.ArgumentParser, *, scope: bool = False, view: bool = False) -> None:
        parser.add_argument("--store", help=f"SQLite store path (default {STORE_PATH_ENV} or {DEFAULT_STORE_PATH})")
        parser.add_argument("--graph", default=dag.DEFAULT_GRAPH_ID, help="graph id (bundled or TISL_AUTOCAL_GRAPH_DIR)")
        parser.add_argument("--json", action="store_true", help="machine-readable output")
        if scope:
            parser.add_argument("--qubit", type=int)
            parser.add_argument("--pair", help="i,j")
        if view:
            parser.add_argument("--view", choices=[v.value for v in View], default=View.STAGED.value)

    graph = commands.add_parser("graph", help="print the loaded graph")
    common(graph)
    graph.set_defaults(fn=cmd_graph)

    status = commands.add_parser("status", help="derived freshness per node instance")
    common(status, scope=True, view=True)
    status.add_argument("--target")
    status.set_defaults(fn=cmd_status)

    plan = commands.add_parser("plan", help="derive the maintain plan for a target (no side effects)")
    common(plan, scope=True, view=True)
    plan.add_argument("target")
    plan.add_argument("--force", action="store_true")
    plan.add_argument("--budget-runs", type=int)
    plan.set_defaults(fn=cmd_plan)

    maintain = commands.add_parser("maintain", help="plan, confirm, and execute (stages values; never writes baseline)")
    common(maintain, scope=True, view=True)
    maintain.add_argument("target")
    maintain.add_argument("--dry-run", action="store_true")
    maintain.add_argument("--yes", action="store_true")
    maintain.add_argument("--force", action="store_true")
    maintain.add_argument("--adapter")
    maintain.add_argument("--seed", type=int)
    maintain.add_argument("--budget-runs", type=int)
    maintain.add_argument("--no-stop-on-error", action="store_true")
    maintain.set_defaults(fn=lambda args: cmd_maintain(args, submit_factory=submit_factory))

    values = commands.add_parser("values", help="current or historical stored values for one key")
    common(values, view=True)
    values.add_argument("key")
    values.add_argument("--history", action="store_true")
    values.add_argument("--limit", type=int, default=50)
    values.set_defaults(fn=cmd_values)

    seed = commands.add_parser("seed", help="stage an operator-supplied (manual, unverified) value")
    common(seed)
    seed.add_argument("key")
    seed.add_argument("value", type=float)
    seed.add_argument("--valid-hours", type=float, default=24.0)
    seed.add_argument("--note")
    seed.set_defaults(fn=cmd_seed)

    accept = commands.add_parser(
        "accept",
        help="promote a staged REAL value to baseline; refused unless a trusted-real provider is composed in",
    )
    common(accept)
    accept.add_argument("key")
    accept.add_argument("--run-id", required=True)
    accept.set_defaults(fn=lambda args: cmd_accept(args, trusted_evidence=trusted_evidence))

    export = commands.add_parser("export", help="export the store as JSON")
    common(export)
    export.add_argument("path")
    export.set_defaults(fn=cmd_export)

    import_ = commands.add_parser("import", help="import a JSON export into an empty store")
    common(import_)
    import_.add_argument("path")
    import_.set_defaults(fn=cmd_import)

    verify = commands.add_parser("store-verify", help="verify the store schema and invariants")
    common(verify)
    verify.set_defaults(fn=cmd_store_verify)

    backup = commands.add_parser("store-backup", help="online backup of the store")
    common(backup)
    backup.add_argument("path")
    backup.set_defaults(fn=cmd_store_backup)


__all__ = ["DEFAULT_STORE_PATH", "STORE_PATH_ENV", "TrustedEvidenceProvider", "add_autocal_parser", "default_store_path"]
