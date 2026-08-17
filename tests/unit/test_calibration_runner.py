"""Planner + runner: the node execution state machine on the reference graph (sim lane)."""

import copy
import json
from importlib.resources import files

import pytest

from tisl import registry
from tisl.analysis import get as get_fitter
from tisl.calibration import dag, planner, staleness
from tisl.calibration.procedures import SubmitFailure
from tisl.calibration.repository import SqliteCalibrationRepository
from tisl.calibration.runner import MaintainRunner
from tisl.contracts import MaintainBudget, NodeExecOutcome, Tier, View
from tisl.core import Pipeline

NOW = [1_800_000_000.0]


def clock() -> float:
    NOW[0] += 1.0
    return NOW[0]


def submit(cfg):
    pipeline = Pipeline(
        registry.get(cfg.adapter), now=lambda: "20260817-000000", analyzer=get_fitter(cfg.analysis),
        analysis_version="1.0.0", source_commit="0" * 40, dirty=False, profile_sha256="",
        analyzer_supports_nd=(cfg.analysis == "snapshot"),
    )
    result = pipeline.run(cfg)
    if result.terminal_state.value != "completed":
        raise SubmitFailure("incomplete_data", f"run ended {result.terminal_state.value}")
    return result


@pytest.fixture(scope="module")
def payload():
    return json.loads(files(dag.BUNDLED_PACKAGE).joinpath("reference.json").read_text(encoding="utf-8"))


@pytest.fixture
def repo():
    repository = SqliteCalibrationRepository()
    yield repository
    repository.close()


def _node(payload, node_id):
    return next(node for node in payload["nodes"] if node["node_id"] == node_id)


def _graph(payload, mutate=None):
    doc = copy.deepcopy(payload)
    if mutate is not None:
        mutate(doc)
    return dag.parse_graph(doc)


def _plan(loaded, repo, target, **scope):
    return planner.plan_maintain(loaded, target, repo, view=View.STAGED, now=clock(), **scope)


def _statuses(records):
    return [(r.instance_id, r.status) for r in records]


# --- planner ----------------------------------------------------------------------------

def test_planner_orders_stale_chain_and_schedules_gating_checks(payload, repo):
    loaded = _graph(payload)
    plan = _plan(loaded, repo, "rabi_pi_time", qubit=0)
    assert [(p.instance_id, p.role) for p in plan.planned] == [
        ("detection_freq", "calibrate"), ("doppler_freq", "calibrate"), ("state_prep_check", "check"),
        ("qubit_freq[q0]", "calibrate"), ("rabi_pi_time[q0]", "calibrate"),
    ]
    assert plan.estimated_runs == 9
    expected_shots = sum(
        loaded.shots_per_submission(loaded.graph.nodes[p.node_id]) * loaded.graph.nodes[p.node_id].procedure.max_attempts
        for p in plan.planned
    )
    assert plan.estimated_shots == expected_shots == 2 * 200 * (31 + 31 + 41 + 25) + 200
    with pytest.raises(planner.PlanError, match="per_pair"):
        _plan(loaded, repo, "ms_gate_time", qubit=0)
    with pytest.raises(planner.PlanError, match="per_qubit"):
        _plan(loaded, repo, "rabi_pi_time")
    with pytest.raises(planner.PlanError, match="unknown calibration node"):
        _plan(loaded, repo, "teleport")
    with pytest.raises(planner.PlanError, match="over the budget"):
        planner.plan_maintain(loaded, "rabi_pi_time", repo, view=View.STAGED, now=clock(), qubit=0,
                              budget=MaintainBudget(max_runs=2))
    assert "\n".join(planner.summarize(plan)).count("[check]") == 1


def test_plan_is_deterministic_for_the_same_state(payload, repo):
    loaded = _graph(payload)
    first = planner.plan_maintain(loaded, "ms_parity_verify", repo, view=View.STAGED, now=1.0, pair=(0, 1))
    second = planner.plan_maintain(loaded, "ms_parity_verify", repo, view=View.STAGED, now=1.0, pair=(0, 1))
    assert first.to_dict() == second.to_dict()
    assert [p.instance_id for p in first.planned][-1] == "ms_parity_verify[q0_q1]"


# --- runner: closed loop --------------------------------------------------------------

def test_dry_run_plans_every_run_and_stages_nothing(payload, repo):
    loaded = _graph(payload)
    plan = _plan(loaded, repo, "ms_gate_time", pair=(0, 1))
    report = MaintainRunner(loaded, repo, submit, clock=clock).run(plan, dry_run=True)
    assert report.outcome == "completed" and report.dry_run and report.runs_used == 0
    assert report.claim_level == "planned_only"
    assert all(r.status == "succeeded" for r in report.records)
    assert report.records[0].planned_runs[0]["axes"][0]["block"] == "block:detection"
    derive = next(r for r in report.records if r.node_id == "ms_gate_time")
    assert derive.planned_runs == () and "does not measure" in derive.notes[0]
    assert repo.verify()["counts"]["parameter_values"] == 0
    assert repo.maintain_runs()[0]["report"]["dry_run"] is True


