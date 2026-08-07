from dataclasses import replace

import pytest

from tisl.calibration.autocal import (
    Candidate, MS_GATE_PHASE, Provenance, Quality, RABI_PI_TIME, TrustedEvidence, commit, preview,
    recipe_catalog,
)
from tisl.calibration.graph import CalibrationGraph, CalibrationGraphError, CalibrationNode, CalibrationState
from tisl.calibration.store import CalibrationStore
from tisl.contracts import CalibrationRejected, DataSource


def test_schema_versioned_registry_and_simulated_candidate():
    assert {recipe.recipe_id for recipe in recipe_catalog()} == {RABI_PI_TIME.recipe_id, MS_GATE_PHASE.recipe_id}
    assert {recipe.schema_version for recipe in recipe_catalog()} == {"tisl.autocal/v1"}
    candidate = preview("rabi_pi_time", {"value": 4.2, "r_squared": 0.99}, run_id="r1", content_hash="h1")
    assert candidate.key == "raman.t_pi_us"
    assert candidate.quality.accepted
    assert candidate.provenance.data_source is DataSource.SOFTWARE_SIM


def test_quality_is_fail_closed_and_synthetic_preview_cannot_commit():
    candidate = preview("rabi_pi_time", {"value": 4.2, "r_squared": 0.2}, run_id="r1", content_hash="h1")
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
    simulated = preview("ms_gate_angle_phase", {"value": 0.125, "r_squared": 0.99}, run_id="r2", content_hash="h2")
    with pytest.raises(CalibrationRejected, match="TrustedEvidence"):
        commit(simulated, {"data_source": "real"}, store, now_h=2.0)  # type: ignore[arg-type]
    real = replace(simulated, provenance=Provenance("r2", DataSource.REAL, "h2"))
    entry = commit(real, TrustedEvidence("r2", "h2"), store, now_h=2.0)
    assert entry.data_source is DataSource.REAL
    path = tmp_path / "calibrations.json"
    store.save(path)
    assert CalibrationStore.load(path).values[real.key].value == pytest.approx(0.125)


def test_ttl_hash_propagation_order_and_cycle_rejection():
    graph = CalibrationGraph((
        CalibrationNode("laser", ttl_hours=8),
        CalibrationNode("rabi", ("laser",), ttl_hours=4),
        CalibrationNode("ms", ("rabi",), ttl_hours=2),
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
