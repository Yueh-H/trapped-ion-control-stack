"""Deterministic Rabi and MS control-parameter optimization."""

from __future__ import annotations

import json
import math
from dataclasses import replace

import pytest

from tisl.compiler.profiles import magic_reference, raman_reference
from tisl.optimization import (
    CONTROL_OPTIMIZATION_SCHEMA,
    ControlOptimizationError,
    control_optimizer_catalog,
    optimize_control,
)


def test_catalog_is_the_input_schema_for_both_optimizers():
    catalog = control_optimizer_catalog()
    assert [item["optimizer_id"] for item in catalog] == [
        "rabi_pi_pulse", "ms_phase_robustness",
    ]
    assert {item["objective"] for item in catalog} == {
        "sampled_worst_case_population_transfer", "worst_phase_space_closure_error",
    }
    assert all(item["parameters"] for item in catalog)
    assert [binding["role"] for binding in catalog[0]["scan_bindings"]] == [
        "axis", "setpoint",
    ]
    assert catalog[1]["scan_bindings"][0]["block_id"] == "gate_operation"


def test_optimizer_resolves_server_owned_scan_bindings_from_best_parameters():
    payload = optimize_control("rabi_pi_pulse", magic_reference(), {}).to_dict()
    axis, setpoint = payload["scan_bindings"]

    assert axis["source_parameter"] == "duration_us"
    assert axis["parameter"] == "duration_us"
    assert axis["role"] == "axis"
    assert axis["start"] < axis["value"] < axis["stop"]
    assert axis["points"] == 31
    assert setpoint == {
        "source_parameter": "amplitude",
        "block_id": "gate_operation",
        "parameter": "amplitude",
        "role": "setpoint",
        "unit": "fraction",
        "value": payload["best_parameters"]["amplitude"],
    }


@pytest.mark.parametrize("profile", [magic_reference(), raman_reference()])
def test_rabi_optimizer_improves_a_robust_pi_pulse_deterministically(profile):
    first = optimize_control("rabi_pi_pulse", profile, {}).to_dict()
    second = optimize_control("rabi_pi_pulse", profile, {}).to_dict()

    assert first == second
    assert first["schema_version"] == CONTROL_OPTIMIZATION_SCHEMA
    assert first["objective"]["direction"] == "maximize"
    assert first["objective"]["after"] > first["objective"]["before"]
    assert first["objective"]["after"] > 0.99
    assert 0.05 <= first["best_parameters"]["amplitude"] <= 1.0
    assert first["best_parameters"]["duration_us"] > 0.0
    assert len(first["trace"]) >= 2
    assert len(first["curves"]["initial"]) == 41
    assert len(first["curves"]["optimized"]) == 41
    assert first["metrics"]["detuning_probe_count"] == 2001
    assert first["metrics"]["amplitude_probe_count"] == 3


def test_rabi_large_span_does_not_miss_internal_population_zeros():
    """A five-point endpoint objective badly overestimated this case as 0.126."""
    profile = magic_reference()
    payload = optimize_control("rabi_pi_pulse", profile, {
        "detuning_span_khz": 500.0,
        "amplitude_error_fraction": 0.0,
        "max_iterations": 5,
    }).to_dict()
    best = payload["best_parameters"]
    calibration = profile.calibration(0)
    reference_t_pi = (
        calibration["t_pi_us"]
        if "t_pi_us" in calibration
        else 500.0 / calibration["rabi_khz"]
    )
    reference_amplitude = calibration["drive_amplitude"]

    def probability(detuning_khz: float) -> float:
        omega = (
            math.pi / reference_t_pi
            * best["amplitude"] / reference_amplitude
        )
        delta = 2.0 * math.pi * (
            best["detuning_compensation_khz"] + detuning_khz
        ) / 1000.0
        generalized = math.hypot(omega, delta)
        return (omega / generalized) ** 2 * math.sin(
            generalized * best["duration_us"] / 2.0
        ) ** 2

    dense_worst = min(probability(-500.0 + index * 0.25) for index in range(4001))
    assert payload["objective"]["after"] < 1e-4
    assert dense_worst <= payload["objective"]["after"] + 1e-15
    assert payload["objective"]["after"] - dense_worst < 1e-4
    assert any("between" in item for item in payload["does_not_prove"])


def test_ms_optimizer_reduces_worst_case_closure_by_more_than_fivefold():
    payload = optimize_control(
        "ms_phase_robustness", raman_reference(), {"segments": 4}
    ).to_dict()

    assert payload["objective"]["direction"] == "minimize"
    assert payload["objective"]["after"] < payload["objective"]["before"] / 5.0
    assert payload["objective"]["after"] < 0.02
    assert payload["best_parameters"]["segments"] == 4
    assert len(payload["best_parameters"]["phase_turns"]) == 4
    assert math.isfinite(payload["best_parameters"]["rabi_khz"])
    assert payload["curves"]["optimized"][0]["x"] == pytest.approx(
        -payload["curves"]["optimized"][-1]["x"]
    )


def test_results_are_standard_json_and_state_their_claim_boundary():
    for optimizer_id, profile in (
        ("rabi_pi_pulse", magic_reference()),
        ("ms_phase_robustness", raman_reference()),
    ):
        payload = optimize_control(optimizer_id, profile, {}).to_dict()
        encoded = json.dumps(payload, allow_nan=False, sort_keys=True)
        assert encoded
        assert payload["does_not_prove"]
        assert any("physical" in item for item in payload["does_not_prove"])


@pytest.mark.parametrize("parameters,match", [
    ({"qubit": 2}, "no calibration"),
    ({"detuning_span_khz": float("nan")}, "finite"),
    ({"amplitude_error_fraction": "0.1"}, "JSON float"),
    ({"not_a_parameter": 1}, "unknown parameters"),
])
def test_rabi_invalid_requests_fail_closed(parameters, match):
    with pytest.raises(ControlOptimizationError, match=match):
        optimize_control("rabi_pi_pulse", magic_reference(), parameters)


def test_ms_requires_a_characterised_raman_profile_and_valid_segments():
    with pytest.raises(ControlOptimizationError, match="incompatible with modality"):
        optimize_control("ms_phase_robustness", magic_reference(), {})
    disguised_magic = replace(magic_reference(), globals={
        "motional_mode_khz": 1000.0,
        "ms_detuning_khz": 5.0,
        "lamb_dicke_eta": 0.07,
    })
    with pytest.raises(ControlOptimizationError, match="incompatible with modality"):
        optimize_control("ms_phase_robustness", disguised_magic, {})
    with pytest.raises(ControlOptimizationError, match="outside"):
        optimize_control("ms_phase_robustness", raman_reference(), {"segments": 9})


def test_unknown_optimizer_is_rejected_with_available_ids():
    with pytest.raises(ControlOptimizationError, match="available"):
        optimize_control("perfect_gate_magic", magic_reference(), {})
