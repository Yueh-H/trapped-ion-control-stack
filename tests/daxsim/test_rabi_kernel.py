"""Bundled clean-room ARTIQ-like kernel compatibility runtime 的測試。

    python -m pytest tests/daxsim -v

它以 vanilla Python、零 vendor runtime 相依執行；它 does not run the ARTIQ
compiler。edge-counter readout 是 deterministic constant-rate photon source，
只能驗證軟體時序與接線契約，不能證明硬體或 vendor runtime 相容性。
"""

import math
import threading

import pytest

from tisl import registry
from tisl.analysis import get as get_fitter
from tisl.contracts import RunConfig, RunId, ScanAxis, TerminalState
from tisl.core import Pipeline
from tisl.core.faults import Fault, FaultKind
from tisl.kernels import harness
from tisl.kernels.contract import (
    DS_BRIGHT,
    DS_PULSE_SPAN_MU,
    DS_RAW_COUNTS,
    DS_READOUT_SOURCE,
    DS_SHOTS,
    DS_X_US,
    MODEL_T_PI_US,
    READOUT_EDGE_COUNTER,
    READOUT_HOST_MODEL,
    US,
)

pytestmark = pytest.mark.daxsim

#: 小而夠用：9 個點、40 shots 讓整組測試在一秒等級跑完，
#: 同時仍然足以看出 Rabi 週期。demo 才用大一點的數字。
POINTS = 9
SHOTS = 40
STOP_US = 12.0


@pytest.fixture(autouse=True)
def require_dax_sim():
    """bundled compatibility runtime 不可用時逐個跳過並附上理由。"""
    try:
        harness.require_dax_sim()
    except harness.DaxSimUnavailable as exc:
        pytest.skip(str(exc))


def make_config(**overrides) -> RunConfig:
    base = dict(
        profile_id="rabi_time_scan", adapter="artiq_sim",
        axes=(ScanAxis("raman", "time", 0.0, STOP_US, POINTS),),
        shots=SHOTS, seed=20260806, analysis="rabi", label="daxsim",
    )
    base.update(overrides)
    return RunConfig(**base)


def build_pipeline(**adapter_kwargs) -> Pipeline:
    return Pipeline(
        registry.get("artiq_sim", **adapter_kwargs),
        now=lambda: "20260806-120000",
        analyzer=get_fitter("rabi"),
        analysis_version="1.0.0",
        source_commit="test",
    )


# --- 這條 clean-room lane 可獨立執行 ----------------------------------------

def test_the_real_kernel_runs_through_the_unchanged_pipeline():
    """同一條 pipeline，換掉的只有 adapter。"""
    result = build_pipeline().run(make_config())
    assert result.terminal_state is TerminalState.COMPLETED
    assert result.completed_points == POINTS
    assert result.evidence.claim_level.value == "software_simulated"


def test_the_fit_recovers_the_models_own_t_pi():
    """R² 高只證明擬合鏈正確——真值是我們自己設的，這條測試也只斷言到這裡。"""
    result = build_pipeline().run(make_config(shots=200, axes=(ScanAxis("raman", "time", 0.0, STOP_US, 25),)))
    assert result.fit["r_squared"] > 0.95
    assert result.fit["t_pi"] == pytest.approx(MODEL_T_PI_US, rel=0.05)


def test_same_seed_gives_byte_identical_evidence():
    a = build_pipeline().run(make_config())
    b = build_pipeline().run(make_config())
    assert a.evidence.content_sha256() == b.evidence.content_sha256()


def test_a_different_seed_gives_different_evidence():
    """否則上一條測試會在 seed 根本沒被用到的情況下也通過。"""
    a = build_pipeline().run(make_config())
    b = build_pipeline().run(make_config(seed=1))
    assert a.evidence.content_sha256() != b.evidence.content_sha256()


# --- compatibility timeline 實際記錄的東西 ---------------------------------

