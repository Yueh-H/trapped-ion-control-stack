"""MS 閘的設計檢查。**不需要 ARTIQ。**

這個檔案釘住的是：一個「看起來正常」的波形可能是一個壞掉的閘，
而壞在哪裡是**算得出來的**——所以它應該在送去執行之前就被擋下來。
"""

import math

import pytest

from tisl.compiler.ms_gate import (
    CLOSURE_TOLERANCE,
    MAX_DDS_PROFILES,
    MSGateError,
    MSGateSpec,
    MSSegment,
    closure_error,
    from_profile,
    optimise_phases,
    plain,
    require_valid,
    robustness,
    sampled_sinusoid,
    solve_rabi_khz,
    trajectory,
    validate,
)
from tisl.compiler.profiles import magic_reference, raman_reference
from tisl.kernels.ms_gate_contract import MAX_DDS_PROFILES as KERNEL_MAX_PROFILES

SPEC = MSGateSpec(mode_khz=1000.0, detuning_khz=5.0, loops=1, eta=0.1)


# --- 文獻關係式 --------------------------------------------------------------

def test_gate_time_is_K_over_epsilon():
    """τ = K/ε。ε=5 kHz、K=1 ⇒ 200 μs。"""
    assert SPEC.gate_us == pytest.approx(200.0)
    assert MSGateSpec(mode_khz=1000.0, detuning_khz=5.0, loops=2, eta=0.1).gate_us == pytest.approx(400.0)


def test_rabi_follows_eta_omega_equals_epsilon_over_two_root_K():
    assert SPEC.unmodulated_rabi_khz == pytest.approx(5.0 / (2 * 0.1 * 1.0))
    two_loops = MSGateSpec(mode_khz=1000.0, detuning_khz=5.0, loops=2, eta=0.1)
    assert two_loops.unmodulated_rabi_khz == pytest.approx(5.0 / (2 * 0.1 * math.sqrt(2)))


def test_the_bichromatic_tones_sit_at_the_sidebands_minus_the_detuning():
    assert SPEC.tone_offset_khz == pytest.approx(995.0)


def test_the_unmodulated_gate_closes_exactly():
    """這是 τ = K/ε 的獨立確認：軌跡走完整數圈就回到原點。

    如果閘長公式錯了，這條測試會失敗——它不依賴任何幾何相位的慣例常數。
    """
    assert closure_error(plain(SPEC)) < 1e-6


@pytest.mark.parametrize("loops", [1, 2, 3])
def test_it_closes_for_any_whole_number_of_loops(loops):
    spec = MSGateSpec(mode_khz=1000.0, detuning_khz=5.0, loops=loops, eta=0.1)
    assert closure_error(plain(spec)) < 1e-6


def test_a_gate_cut_short_does_not_close():
    """負面對照。沒有它，上面那些「閉合」只證明函式回傳小數字。"""
    truncated = SPEC.with_segments((MSSegment(duration_us=SPEC.gate_us * 0.7),))
    # with_segments 會正規化長度，所以直接構造一個短的
    short = MSGateSpec(mode_khz=1000.0, detuning_khz=5.0, loops=1, eta=0.1,
                       segments=(MSSegment(duration_us=140.0),))
    assert closure_error(short) > 0.1
    assert truncated.gate_us == pytest.approx(SPEC.gate_us)


@pytest.mark.parametrize("detuning_error_khz", [-0.5, 0.0, 0.375])
def test_fast_closure_endpoint_matches_the_declared_midpoint_trajectory(
    detuning_error_khz,
):
    shaped = SPEC.with_segments((
        MSSegment(1.0, 0.0),
        MSSegment(1.0, 0.17),
        MSSegment(1.0, -0.23),
        MSSegment(1.0, 0.41),
    ))
    endpoint = trajectory(shaped, detuning_error_khz=detuning_error_khz)[-1]
    expected = abs(endpoint) / (shaped.gate_us * 1e-6)

    assert closure_error(
        shaped, detuning_error_khz=detuning_error_khz,
    ) == pytest.approx(expected, rel=1e-12, abs=1e-15)


# --- 相位調變：有調變 ≠ 穩健 --------------------------------------------------

def test_optimised_phases_are_much_more_robust_than_the_plain_gate():
    """相位調變買到的東西，用數字說。"""
    plain_worst = validate(plain(SPEC)).worst_closure_over_detuning
    tuned_worst = validate(optimise_phases(SPEC, 4)).worst_closure_over_detuning
    assert plain_worst > 0.05
    assert tuned_worst < plain_worst / 5.0


def test_a_pretty_analytic_phase_shape_does_not_buy_robustness():
    """這條測試存在，是因為我原本以為它會。

    套一個好看的正弦相位形狀，在 ±10% 失諧下比完全不調變**更差**。
    穩健的相位是解出來的，不是套出來的。
    """
    plain_worst = validate(plain(SPEC)).worst_closure_over_detuning
    sinusoid_worst = validate(sampled_sinusoid(SPEC, 8, 0.2, cycles=2.0)).worst_closure_over_detuning
    assert sinusoid_worst > plain_worst


def test_the_optimiser_is_deterministic():
    """固定 seed + 固定重啟次數 ⇒ 逐 byte 相同的相位。重播要比對得起來。"""
    first = optimise_phases(SPEC, 4)
    second = optimise_phases(SPEC, 4)
    assert [s.phase_turns for s in first.segments] == [s.phase_turns for s in second.segments]


