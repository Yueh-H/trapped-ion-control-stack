"""相位調變 MS 閘的 bundled clean-room ARTIQ-like kernel 相容測試。

它以 vanilla Python、零 vendor runtime 相依執行，只能證明時序與裝置操作
順序；它 does not run the ARTIQ compiler。閘的**設計**由
:mod:`tests.unit.test_ms_gate_design` 檢查，而且那一步在 host 端、
在送去執行之前就完成了。
"""

import math

import pytest

from tisl.compiler.ms_gate import MSGateSpec, optimise_phases, plain, require_valid
from tisl.kernels import harness
from tisl.kernels.ms_gate_contract import (
    DS_CARRIER_MHZ,
    DS_GATE_SPAN_MU,
    DS_N_SEGMENTS,
    DS_PROFILE_ORDER,
    DS_SEGMENT_DURATION_MU,
    DS_SEGMENT_PHASE_TURNS,
    DS_SHOTS,
    DS_SPIN_PHASE_TURNS,
    DS_TONE_AMPLITUDE,
    DS_TONE_OFFSET_MHZ,
    MAX_DDS_PROFILES,
)

pytestmark = pytest.mark.daxsim

CARRIER_MHZ = 200.0
SPEC = MSGateSpec(mode_khz=1000.0, detuning_khz=5.0, loops=1, eta=0.1)


@pytest.fixture(autouse=True)
def require_dax_sim():
    try:
        harness.require_dax_sim()
    except harness.DaxSimUnavailable as exc:
        pytest.skip(str(exc))


def publish(env, spec: MSGateSpec, *, shots: int = 1) -> None:
    """把一份設計寫進 dataset。這就是 master 提交時會做的事。"""
    env.set_dataset(DS_N_SEGMENTS, len(spec.segments), broadcast=True)
    env.set_dataset(DS_SEGMENT_DURATION_MU,
                    [round(s.duration_us * 1000.0) for s in spec.segments], broadcast=True)
    env.set_dataset(DS_SEGMENT_PHASE_TURNS,
                    [s.phase_turns for s in spec.segments], broadcast=True)
    env.set_dataset(DS_CARRIER_MHZ, CARRIER_MHZ, broadcast=True)
    env.set_dataset(DS_TONE_OFFSET_MHZ, spec.tone_offset_khz / 1000.0, broadcast=True)
    env.set_dataset(DS_TONE_AMPLITUDE, 0.4, broadcast=True)
    env.set_dataset(DS_SPIN_PHASE_TURNS, spec.spin_phase_turns, broadcast=True)
    env.set_dataset(DS_SHOTS, shots, broadcast=True)


def run_gate(spec: MSGateSpec, *, shots: int = 1):
    from tisl.kernels.harness import sim_env
    from tisl.kernels.ms_gate_raman import RamanMSGate

    with sim_env(RamanMSGate) as env:
        publish(env, spec, shots=shots)
        env.prepare()
        env.run()
        return {
            "span_mu": int(env.get_dataset(DS_GATE_SPAN_MU)),
            "profile_order": list(env.get_dataset(DS_PROFILE_ORDER)),
        }


# --- 執行 --------------------------------------------------------------------

def test_a_plain_gate_runs_and_takes_the_designed_time():
    spec = plain(SPEC)
    result = run_gate(spec)
    assert result["span_mu"] == pytest.approx(round(spec.gate_us * 1000.0), abs=2)


def test_a_segmented_gate_takes_the_same_total_time_as_the_plain_one():
    """分段不改變閘長——它重新分配的是相位，不是時間。"""
    segmented = optimise_phases(SPEC, 4)
    assert run_gate(segmented)["span_mu"] == pytest.approx(
        run_gate(plain(SPEC))["span_mu"], abs=4
    )


def test_every_segment_selects_its_own_dds_profile():
    """段長對得上**不代表**相位換過。這條測試看的是 profile 真的被切了。"""
    segmented = optimise_phases(SPEC, 4)
    assert run_gate(segmented)["profile_order"] == [0, 1, 2, 3]


def test_a_plain_gate_uses_exactly_one_profile():
    assert run_gate(plain(SPEC))["profile_order"] == [0]


@pytest.mark.parametrize("n_segments", [2, 4, MAX_DDS_PROFILES])
def test_every_supported_segment_count_runs(n_segments):
    spec = optimise_phases(SPEC, n_segments)
    assert run_gate(spec)["profile_order"] == list(range(n_segments))


# --- fail-closed --------------------------------------------------------------

def test_more_segments_than_profiles_is_refused_not_truncated():
    """AD9910 只有 8 組 profile。第 9 段不是「多一段」，是另一種硬體用法。"""
    from tisl.contracts.schedule import ScheduleError  # noqa: F401  (keeps import symmetry)
    from tisl.kernels.harness import sim_env
    from tisl.kernels.ms_gate_raman import RamanMSGate

    too_many = SPEC.with_segments(tuple(
        type(plain(SPEC).segments[0])(duration_us=1.0, phase_turns=0.0)
        for _ in range(MAX_DDS_PROFILES + 1)
    ))
    with sim_env(RamanMSGate) as env:
        publish(env, too_many)
        with pytest.raises(ValueError, match="RAM mode"):
            env.prepare()


def test_an_unpublished_design_is_refused():
    from tisl.kernels.harness import sim_env
    from tisl.kernels.ms_gate_raman import RamanMSGate

    with sim_env(RamanMSGate) as env:
        env.set_dataset(DS_N_SEGMENTS, 0, broadcast=True)
        with pytest.raises(ValueError, match="no MS gate design was published"):
            env.prepare()


def test_mismatched_segment_arrays_are_refused():
    """平行陣列漂移是這個資料形狀換來的失敗模式；檢查不是可選的。"""
    from tisl.kernels.harness import sim_env
    from tisl.kernels.ms_gate_raman import RamanMSGate

    spec = optimise_phases(SPEC, 4)
    with sim_env(RamanMSGate) as env:
        publish(env, spec)
        env.set_dataset(DS_SEGMENT_PHASE_TURNS, [0.0, 0.1], broadcast=True)
        with pytest.raises(ValueError, match="disagree on length"):
            env.prepare()


# --- 設計與執行的分工 ---------------------------------------------------------

def test_the_design_is_validated_on_the_host_before_anything_is_published():
    """kernel 不驗證設計。閉合誤差在 host 端算，擋在前面。"""
    report = require_valid(optimise_phases(SPEC, 4))
    assert report.ok
    assert report.closure_error < 0.02
