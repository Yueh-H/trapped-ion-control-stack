"""Demo 8：九種故障，每一種都必須有偵測點、分類、terminal state、可讀訊息。

**只展示 happy path 等於沒展示可靠性。**
"""

import pytest

from tisl import registry
from tisl.adapters.fake_hardware import FAILURE_CATALOG, FakeHardwareAdapter, fault_for
from tisl.analysis import get as get_fitter
from tisl.contracts import RunConfig, ScanAxis, TerminalState
from tisl.core import Pipeline, RetryPolicy


def cfg() -> RunConfig:
    return RunConfig(profile_id="p", adapter="fake_hardware",
                     axes=(ScanAxis("raman", "time", 0.0, 12.0, 10),),
                     shots=20, seed=1, analysis="rabi", label="faultlab")


@pytest.mark.parametrize("failure", FAILURE_CATALOG)
def test_every_failure_has_a_complete_description(failure):
    fault = fault_for(failure)
    assert fault.user_message.strip(), "操作員看到 traceback 只能找開發者"
    assert fault.suggested_action.strip()
    assert fault.kind.terminal_hint in {"failed", "interrupted"}
    assert isinstance(fault.retryable, bool)


@pytest.mark.parametrize("failure", FAILURE_CATALOG)
def test_every_failure_converges_to_a_terminal_state(failure):
    """沒有任何一種故障可以讓執行停在不明狀態。"""
    events = []
    p = Pipeline(
        FakeHardwareAdapter(inject=failure), now=lambda: "20260806-000000",
        analyzer=get_fitter("rabi"), analysis_version="1.0.0", source_commit="0" * 40,
        on_event=events.append, retry=RetryPolicy(max_attempts=2),
    )
    result = p.run(cfg())
    assert result.terminal_state in {TerminalState.FAILED, TerminalState.INTERRUPTED}
    assert events[-1].is_terminal
    assert result.evidence.does_not_prove


@pytest.mark.parametrize("failure", FAILURE_CATALOG)
def test_no_failure_produces_an_accepted_result(failure):
    """故障不得靜默降級成「成功但資料怪怪的」。"""
    p = Pipeline(
        FakeHardwareAdapter(inject=failure), now=lambda: "20260806-000000",
        analyzer=get_fitter("rabi"), analysis_version="1.0.0", source_commit="0" * 40,
        retry=RetryPolicy(max_attempts=1),
    )
    result = p.run(cfg())
    assert result.evidence.acceptance is not None
    assert result.evidence.acceptance.accepted is False
    assert result.evidence.acceptance.reasons


def test_retryable_and_non_retryable_are_actually_different():
    assert fault_for("timeout").retryable is True
    assert fault_for("all_dark_counts").retryable is False
    assert fault_for("invalid_mapping").retryable is False


def test_catalogue_matches_the_demo_spec():
    """規格與實作是同一組事實的兩種寫法；它們必須一致。"""
    assert len(FAILURE_CATALOG) == 9
    assert len(set(FAILURE_CATALOG)) == 9


def test_all_dark_still_emits_the_point_before_failing():
    """全暗不是「執行失敗」，是「執行成功但資料不可用」——處理方式不同。"""
    points = []
    p = Pipeline(
        FakeHardwareAdapter(inject="all_dark_counts", fail_at_point=2),
        now=lambda: "20260806-000000", analyzer=get_fitter("rabi"),
        analysis_version="1.0.0", source_commit="0" * 40,
        on_point=points.append, retry=RetryPolicy(max_attempts=1),
    )
    p.run(cfg())
    assert points, "全暗的那個點本身是證據，不該被丟掉"
    assert points[-1].counts == (20, 0)


def test_fake_hardware_can_never_claim_electrical_verification():
    """它是假硬體，不是硬體。這個限制由型別強制。"""
    cap = registry.all_descriptors()["fake_hardware"].capability
    assert cap.max_claim_level.value == "integration_tested"
    assert cap.synthetic is True
