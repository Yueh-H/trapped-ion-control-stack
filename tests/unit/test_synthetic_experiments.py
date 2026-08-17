"""Software experiment profiles produce shaped, reproducible telemetry."""

import pytest

from tisl.adapters.sim import SimAdapter
from tisl.analysis import get as get_fitter
from tisl.contracts import RunConfig, RunId, ScanAxis
from tisl.simulation import experiment_catalog


def _run(
    model: str,
    *,
    start: float,
    stop: float,
    points: int,
    parameters: dict[str, float],
    qubits: tuple[int, ...] = (0,),
):
    seen = []
    config = RunConfig(
        profile_id=f"test-{model}", adapter="sim",
        axes=(ScanAxis(model, "x", start, stop, points),),
        shots=1200, qubits=qubits, seed=91, analysis="linear", label="synthetic",
        extras={"experiment_model": model, "model_parameters": parameters},
    )
    SimAdapter().execute(
        config, RunId.mint(model, now="20260807-000000"),
        lambda point: seen.append(point) or True,
    )
    return seen


def test_catalog_exposes_distinct_physics_shaped_models():
    assert {item["model_id"] for item in experiment_catalog()} == {
        "exponential_decay", "lorentzian", "ms_population", "parity_fringe", "rabi", "ramsey",
    }


@pytest.mark.parametrize(
    "model,analysis,start,stop,points,parameters,fit_key,expected,tolerance",
    [
        ("rabi", "rabi", 0.0, 12.0, 31, {"t_pi": 4.2}, "t_pi", 4.2, 0.25),
        ("ramsey", "ramsey", -6.0, 6.0, 49,
         {"period": 4.0, "center": 0.6, "contrast": 0.9}, "period", 4.0, 0.2),
        ("lorentzian", "lorentzian", -12.0, 12.0, 49,
         {"center": 1.8, "half_width": 2.4, "contrast": 0.9}, "center", 1.8, 0.5),
        ("exponential_decay", "exponential_decay", 0.0, 16.0, 33,
         {"tau": 5.2, "amplitude": 0.9, "offset": 0.05}, "tau", 5.2, 0.7),
        ("ms_population", "rabi", 0.0, 650.0, 41,
         {"inversion_time": 313.0, "contrast": 0.94}, "t_pi", 313.0, 15.0),
    ],
)
def test_models_are_accepted_by_their_declared_analysis(
    model, analysis, start, stop, points, parameters, fit_key, expected, tolerance,
):
    telemetry = _run(
        model, start=start, stop=stop, points=points, parameters=parameters,
        qubits=(0, 1) if model == "ms_population" else (0,),
    )
    fit = get_fitter(analysis)(
        [point.x for point in telemetry], [point.y for point in telemetry],
    )
    assert fit["r_squared"] > 0.95
    assert fit[fit_key] == pytest.approx(expected, abs=tolerance)
    assert all(point.per_qubit_photon_histograms for point in telemetry)


def test_ms_population_is_jointly_correlated_not_two_independent_rabi_draws():
    telemetry = _run(
        "ms_population", start=313.0, stop=313.0, points=1,
        parameters={"inversion_time": 313.0}, qubits=(0, 1),
    )
    assert telemetry[0].counts[1] == 0
    assert telemetry[0].counts[2] == 0
    assert sum(telemetry[0].counts) == telemetry[0].shots
