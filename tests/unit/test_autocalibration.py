from dataclasses import replace

import pytest

from tisl.calibration.autocal import (
    RECIPES, REFERENCE_GRAPH, AutoCalibrationError, Provenance, RABI_PI_TIME, TrustedEvidence, commit,
    preview, recipe_catalog, recipes_from,
)
from tisl.calibration.graph import CalibrationGraph, CalibrationGraphError, CalibrationNode, CalibrationState
from tisl.calibration.store import CalibrationStore
from tisl.contracts import CalibrationRejected, DataSource


def test_schema_versioned_registry_and_simulated_candidate():
    # One truth: recipes are projected from the bundled declarative graph.
    assert recipe_catalog() == recipes_from(REFERENCE_GRAPH)
    assert [recipe.recipe_id for recipe in recipe_catalog()] == [
        "detection_freq", "doppler_freq", "qubit_freq", "rabi_pi_time", "ms_sideband_freq", "ms_detuning",
    ]
    assert {recipe.schema_version for recipe in recipe_catalog()} == {"tisl.autocal/v1"}
    assert RABI_PI_TIME is RECIPES["rabi_pi_time"] and RABI_PI_TIME.fit_field == "t_pi"
    assert RABI_PI_TIME.min_quality == 0.9 and RABI_PI_TIME.valid_hours == 12.0
    candidate = preview("rabi_pi_time", {"value": 4.2, "r_squared": 0.99}, run_id="r1", content_hash="h1")
    assert candidate.key == "qubit:{q}.t_pi_us" and candidate.scoped is False
    scoped = preview("rabi_pi_time", {"t_pi": 4.2, "r_squared": 0.99}, run_id="r1", content_hash="h1", qubit=3)
    assert scoped.key == "qubit:3.t_pi_us" and scoped.scoped and scoped.to_dict()["scope"] == "per_qubit"
    assert candidate.quality.accepted
    assert candidate.provenance.data_source is DataSource.SOFTWARE_SIM
    with pytest.raises(AutoCalibrationError, match="global"):
        preview("detection_freq", {"center": 1.0, "r_squared": 0.99}, run_id="r", content_hash="h", qubit=0)
    with pytest.raises(AutoCalibrationError, match="per_pair"):
        preview("ms_detuning", {"center": 5.0, "r_squared": 0.99}, run_id="r", content_hash="h", qubit=0)
    with pytest.raises(AutoCalibrationError, match="not both"):
        preview("ms_detuning", {"center": 5.0, "r_squared": 0.99}, run_id="r", content_hash="h", qubit=0, pair=(0, 1))


def test_quality_is_fail_closed_and_synthetic_preview_cannot_commit():
    candidate = preview("rabi_pi_time", {"value": 4.2, "r_squared": 0.2}, run_id="r1", content_hash="h1", qubit=0)
    assert not candidate.quality.accepted
    store = CalibrationStore()
    with pytest.raises(CalibrationRejected, match="simulated preview"):
        commit(candidate, TrustedEvidence("r1", "h1"), store, now_h=1.0)
    low_quality_real = replace(candidate, provenance=Provenance("r1", DataSource.REAL, "h1"))
    with pytest.raises(CalibrationRejected, match="quality"):
        commit(low_quality_real, TrustedEvidence("r1", "h1"), store, now_h=1.0)
    assert store.values == {}


def test_request_dict_cannot_claim_real_and_trusted_real_test_fixture_persists(tmp_path):
    store = CalibrationStore()
    simulated = preview("ms_detuning", {"center": 5.0, "r_squared": 0.99}, run_id="r2", content_hash="h2", pair=(1, 0))
    assert simulated.key == "global.ms_detuning_khz.q0_q1"
    with pytest.raises(CalibrationRejected, match="TrustedEvidence"):
        commit(simulated, {"data_source": "real"}, store, now_h=2.0)  # type: ignore[arg-type]
    real = replace(simulated, provenance=Provenance("r2", DataSource.REAL, "h2"))
    entry = commit(real, TrustedEvidence("r2", "h2"), store, now_h=2.0)
    assert entry.data_source is DataSource.REAL
    path = tmp_path / "calibrations.json"
    store.save(path)
    assert CalibrationStore.load(path).values[real.key].value == pytest.approx(5.0)


def test_ttl_hash_propagation_order_and_cycle_rejection():
    graph = CalibrationGraph((
        CalibrationNode("laser", valid_hours=8),
        CalibrationNode("rabi", ("laser",), valid_hours=4),
        CalibrationNode("ms", ("rabi",), valid_hours=2),
    ))
    states = {
        "laser": CalibrationState("laser-new", 0),
        "rabi": CalibrationState("rabi-old", 0, (("laser", "laser-old"),)),
        "ms": CalibrationState("ms", 0, (("rabi", "rabi-old"),)),
    }
    assert "upstream_hash_changed:laser" in graph.stale_reasons("rabi", states, now_h=1)
    assert "upstream_stale:rabi" in graph.stale_reasons("ms", states, now_h=1)
    assert graph.recalibration_plan(states, now_h=1) == ("rabi", "ms")
    expired = dict(states, laser=CalibrationState("laser-new", 0))
    assert "ttl_expired" in graph.stale_reasons("laser", expired, now_h=9)
    with pytest.raises(CalibrationGraphError, match="cycle"):
        CalibrationGraph((CalibrationNode("a", ("b",)), CalibrationNode("b", ("a",))))


def test_commit_refuses_unbound_scope_templates_and_preview_rejects_pair_on_per_qubit():
    store = CalibrationStore()
    unbound = preview("rabi_pi_time", {"t_pi": 4.2, "r_squared": 0.99}, run_id="r9", content_hash="h9")
    assert unbound.scoped is False
    real_but_unbound = replace(unbound, provenance=Provenance("r9", DataSource.REAL, "h9"))
    with pytest.raises(CalibrationRejected, match="unbound scope template"):
        commit(real_but_unbound, TrustedEvidence("r9", "h9"), store, now_h=1.0)
    assert store.values == {}
    with pytest.raises(AutoCalibrationError, match="per_qubit; pass qubit"):
        preview("qubit_freq", {"center": 0.05, "r_squared": 0.99}, run_id="r", content_hash="h", pair=(0, 1))