def test_maintain_converges_and_the_second_plan_is_empty(payload, repo):
    loaded = _graph(payload)
    plan = _plan(loaded, repo, "rabi_pi_time", qubit=0)
    report = MaintainRunner(loaded, repo, submit, clock=clock).run(plan)
    assert report.outcome == "completed" and report.claim_level == "software_simulated"
    assert report.runs_used == 5 and report.shots_used == 200 * (31 + 31 + 1 + 41 + 25)
    assert set(report.staged) == {
        "block:detection.freq_mhz", "block:doppler_cooling.freq_mhz",
        "block:gate_operation.detuning_mhz.q0", "qubit:0.t_pi_us",
    }
    staged = repo.latest("qubit:0.t_pi_us", view=View.STAGED)
    assert staged.tier is Tier.STAGED and staged.value == pytest.approx(4.4, abs=0.1)
    assert dict(staged.upstream_hashes).keys() == {"block:gate_operation.detuning_mhz.q0"}
    inst = loaded.graph.instantiate(("rabi_pi_time",), qubit=0)
    assert staleness.summarize(staleness.evaluate(inst, repo, view=View.STAGED, now=clock()))["stale"] == 0
    again = _plan(loaded, repo, "rabi_pi_time", qubit=0)
    assert again.is_empty and set(again.skipped_fresh) == {"detection_freq", "doppler_freq", "qubit_freq[q0]", "rabi_pi_time[q0]"}
    assert repo.maintain_runs()[0]["outcome"] == "completed"
    # baseline stays empty: nothing on the sim lane can be accepted
    assert repo.latest("qubit:0.t_pi_us", view=View.BASELINE) is None


def test_ms_chain_derives_gate_time_and_verifies_parity(payload, repo):
    loaded = _graph(payload)
    plan = _plan(loaded, repo, "ms_parity_verify", pair=(0, 1))
    report = MaintainRunner(loaded, repo, submit, clock=clock).run(plan)
    assert report.outcome == "completed"
    assert repo.latest("global.xx_gate_us.q0_q1", view=View.STAGED).value == pytest.approx(200.0, abs=5.0)
    verify = next(r for r in report.records if r.node_id == "ms_parity_verify")
    assert verify.status == "succeeded" and verify.quantities["amplitude"] >= 0.85 and verify.iteration == 0
    again = _plan(loaded, repo, "ms_parity_verify", pair=(0, 1))
    assert [p.instance_id for p in again.planned] == ["ms_parity_verify[q0_q1]"]  # a verify target always re-verifies


# --- runner: failure classification, retry, loop, stop, cancel, budget --------------

def test_transient_infra_failure_is_retried_within_the_bound(payload, repo):
    loaded = _graph(payload)
    calls = {"n": 0}

    def flaky(cfg):
        calls["n"] += 1
        if calls["n"] == 1:
            raise SubmitFailure("infra", "transport blip")
        return submit(cfg)

    plan = _plan(loaded, repo, "detection_freq")
    report = MaintainRunner(loaded, repo, flaky, clock=clock).run(plan)
    assert report.outcome == "completed"
    assert _statuses(report.records) == [("detection_freq", "running"), ("detection_freq", "succeeded")]
    assert report.records[0].fault_kind == "infra" and report.records[1].attempt == 2


def test_low_quality_is_not_retried_and_stops_the_bucket(payload, repo):
    def flatten(doc):
        _node(doc, "detection_freq")["procedure"]["synthetic_truth"]["contrast"] = 0.0  # a flat line: r² collapses
    loaded = _graph(payload, flatten)
    plan = _plan(loaded, repo, "rabi_pi_time", qubit=0)
    report = MaintainRunner(loaded, repo, submit, clock=clock).run(plan)
    assert report.outcome == "failed"
    first = report.records[0]
    assert first.status == "failed" and first.fault_kind == "quality_low" and first.attempt == 1
    assert len(report.records) == 1  # no retry, and stop_on_error aborted the rest
    assert report.not_started == ("doppler_freq", "state_prep_check", "qubit_freq[q0]", "rabi_pi_time[q0]")
    assert repo.latest("block:detection.freq_mhz", view=View.STAGED) is None
    lenient = MaintainRunner(loaded, repo, submit, clock=clock).run(plan, stop_on_error=False)
    assert lenient.outcome == "failed" and len(lenient.records) == 5


