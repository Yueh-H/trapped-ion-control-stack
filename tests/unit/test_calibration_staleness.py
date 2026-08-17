"""Derived node freshness over the reference graph and a live repository."""

import pytest

from tisl.calibration import dag, staleness
from tisl.calibration.repository import SqliteCalibrationRepository
from tisl.contracts import DataSource, NodeState, NodeSpec, Proposal, View
from tisl.calibration.graph import CalibrationGraph

NOW = 1_800_000_000.0


@pytest.fixture(scope="module")
def loaded():
    return dag.load()


@pytest.fixture
def repo():
    repository = SqliteCalibrationRepository()
    yield repository
    repository.close()


def _stage(repo, key, value, upstream, *, now=NOW, source=DataSource.SOFTWARE_SIM, hours=24.0):
    return repo.propose(
        Proposal(key, value, source, hours, r_squared=0.99, measured_by_run="r",
                 upstream_hashes=tuple(upstream.items())),
        actor="t", now=now,
    )


def _states(statuses):
    return {instance_id: status.state for instance_id, status in statuses.items()}


def test_missing_values_make_producing_nodes_stale_and_checks_neutral(loaded, repo):
    inst = loaded.graph.instantiate(("rabi_pi_time",), qubit=0)
    statuses = staleness.evaluate(inst, repo, view=View.STAGED, now=NOW)
    assert _states(statuses) == {
        "detection_freq": NodeState.STALE, "doppler_freq": NodeState.STALE,
        "state_prep_check": NodeState.CHECK_ONLY, "qubit_freq[q0]": NodeState.STALE,
        "rabi_pi_time[q0]": NodeState.STALE,
    }
    assert statuses["rabi_pi_time[q0]"].reasons[0] == "missing(qubit:0.t_pi_us)"
    assert statuses["rabi_pi_time[q0]"].keys == ("qubit:0.t_pi_us",)
    assert staleness.summarize(statuses) == {"fresh": 0, "stale": 4, "unverified": 0, "check_only": 1}


def _fill_chain(repo, *, now=NOW):
    d = _stage(repo, "block:detection.freq_mhz", 210.0, {}, now=now)
    dp = _stage(repo, "block:doppler_cooling.freq_mhz", 190.0, {"block:detection.freq_mhz": d.content_hash}, now=now)
    qf = _stage(repo, "block:gate_operation.detuning_mhz.q0", 0.05,
                {"block:doppler_cooling.freq_mhz": dp.content_hash}, now=now)
    _stage(repo, "qubit:0.t_pi_us", 4.4, {"block:gate_operation.detuning_mhz.q0": qf.content_hash}, now=now, hours=12.0)
    return d, dp, qf


def test_staged_chain_is_fresh_and_hash_changes_propagate_through_check_nodes(loaded, repo):
    inst = loaded.graph.instantiate(("rabi_pi_time",), qubit=0)
    d, dp, qf = _fill_chain(repo)
    statuses = staleness.evaluate(inst, repo, view=View.STAGED, now=NOW)
    assert staleness.summarize(statuses)["fresh"] == 4 and statuses["rabi_pi_time[q0]"].reasons == ()
    # (b) upstream_hash_changed through the check-only node: doppler → state_prep_check → qubit_freq
    _stage(repo, "block:doppler_cooling.freq_mhz", 191.0, {"block:detection.freq_mhz": d.content_hash}, now=NOW + 1)
    statuses = staleness.evaluate(inst, repo, view=View.STAGED, now=NOW + 1)
    assert statuses["qubit_freq[q0]"].state is NodeState.STALE
    assert statuses["qubit_freq[q0]"].reasons == ("upstream_hash_changed(block:doppler_cooling.freq_mhz)",)
    assert statuses["rabi_pi_time[q0]"].reasons[0].startswith("upstream_stale(qubit_freq[q0]: upstream_hash_changed")
    assert inst.effective_dependencies("qubit_freq[q0]") == ("doppler_freq",)
    assert statuses["state_prep_check"].state is NodeState.CHECK_ONLY