@pytest.mark.parametrize("n_segments", [2, 4, MAX_DDS_PROFILES])
def test_an_optimised_plan_still_closes_at_the_design_detuning(n_segments):
    assert closure_error(optimise_phases(SPEC, n_segments)) < CLOSURE_TOLERANCE


def test_robustness_is_reported_over_a_symmetric_detuning_span():
    curve = robustness(plain(SPEC), points=11)
    offsets = [offset for offset, _ in curve]
    assert offsets[0] == pytest.approx(-offsets[-1])
    # 奇數點數 ⇒ 0 偏移（也就是設計點本身）一定被算到
    assert min(abs(offset) for offset in offsets) == pytest.approx(0.0, abs=1e-12)


# --- 幾何相位由比值求出（不寫死慣例常數）-------------------------------------

def test_the_unmodulated_solve_reproduces_the_literature_rabi():
    """比值法在未調變的情形必須退回課本的值——否則比值的基準就錯了。"""
    assert solve_rabi_khz(plain(SPEC)) == pytest.approx(SPEC.unmodulated_rabi_khz, rel=1e-6)


def test_a_smaller_target_angle_needs_a_weaker_drive():
    quarter = plain(SPEC)
    eighth = plain(MSGateSpec(mode_khz=1000.0, detuning_khz=5.0, loops=1, eta=0.1,
                              target_angle=math.pi / 8))
    assert solve_rabi_khz(eighth) < solve_rabi_khz(quarter)
    # Θ ∝ Ω² ⇒ 角度減半，Ω 應該是 1/√2 倍
    assert solve_rabi_khz(eighth) == pytest.approx(solve_rabi_khz(quarter) / math.sqrt(2.0), rel=1e-6)


def test_a_segment_plan_that_encloses_no_area_is_refused():
    """圍不出面積就產生不了糾纏相位，不管驅動開多大。"""
    degenerate = SPEC.with_segments((MSSegment(1.0, 0.0), MSSegment(1.0, 0.5)))
    report = validate(degenerate)
    assert not report.ok


# --- fail-closed --------------------------------------------------------------

def test_a_design_that_does_not_close_is_refused_before_execution():
    bad = MSGateSpec(mode_khz=1000.0, detuning_khz=5.0, loops=1, eta=0.1,
                     segments=(MSSegment(duration_us=140.0),))
    with pytest.raises(MSGateError, match="does not close"):
        require_valid(bad)


def test_more_segments_than_the_hardware_has_profiles_is_refused():
    too_many = SPEC.with_segments(tuple(MSSegment(1.0, 0.0) for _ in range(MAX_DDS_PROFILES + 1)))
    report = validate(too_many)
    assert any("RAM mode" in problem for problem in report.problems)


def test_the_optimiser_refuses_a_segment_count_the_hardware_cannot_run():
    with pytest.raises(MSGateError, match="single-tone profiles"):
        optimise_phases(SPEC, MAX_DDS_PROFILES + 1)


def test_the_host_and_the_kernel_agree_on_how_many_profiles_exist():
    """同一個硬體事實寫在兩個地方；兩個地方就會漂移，除非有人釘住它。"""
    assert MAX_DDS_PROFILES == KERNEL_MAX_PROFILES == 8


def test_a_detuning_comparable_to_the_mode_is_refused():
    """ε ≪ ν 是邊帶近似的前提。不成立時整個設計都沒有意義。"""
    with pytest.raises(MSGateError, match="sideband approximation"):
        MSGateSpec(mode_khz=10.0, detuning_khz=10.0, loops=1, eta=0.1)


@pytest.mark.parametrize("eta", [0.0, 1.0, -0.1, 1.5])
def test_an_impossible_lamb_dicke_parameter_is_refused(eta):
    with pytest.raises(MSGateError, match="Lamb-Dicke"):
        MSGateSpec(mode_khz=1000.0, detuning_khz=5.0, loops=1, eta=eta)


@pytest.mark.parametrize("field", [
    "mode_khz", "detuning_khz", "eta", "target_angle", "spin_phase_turns",
])
def test_non_finite_gate_parameters_are_refused(field):
    values = {
        "mode_khz": 1000.0,
        "detuning_khz": 5.0,
        "loops": 1,
        "eta": 0.1,
        field: float("nan"),
    }
    with pytest.raises(MSGateError, match="finite"):
        MSGateSpec(**values)


@pytest.mark.parametrize("field", ["duration_us", "phase_turns"])
def test_non_finite_segment_parameters_are_refused(field):
    values = {"duration_us": 10.0, "phase_turns": 0.0, field: float("inf")}
    with pytest.raises(MSGateError, match="finite"):
        MSSegment(**values)


# --- 從 DeviceProfile 取參數 --------------------------------------------------

def test_a_raman_profile_supplies_everything_the_design_needs():
    spec = from_profile(raman_reference())
    assert spec.gate_us == pytest.approx(200.0)
    assert validate(spec).ok


def test_a_profile_without_a_characterised_eta_is_refused():
    """沒被特性化過的機器不該看起來也能跑糾纏閘。"""
    with pytest.raises(MSGateError, match="lamb_dicke_eta"):
        from_profile(magic_reference())
