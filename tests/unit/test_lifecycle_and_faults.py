import pytest

from tisl.contracts import Outcome, Phase, RunId, TerminalState
from tisl.core import Fault, FaultKind, InvalidTransition, RetryPolicy, RunLifecycle, derive_public_status

RID = RunId("20260806-142211-demo-a1b2")


def test_state_rev_is_monotonic():
    events = []
    lc = RunLifecycle(RID, sink=events.append)
    lc.to(Phase.PREPARING)
    lc.to(Phase.PREPARED)
    revs = [e.state_rev for e in events]
    assert revs == sorted(revs) and len(set(revs)) == len(revs)


def test_illegal_transition_raises():
    lc = RunLifecycle(RID)
    with pytest.raises(InvalidTransition, match="cannot go"):
        lc.to(Phase.RUNNING)  # created -> running 是非法的，必須先 prepare


def test_finalized_has_no_outgoing_edges():
    lc = RunLifecycle(RID)
    lc.settle(TerminalState.COMPLETED)
    with pytest.raises(InvalidTransition):
        lc.to(Phase.RUNNING)


def test_settle_is_idempotent():
    events = []
    lc = RunLifecycle(RID, sink=events.append)
    lc.settle(TerminalState.FAILED)
    n = len(events)
    lc.settle(TerminalState.FAILED)
    assert len(events) == n, "重複收尾不該產生第二個終點事件"


def test_settle_works_from_any_phase():
    """這是 finally 區塊會走的路徑，所以它必須能從任何狀態出發。"""
    for phases in ([], [Phase.PREPARING], [Phase.PREPARING, Phase.PREPARED],
                   [Phase.PREPARING, Phase.PREPARED, Phase.RUNNING]):
        lc = RunLifecycle(RID)
        for p in phases:
            lc.to(p)
        lc.settle(TerminalState.INTERRUPTED)
        assert lc.is_finalized and lc.outcome is Outcome.INTERRUPTED


def test_public_status_is_derived_not_stored():
    lc = RunLifecycle(RID)
    lc.to(Phase.PREPARING)
    lc.to(Phase.PREPARED)
    lc.to(Phase.RUNNING)
    assert lc.public_status == "running"
    lc.settle(TerminalState.COMPLETED)
    assert lc.public_status == "success"
    assert derive_public_status(lc.phase, lc.outcome) == lc.public_status


@pytest.mark.parametrize(
    "kind,expected",
    [
        (FaultKind.NO_DATA, True),
        (FaultKind.INCOMPLETE_DATA, True),
        (FaultKind.INFRA, True),
        (FaultKind.TIMEOUT, True),
        (FaultKind.FIT_FAILED, False),
        (FaultKind.QUALITY_LOW, False),
        (FaultKind.STOPPED, False),
        (FaultKind.CONFIG, False),
        (FaultKind.ALL_DARK, False),
    ],
)
def test_retryability_is_a_property_of_the_fault_not_a_caller_choice(kind, expected):
    assert kind.retryable is expected


def test_fit_quality_failures_are_not_retryable():
    """重跑同一批資料不會讓爛擬合變好——重試只是在浪費儀器時間。"""
    assert FaultKind.QUALITY_LOW.retryable is False


def test_fault_requires_a_human_readable_message_and_action():
    with pytest.raises(ValueError, match="user-facing message"):
        Fault(kind=FaultKind.INFRA, user_message="  ", suggested_action="do something")
    with pytest.raises(ValueError, match="suggested action"):
        Fault(kind=FaultKind.INFRA, user_message="broke", suggested_action="")


def test_retry_is_bounded():
    policy = RetryPolicy(max_attempts=2)
    fault = Fault(kind=FaultKind.INFRA, user_message="flaky", suggested_action="retry")
    assert policy.should_retry(fault, attempt=1) is True
    assert policy.should_retry(fault, attempt=2) is False


def test_stopped_settles_to_interrupted_not_failed():
    assert FaultKind.STOPPED.terminal_hint == "interrupted"
    assert FaultKind.ALL_DARK.terminal_hint == "failed"


def test_a_fault_survives_being_raised_through_a_context_manager():
    """真的踩過的坑：``@dataclass(frozen=True)`` 的例外穿不過 ``with``。

    ``contextlib.__exit__`` 在 Python 層做 ``exc.__traceback__ = tb``，
    而 frozen 產生的 ``__setattr__`` 會把它擋下來——於是原本帶著分類與
    建議動作的 Fault 變成一個 ``FrozenInstanceError``。
    ``raise``/``except`` 走 C 層，所以這個 bug 不會在一般測試裡出現，
    要有一個真的用了 contextmanager 的呼叫端才看得到（``tisl.kernels.harness``）。
    """
    import contextlib

    @contextlib.contextmanager
    def scope():
        yield

    with pytest.raises(Fault) as excinfo, scope():
        raise Fault(
            kind=FaultKind.COMPILER_MISMATCH,
            user_message="the executing side disagreed with the plan",
            suggested_action="redeploy before running anything else",
        )
    assert excinfo.value.kind is FaultKind.COMPILER_MISMATCH
    assert excinfo.value.__traceback__ is not None