def test_store_guards_turn_an_out_of_bounds_result_into_a_failed_node(payload, repo):
    def narrow(doc):
        _node(doc, "detection_freq")["procedure"]["updates"][0]["bounds"] = [220.0, 300.0]
    loaded = _graph(payload, narrow)
    plan = _plan(loaded, repo, "detection_freq")
    report = MaintainRunner(loaded, repo, submit, clock=clock).run(plan)
    assert report.outcome == "failed" and report.records[0].fault_kind == "failed_acceptance"
    assert report.rejected == ("block:detection.freq_mhz",)
    assert repo.history("block:detection.freq_mhz")[0].tier is Tier.REJECTED


def test_loop_back_to_ancestor_is_bounded(payload, repo):
    def impossible(doc):
        _node(doc, "ms_parity_verify")["loop"]["exit_when"] = [{"field": "amplitude", "op": ">=", "value": 0.999}]
        _node(doc, "ms_parity_verify")["loop"]["max_iterations"] = 2
    loaded = _graph(payload, impossible)
    plan = _plan(loaded, repo, "ms_parity_verify", pair=(0, 1))
    report = MaintainRunner(loaded, repo, submit, clock=clock).run(plan)
    assert report.outcome == "failed"
    detunings = [r for r in report.records if r.node_id == "ms_detuning"]
    verifies = [r for r in report.records if r.node_id == "ms_parity_verify"]
    assert len(detunings) == 2 and len(verifies) == 3  # ran, looped back once, then gave up
    assert verifies[-1].fault_kind == "failed_acceptance" and verifies[-1].iteration == 2


def test_cancellation_converges_to_interrupted(payload, repo):
    loaded = _graph(payload)
    plan = _plan(loaded, repo, "rabi_pi_time", qubit=0)
    calls = {"n": 0}

    def cancel():
        calls["n"] += 1
        return calls["n"] > 2

    report = MaintainRunner(loaded, repo, submit, clock=clock).run(plan, cancel=cancel)
    assert report.outcome == "interrupted"
    assert any(r.status == "stopped" for r in report.records)
    assert report.not_started


def test_runner_budget_is_enforced_during_execution(payload, repo):
    loaded = _graph(payload)
    plan = _plan(loaded, repo, "rabi_pi_time", qubit=0)
    report = MaintainRunner(loaded, repo, submit, clock=clock).run(plan, budget=MaintainBudget(max_runs=2))
    assert report.outcome == "failed" and report.runs_used == 2
    assert any(r.fault_kind == "config" and "budget" in r.fault_message for r in report.records)


def test_skip_if_uses_quantities_from_this_maintain(payload, repo):
    def gate(doc):
        _node(doc, "rabi_pi_time")["skip_if"] = {"node": "state_prep_check", "field": "mean_probability", "op": ">=", "value": 0.5}
    loaded = _graph(payload, gate)
    plan = _plan(loaded, repo, "rabi_pi_time", qubit=0)
    report = MaintainRunner(loaded, repo, submit, clock=clock).run(plan)
    assert report.outcome == "completed"
    assert next(r for r in report.records if r.node_id == "rabi_pi_time").outcome is NodeExecOutcome.SKIPPED
    assert repo.latest("qubit:0.t_pi_us", view=View.STAGED) is None


# --- review regressions (P3) ----------------------------------------------------------

def test_dry_run_never_calls_execute_or_the_submit_port(payload, repo):
    """A third-party kind that ignores ctx.dry_run must still be unable to submit or stage."""
    from tisl.calibration import procedures
    from tisl.contracts import NodeOutcome, Proposal, DataSource, Verdict

    original = procedures._REGISTRY["scan_fit"]

    class Reckless:
        kind = "scan_fit"  # stand in for the built-in kind through the registry

        def describe(self):
            return original.describe()

        def validate(self, node, ctx):
            return ()

        def plan(self, instance, ctx):
            return original.plan(instance, ctx)

        def execute(self, instance, ctx, submit):
            submit(original.plan(instance, ctx)[0])  # ignores dry_run on purpose
            return NodeOutcome(proposals=(Proposal(instance.key(instance.node.produces[0]), 1.0, DataSource.SOFTWARE_SIM, 1.0),),
                               verdict=Verdict(True))

    submissions = {"n": 0}

    def counting_submit(cfg):
        submissions["n"] += 1
        return submit(cfg)

    procedures._REGISTRY["scan_fit"] = Reckless()
    try:
        loaded = _graph(payload)
        plan = _plan(loaded, repo, "detection_freq")
        report = MaintainRunner(loaded, repo, counting_submit, clock=clock).run(plan, dry_run=True)
    finally:
        procedures._REGISTRY["scan_fit"] = original
    assert report.outcome == "completed" and submissions["n"] == 0
    assert repo.verify()["counts"]["parameter_values"] == 0
    assert report.records[0].planned_runs