def test_ttl_expiry_uses_the_stored_valid_hours_and_wall_clock(loaded, repo):
    inst = loaded.graph.instantiate(("rabi_pi_time",), qubit=0)
    _fill_chain(repo)
    later = staleness.evaluate(inst, repo, view=View.STAGED, now=NOW + 13 * 3600)
    assert later["rabi_pi_time[q0]"].reasons == ("ttl_expired(qubit:0.t_pi_us): 13.0h > 12h",)
    assert later["detection_freq"].state is NodeState.FRESH
    much_later = staleness.evaluate(inst, repo, view=View.STAGED, now=NOW + 25 * 3600)
    assert much_later["detection_freq"].reasons == ("ttl_expired(block:detection.freq_mhz): 25.0h > 24h",)


def test_manual_values_are_unverified_and_do_not_propagate(loaded, repo):
    inst = loaded.graph.instantiate(("rabi_pi_time",), qubit=0)
    d, dp, qf = _fill_chain(repo)
    repo.seed("block:gate_operation.detuning_mhz.q0", 0.05, actor="op", now=NOW + 1, valid_hours=24)
    statuses = staleness.evaluate(inst, repo, view=View.STAGED, now=NOW + 1)
    assert statuses["qubit_freq[q0]"].state is NodeState.UNVERIFIED
    assert statuses["qubit_freq[q0]"].reasons[0].startswith("manual(")
    # downstream is *not* stale because of it — only a note
    assert statuses["rabi_pi_time[q0]"].state is NodeState.FRESH
    assert "upstream_unverified(qubit_freq[q0])" in statuses["rabi_pi_time[q0]"].notes


def test_nodes_without_a_procedure_are_unverified():
    graph = CalibrationGraph((
        NodeSpec("beam_alignment", produces=("block:precooling.amplitude",), valid_hours=24),
    ))
    repo = SqliteCalibrationRepository()
    statuses = staleness.evaluate(graph.instantiate(), repo, view=View.STAGED, now=NOW)
    assert statuses["beam_alignment"].state is NodeState.UNVERIFIED
    assert statuses["beam_alignment"].reasons[0].startswith("no_procedure")
    repo.close()


def test_baseline_view_ignores_staged_values(loaded, repo):
    inst = loaded.graph.instantiate(("rabi_pi_time",), qubit=0)
    _fill_chain(repo)
    staged_view = staleness.summarize(staleness.evaluate(inst, repo, view=View.STAGED, now=NOW))
    baseline_view = staleness.summarize(staleness.evaluate(inst, repo, view=View.BASELINE, now=NOW))
    assert staged_view["fresh"] == 4 and baseline_view["fresh"] == 0 and baseline_view["stale"] == 4
    assert all(status.view is View.BASELINE for status in staleness.evaluate(inst, repo, view=View.BASELINE, now=NOW).values())


def test_pair_instances_track_both_members_and_the_derive_node(loaded, repo):
    inst = loaded.graph.instantiate(("ms_gate_time",), pair=(0, 1))
    statuses = staleness.evaluate(inst, repo, view=View.STAGED, now=NOW)
    assert statuses["ms_gate_time[q0_q1]"].keys == ("global.xx_gate_us.q0_q1",)
    assert statuses["ms_sideband_freq[q0_q1]"].reasons[0] == "missing(global.motional_mode_khz.q0_q1)"
    assert any(reason.startswith("upstream_stale(rabi_pi_time[q0]") for reason in statuses["ms_sideband_freq[q0_q1]"].reasons)
    assert {"rabi_pi_time[q0]", "rabi_pi_time[q1]"} <= set(statuses)
    assert inst.effective_dependencies("ms_sideband_freq[q0_q1]") == ("rabi_pi_time[q0]", "rabi_pi_time[q1]")


def test_unscoped_view_marks_scoped_nodes_as_scope_required(loaded, repo):
    inst = loaded.graph.instantiate()
    statuses = staleness.evaluate(inst, repo, view=View.STAGED, now=NOW)
    assert statuses["rabi_pi_time"].state is NodeState.UNVERIFIED
    assert statuses["rabi_pi_time"].reasons[0].startswith("scope_required")
    assert statuses["rabi_pi_time"].keys == ("qubit:{q}.t_pi_us",)
    assert statuses["detection_freq"].state is NodeState.STALE  # globals are judged normally
    assert staleness.summarize(statuses) == {"fresh": 0, "stale": 2, "unverified": 5, "check_only": 3}
