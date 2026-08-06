"""Demo 1 的核心：live point 的身分歸屬與 stale 拒絕。

四種 failure injection 各有一個測試。它們對應 demos.yaml 裡 D1 的
``failure_injection`` 條目——**規格與測試是同一組事實的兩種寫法**。
"""

from tisl.contracts import LifecycleEvent, LivePoint, Outcome, Phase, RunId
from tisl.core import StreamBroker


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


RUN_A = RunId("20260806-100000-run-aaaa")
RUN_B = RunId("20260806-100500-run-bbbb")


def _point(run_id: RunId, index: int) -> LivePoint:
    return LivePoint(run_id=run_id, index=index, x=float(index), y=0.5, shots=10, counts=(5, 5))


def _finalize(run_id: RunId, rev: int) -> LifecycleEvent:
    return LifecycleEvent(run_id=run_id, phase=Phase.FINALIZED, outcome=Outcome.COMPLETED, state_rev=rev)


def _terminal_outcome(run_id: RunId, rev: int) -> LifecycleEvent:
    """執行端已知結果、但還沒收尾。"""
    return LifecycleEvent(run_id=run_id, phase=Phase.RUNNING, outcome=Outcome.FAILED, state_rev=rev)


def test_points_are_bound_to_their_own_run():
    broker = StreamBroker(clock=FakeClock())
    broker.begin(RUN_A)
    assert broker.observe_point(_point(RUN_A, 0)) is True
    assert len(broker.view(RUN_A).points) == 1


# --- failure injection: stale_point -----------------------------------------

def test_stale_point_from_previous_run_is_rejected():
    """注入一個帶舊 run_id 的點事件 → 拒絕、計數、不污染目前執行。"""
    broker = StreamBroker(clock=FakeClock())
    broker.begin(RUN_A)
    broker.observe_point(_point(RUN_A, 0))
    broker.observe_lifecycle(_finalize(RUN_A, 1))

    broker.begin(RUN_B)
    accepted = broker.observe_point(_point(RUN_A, 1))  # 遲到的舊資料

    assert accepted is False
    assert len(broker.view(RUN_B).points) == 0, "舊執行的資料不得進入新執行"
    assert broker.view(RUN_A).rejected_after_commit == 1
    assert broker.stats()["rejected_after_commit"] == 1


def test_points_for_a_non_current_run_are_rejected_even_before_commit():
    broker = StreamBroker(clock=FakeClock())
    broker.begin(RUN_A)
    broker.begin(RUN_B)
    assert broker.observe_point(_point(RUN_A, 0)) is False
    assert broker.view(RUN_A).rejected_stale == 1


# --- failure injection: rid_reuse -------------------------------------------

def test_out_of_order_lifecycle_events_are_rejected():
    """state_rev 單調，所以重送與亂序是**可以偵測**的，不需要靠猜。"""
    broker = StreamBroker(clock=FakeClock())
    broker.begin(RUN_A)
    assert broker.observe_lifecycle(
        LifecycleEvent(RUN_A, Phase.RUNNING, Outcome.PENDING, state_rev=5)
    ) is True
    assert broker.observe_lifecycle(
        LifecycleEvent(RUN_A, Phase.RUNNING, Outcome.PENDING, state_rev=3)
    ) is False
    assert broker.view(RUN_A).rejected_stale == 1


def test_events_after_commit_never_reopen_a_run():
    broker = StreamBroker(clock=FakeClock())
    broker.begin(RUN_A)
    broker.observe_lifecycle(_finalize(RUN_A, 1))
    assert broker.view(RUN_A).committed is True
    assert broker.observe_lifecycle(
        LifecycleEvent(RUN_A, Phase.RUNNING, Outcome.PENDING, state_rev=99)
    ) is False
    assert broker.view(RUN_A).committed is True


# --- failure injection: hard_kill -------------------------------------------

def test_timeout_fallback_commits_when_the_worker_never_finalizes():
    """硬殺情境：執行端回報了終態卻永遠不收尾。

    沒有這條路徑，前端會永遠停在「執行中」。
    """
    clock = FakeClock()
    broker = StreamBroker(clock=clock, commit_timeout_s=120.0)
    broker.begin(RUN_A)
    broker.observe_point(_point(RUN_A, 0))
    broker.observe_lifecycle(_terminal_outcome(RUN_A, 1))

    clock.advance(119.0)
    assert broker.tick() == [], "還沒到逾時就收尾，等於放棄等待真正的收尾事件"
    assert broker.view(RUN_A).committed is False

    clock.advance(2.0)
    assert broker.tick() == [str(RUN_A)]
    assert broker.view(RUN_A).committed is True


def test_timeout_is_only_armed_after_a_terminal_outcome():
    """還在正常執行的 run 不該因為跑得久就被強制收尾。"""
    clock = FakeClock()
    broker = StreamBroker(clock=clock, commit_timeout_s=1.0)
    broker.begin(RUN_A)
    broker.observe_lifecycle(LifecycleEvent(RUN_A, Phase.RUNNING, Outcome.PENDING, state_rev=1))
    clock.advance(1000.0)
    assert broker.tick() == []
    assert broker.view(RUN_A).committed is False


# --- 訂閱與扇出 --------------------------------------------------------------

def test_follow_mode_switches_to_the_new_run():
    broker = StreamBroker(clock=FakeClock())
    sub = broker.subscribe(None)
    broker.begin(RUN_A)
    broker.observe_point(_point(RUN_A, 0))
    broker.observe_lifecycle(_finalize(RUN_A, 1))
    broker.begin(RUN_B)
    broker.observe_point(_point(RUN_B, 0))

    run_ids = {e["run_id"] for e in sub.drain() if e["type"] == "point"}
    assert run_ids == {str(RUN_A), str(RUN_B)}


def test_late_subscriber_gets_a_snapshot_then_replay():
    broker = StreamBroker(clock=FakeClock())
    broker.begin(RUN_A)
    for i in range(3):
        broker.observe_point(_point(RUN_A, i))

    sub = broker.subscribe(RUN_A)
    events = sub.drain()
    assert events[0]["type"] == "snapshot"
    assert len(events[0]["points"]) == 3
    assert sum(1 for e in events if e["type"] == "point") == 3


def test_run_scoped_subscriber_does_not_see_other_runs():
    broker = StreamBroker(clock=FakeClock())
    broker.begin(RUN_A)
    sub = broker.subscribe(RUN_A)
    sub.drain()
    broker.observe_lifecycle(_finalize(RUN_A, 1))
    broker.begin(RUN_B)
    broker.observe_point(_point(RUN_B, 0))
    assert all(e["run_id"] == str(RUN_A) for e in sub.drain())


def test_terminal_event_reports_how_much_was_rejected():
    """被丟掉多少資料本身就是可觀測性的一部分。"""
    broker = StreamBroker(clock=FakeClock())
    broker.begin(RUN_A)
    sub = broker.subscribe(RUN_A)
    broker.observe_point(_point(RUN_A, 0))
    broker.begin(RUN_B)
    broker.observe_point(_point(RUN_A, 1))  # 被拒
    broker.observe_lifecycle(_finalize(RUN_A, 1))

    terminal = [e for e in sub.drain() if e["type"] == "terminal"]
    assert terminal and terminal[0]["rejected_stale"] == 1
