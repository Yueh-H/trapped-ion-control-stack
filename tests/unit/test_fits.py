import math

import pytest

from tisl.analysis import get, names
from tisl.contracts import LivePoint, RunId


def test_registry_lists_known_fitters():
    assert set(names()) >= {
        "rabi", "exponential_decay", "linear", "ramsey", "lorentzian",
        "parity_phase",
    }


def test_unknown_fitter_fails_loudly():
    with pytest.raises(KeyError, match="unknown fitter"):
        get("magic")


def test_rabi_recovers_the_period_it_was_given():
    t_pi = 4.2
    xs = [i * 0.4 for i in range(30)]
    ys = [math.sin(math.pi * x / (2 * t_pi)) ** 2 for x in xs]
    fit = get("rabi")(xs, ys)
    assert fit["r_squared"] > 0.999
    assert abs(fit["t_pi"] - t_pi) < 0.1


def test_rabi_reports_low_quality_on_noise_rather_than_inventing_a_period():
    xs = [i * 0.4 for i in range(30)]
    ys = [0.5, 0.1, 0.9, 0.2, 0.8] * 6
    fit = get("rabi")(xs, ys)
    assert fit["r_squared"] < 0.5


def test_decay_recovers_tau():
    tau = 3.0
    xs = [i * 0.5 for i in range(25)]
    ys = [math.exp(-x / tau) for x in xs]
    fit = get("exponential_decay")(xs, ys)
    assert fit["r_squared"] > 0.999
    assert abs(fit["tau"] - tau) < 0.1


def test_ramsey_recovers_period_and_lorentzian_recovers_center():
    xs = [-6.0 + 0.25 * index for index in range(49)]
    ramsey = [0.5 + 0.45 * math.cos(2 * math.pi * (x - 0.6) / 4.0) for x in xs]
    ramsey_fit = get("ramsey")(xs, ramsey)
    assert ramsey_fit["r_squared"] > 0.999
    assert ramsey_fit["period"] == pytest.approx(4.0, abs=0.05)

    spectrum = [0.03 + 0.9 / (1 + ((x - 1.8) / 2.4) ** 2) for x in xs]
    spectrum_fit = get("lorentzian")(xs, spectrum)
    assert spectrum_fit["r_squared"] > 0.999
    assert spectrum_fit["center"] == pytest.approx(1.8, abs=0.25)
    assert spectrum_fit["fwhm"] == pytest.approx(4.8, abs=0.5)


def test_fits_are_deterministic():
    """同樣的輸入必須得到逐位元相同的輸出——這是 replay 能比對 hash 的前提。"""
    xs = [i * 0.4 for i in range(20)]
    ys = [math.sin(math.pi * x / 8.4) ** 2 for x in xs]
    assert get("rabi")(xs, ys) == get("rabi")(xs, ys)


def test_too_few_points_is_an_error_not_a_guess():
    with pytest.raises(ValueError, match="at least 3"):
        get("rabi")([0.0, 1.0], [0.0, 1.0])


def test_parity_phase_projects_typed_joint_counts_instead_of_livepoint_y():
    points: list[LivePoint] = []
    shots = 2_000
    run_id = RunId("20260815-000000-parity-a1b2")
    for index in range(33):
        phase_turns = index / 32
        target_parity = math.cos(2 * math.pi * phase_turns)
        odd = round((1.0 - target_parity) * shots / 2.0)
        even = shots - odd
        counts = (even, odd, 0, 0)
        points.append(LivePoint(
            run_id=run_id,
            index=index,
            x=phase_turns,
            y=0.5,  # deliberately flat: this must not be the fitted observable
            shots=shots,
            counts=counts,
            readout_qubits=(0, 1),
            per_qubit_counts=((even, odd), (shots, 0)),
            coordinates=(phase_turns,),
            axis_addresses=("gate:rz.phase_turns",),
        ))

    fit = get("parity_phase").analyze_points(points)

    assert fit["amplitude"] == pytest.approx(1.0, abs=0.001)
    assert fit["r_squared"] > 0.999999
    assert fit["closure_error"] == 0.0
    assert fit["displayed_points"] == 33.0
    assert fit["fitted_points"] == 32.0


def test_parity_phase_fails_closed_without_exactly_two_qubit_joint_counts():
    point = LivePoint(
        run_id=RunId("20260815-000000-parity-a1b2"),
        index=0,
        x=0.0,
        y=0.0,
        shots=10,
        counts=(10, 0),
        readout_qubits=(0,),
        per_qubit_counts=((10, 0),),
    )

    with pytest.raises(ValueError, match="exactly two qubits"):
        get("parity_phase").analyze_points([point] * 5)