def test_the_kernel_measures_the_requested_pulse_length_on_the_simulated_timeline():
    """這是 clean-room compatibility timeline 提供的軟體時序證據。

    ``now_mu()`` 的差值來自 simulated software timeline；它不是回填常數，
    但也不構成 RTIO 或硬體驗證。
    """
    from tisl.kernels.harness import sim_env
    from tisl.kernels.rabi_scan import RabiScan

    with sim_env(RabiScan, arguments={
        "start_us": 0.0, "stop_us": STOP_US, "points": POINTS, "shots": 2,
        "readout_source": READOUT_HOST_MODEL,
    }) as env:
        env.prepare()
        env.run()
        spans = list(env.get_dataset(DS_PULSE_SPAN_MU))
        xs = list(env.get_dataset(DS_X_US))

    assert len(spans) == POINTS
    for x_us, span_mu in zip(xs, spans):
        assert abs(int(span_mu) - int(env.core.seconds_to_mu(x_us * US))) <= 1


def test_the_kernel_publishes_every_declared_dataset():
    """dataset key 是契約。少發一個，下游只會安靜地讀到預設值。"""
    from tisl.kernels.harness import sim_env
    from tisl.kernels.rabi_scan import RabiScan

    with sim_env(RabiScan, arguments={
        "start_us": 0.0, "stop_us": STOP_US, "points": 3, "shots": 2,
        "readout_source": READOUT_HOST_MODEL,
    }) as env:
        env.prepare()
        env.run()
        for key in (DS_X_US, DS_BRIGHT, DS_RAW_COUNTS, DS_SHOTS, DS_PULSE_SPAN_MU):
            assert env.get_dataset(key) is not None, f"{key} was never published"
        # 讀出來源跟著資料走，不是只寫在報告開頭。
        assert env.get_dataset(DS_READOUT_SOURCE) == READOUT_HOST_MODEL


def test_nested_sim_env_restores_the_outer_runtime():
    from tisl.kernels.harness import EnvExperiment, delay_mu, now_mu, sim_env

    with sim_env(EnvExperiment) as outer:
        outer_switch = outer.get_device("ttl_cooling")
        outer_switch.on()
        delay_mu(11)
        assert now_mu() == 11

        with sim_env(EnvExperiment) as inner:
            inner_switch = inner.get_device("ttl_cooling")
            assert inner_switch is not outer_switch
            assert inner_switch.state is False
            delay_mu(101)
            assert now_mu() == 101

        assert now_mu() == 11
        assert outer_switch.state is True

    with pytest.raises(harness.CleanroomRuntimeError, match="outside sim_env"):
        now_mu()


def test_overlapping_sim_envs_are_isolated_by_execution_context():
    """Both contexts stay open while their timelines advance in parallel.

    A process-global active runtime accumulates both threads into one timeline;
    a context-local runtime preserves the independent timelines and states over
    many forced interleavings.
    """
    from tisl.kernels.harness import EnvExperiment, delay_mu, now_mu, sim_env

    entered = threading.Barrier(2)
    advanced = threading.Barrier(2)
    observed = threading.Barrier(2)
    recorded = threading.Barrier(2)
    rounds = 64
    results: dict[str, tuple[int, bool]] = {}
    errors: list[BaseException] = []

    def worker(name: str, duration_mu: int, switch_on: bool) -> None:
        try:
            with sim_env(EnvExperiment) as env:
                switch = env.get_device("ttl_cooling")
                switch.on() if switch_on else switch.off()
                entered.wait(timeout=5)
                for _ in range(rounds):
                    delay_mu(duration_mu)
                    advanced.wait(timeout=5)
                    observed.wait(timeout=5)
                results[name] = (now_mu(), switch.state)
                recorded.wait(timeout=5)
        except BaseException as exc:  # noqa: BLE001 - propagate worker failures to the test thread
            errors.append(exc)
            for barrier in (entered, advanced, observed, recorded):
                barrier.abort()

    first = threading.Thread(target=worker, args=("first", 10, True), daemon=True)
    second = threading.Thread(target=worker, args=("second", 100, False), daemon=True)
    first.start()
    second.start()
    first.join(timeout=10)
    second.join(timeout=10)

    assert not first.is_alive() and not second.is_alive(), "concurrency regression test deadlocked"
    assert not errors
    assert results == {"first": (640, True), "second": (6400, False)}