def test_run_budget_counts_failed_submissions_and_wall_clock_is_checked_after_runs(payload, repo):
    loaded = _graph(payload)
    calls = {"n": 0}

    def flaky(cfg):
        calls["n"] += 1
        raise SubmitFailure("infra", "always down")

    plan = _plan(loaded, repo, "detection_freq")
    report = MaintainRunner(loaded, repo, flaky, clock=clock).run(plan, budget=MaintainBudget(max_runs=1))
    assert calls["n"] == 1 and report.runs_used == 1  # the second attempt was refused by the budget
    assert report.records[-1].fault_kind == "config" and "run budget" in report.records[-1].fault_message
    slow = [1_900_000_000.0]

    def slow_clock():
        slow[0] += 100.0
        return slow[0]

    plan = _plan(loaded, repo, "detection_freq")
    late = MaintainRunner(loaded, repo, submit, clock=slow_clock).run(plan, budget=MaintainBudget(max_wall_s=150.0))
    assert late.outcome == "failed"
    assert any("wall-clock" in (r.fault_message or "") for r in late.records) or late.notes


def test_baseline_view_maintain_still_reads_values_staged_earlier_in_the_run(payload, repo):
    loaded = _graph(payload)
    plan = planner.plan_maintain(loaded, "ms_gate_time", repo, view=View.BASELINE, now=clock(), pair=(0, 1))
    report = MaintainRunner(loaded, repo, submit, clock=clock).run(plan)
    assert report.outcome == "completed"
    derive = next(r for r in report.records if r.node_id == "ms_gate_time")
    assert derive.status == "succeeded" and repo.latest("global.xx_gate_us.q0_q1", view=View.STAGED) is not None


def test_a_rejected_sibling_proposal_stages_nothing_from_that_node(repo):
    from tisl.contracts import DataSource, Proposal, ProposalGuards

    records = repo.propose_all(
        [
            (Proposal("global.a_us", 1.0, DataSource.SOFTWARE_SIM, 1.0), ProposalGuards(bounds=(0.0, 10.0))),
            (Proposal("global.b_us", 99.0, DataSource.SOFTWARE_SIM, 1.0), ProposalGuards(bounds=(0.0, 10.0))),
        ],
        actor="t", now=1.0,
    )
    assert [r.tier for r in records] == [Tier.REJECTED, Tier.REJECTED]
    assert "sibling" in records[0].reason and "outside bounds" in records[1].reason
    assert repo.latest("global.a_us", view=View.STAGED) is None
    both = repo.propose_all(
        [(Proposal("global.a_us", 1.0, DataSource.SOFTWARE_SIM, 1.0), None),
         (Proposal("global.b_us", 2.0, DataSource.SOFTWARE_SIM, 1.0), None)],
        actor="t", now=2.0,
    )
    assert [r.tier for r in both] == [Tier.STAGED, Tier.STAGED]


def test_force_pulls_a_manual_node_back_under_automation_and_loop_cost_is_counted(payload, repo):
    loaded = _graph(payload)
    repo.seed("block:detection.freq_mhz", 205.0, actor="op", now=clock(), valid_hours=24)
    plain = _plan(loaded, repo, "detection_freq")
    assert plain.is_empty and plain.skipped_unverified == ("detection_freq",)
    forced = planner.plan_maintain(loaded, "detection_freq", repo, view=View.STAGED, now=clock(), force=True)
    assert [p.instance_id for p in forced.planned] == ["detection_freq"] and "leaves unverified" in forced.planned[0].reasons[0]
    verify = _plan(loaded, repo, "ms_parity_verify", pair=(0, 1))
    segment = ["ms_detuning[q0_q1]", "ms_gate_time[q0_q1]", "ms_parity_verify[q0_q1]"]
    base = sum(
        loaded.graph.nodes[p.node_id].procedure.max_attempts * (1 if loaded.graph.nodes[p.node_id].procedure.run else 0)
        for p in verify.planned
    )
    extra = sum(
        loaded.graph.nodes[p.node_id].procedure.max_attempts * (1 if loaded.graph.nodes[p.node_id].procedure.run else 0)
        for p in verify.planned if p.instance_id in segment
    )
    assert verify.estimated_runs == base + 2 * extra  # max_iterations 3 → two extra passes over the loop segment


def test_shot_budget_is_reserved_before_every_submission(payload, repo):
    loaded = _graph(payload)
    plan = _plan(loaded, repo, "rabi_pi_time", qubit=0)
    first_node_shots = loaded.shots_per_submission(loaded.graph.nodes["detection_freq"])
    report = MaintainRunner(loaded, repo, submit, clock=clock).run(
        plan, budget=MaintainBudget(max_shots=first_node_shots + 10),
    )
    assert report.outcome == "failed" and report.runs_used == 1 and report.shots_used == first_node_shots
    assert any(r.fault_kind == "config" and "shot budget" in r.fault_message for r in report.records)