def test_a_wrong_pulse_length_is_caught_instead_of_producing_a_pretty_curve(monkeypatch):
    """時間軸比對必須真的接在逐點迴圈上，不能只是一個沒人呼叫的純函式。"""
    from tisl.kernels.rabi_scan import RabiScan

    original = RabiScan.point_result

    def wrong_span(self, index):
        bright, raw, span_mu = original(self, index)
        return bright, raw, span_mu + 1000  # 1 us 的偏差

    monkeypatch.setattr(RabiScan, "point_result", wrong_span)

    with pytest.raises(Fault) as excinfo:
        registry.get("artiq_sim").execute(
            make_config(), RunId.mint("x", now="20260806-000000"), lambda _p: True
        )
    fault = excinfo.value
    assert fault.kind is FaultKind.COMPILER_MISMATCH
    assert not fault.retryable, "a mismatched sequence does not become correct on retry"


# --- 誠實的陰性結果 ---------------------------------------------------------

def test_the_simulated_photon_counter_is_state_independent():
    """Bundled EdgeCounter 是 deterministic constant-rate photon source。

    所以 ``edge_counter`` 讀出跑出來的是一條平的曲線。這是這條 lane
    最重要的陰性結果：它只能證明軟體接線通了，不能證明任何量子態判別、
    vendor runtime 或硬體行為。
    """
    ys: list[float] = []
    registry.get("artiq_sim", readout_source=READOUT_EDGE_COUNTER).execute(
        make_config(), RunId.mint("x", now="20260806-000000"),
        lambda point: (ys.append(point.y), True)[1],
    )
    assert len(ys) == POINTS
    assert len(set(ys)) == 1, f"a state-independent source produced a varying curve: {ys}"


def test_a_flat_curve_fails_acceptance_rather_than_being_reported_as_a_result():
    result = build_pipeline(readout_source=READOUT_EDGE_COUNTER).run(make_config())
    assert result.evidence.acceptance is not None
    assert result.evidence.acceptance.accepted is False
    assert result.evidence.acceptance.reasons


def test_the_evidence_says_which_readout_the_numbers_came_from():
    for source, needle in (
        (READOUT_HOST_MODEL, "not from the photon counter"),
        (READOUT_EDGE_COUNTER, "constant-rate photon source"),
    ):
        result = build_pipeline(readout_source=source).run(make_config())
        assert any(needle in item for item in result.evidence.does_not_prove), source


# --- 取消 -------------------------------------------------------------------

def test_cancelling_midway_keeps_the_points_already_taken():
    taken: list[int] = []

    def sink(point):
        taken.append(point.index)
        return len(taken) < 3

    registry.get("artiq_sim").execute(
        make_config(), RunId.mint("x", now="20260806-000000"), sink
    )
    assert taken == [0, 1, 2]


def test_a_cancelled_run_settles_as_interrupted_with_partial_evidence():
    seen: list[int] = []
    pipeline = Pipeline(
        registry.get("artiq_sim"),
        now=lambda: "20260806-120000",
        analyzer=get_fitter("rabi"),
        analysis_version="1.0.0",
        source_commit="test",
        on_point=lambda point: seen.append(point.index),
        cancel=lambda: len(seen) >= 4,
    )
    result = pipeline.run(make_config())
    assert result.terminal_state is TerminalState.INTERRUPTED
    assert result.is_partial
    assert 0 < result.completed_points < POINTS


# --- 兩條 lane 的可比性 -----------------------------------------------------

def test_both_simulation_lanes_agree_on_the_physics_they_declare():
    """``sim`` 與 ``artiq_sim`` 用同一條公式；它們的曲線應該落在同一個模型上。

    不比對逐點數值（兩者的抽樣順序不同），只比對擬合出來的週期——
    如果哪天有人改了其中一邊的公式，這條測試會失敗。
    """
    cfg = make_config(shots=400, axes=(ScanAxis("raman", "time", 0.0, STOP_US, 25),))
    artiq_fit = build_pipeline().run(cfg).fit
    sim_fit = Pipeline(
        registry.get("sim"), now=lambda: "20260806-120000",
        analyzer=get_fitter("rabi"), analysis_version="1.0.0", source_commit="test",
    ).run(cfg).fit
    assert artiq_fit["t_pi"] == pytest.approx(sim_fit["t_pi"], rel=0.05)
    assert not math.isnan(artiq_fit["r_squared"])
