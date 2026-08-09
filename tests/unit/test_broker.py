"""Demo 1 的核心：live point 的身分歸屬與 stale 拒絕。

四種 failure injection 各有一個測試。它們對應 demos.yaml 裡 D1 的
``failure_injection`` 條目——**規格與測試是同一組事實的兩種寫法**。
"""

import threading

import pytest

from tisl.contracts import (
    LifecycleEvent, LivePoint, Outcome, Phase, RunConfig, RunId, ScanAxis,
)
from tisl.core import (
    BrokerCapacityReservation,
    StreamBroker,
    StreamCapacityLimits,
)
from tisl.observability import ObservationContext
from tisl.service import RunManager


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


def test_broker_reservation_must_be_owned_pending_and_single_use() -> None:
    limits = StreamCapacityLimits(max_run_views=1)
    broker = StreamBroker(clock=FakeClock(), capacity=limits)
    broker.begin(RUN_A)

    forged = BrokerCapacityReservation()
    with pytest.raises(RuntimeError, match="forged, foreign, or already used"):
        broker.begin(RUN_B, reservation=forged)
    assert broker.stats()["runs"] == 1
    assert broker.stats()["pending_run_views"] == 0

    owner = StreamBroker(clock=FakeClock(), capacity=limits)
    foreign = owner.reserve_run_view()
    with pytest.raises(RuntimeError, match="forged, foreign, or already used"):
        broker.begin(RUN_B, reservation=foreign)
    owner.release_run_view(foreign)

    reusable = StreamBroker(
        clock=FakeClock(),
        capacity=StreamCapacityLimits(max_run_views=2),
    )
    token = reusable.reserve_run_view()
    reusable.begin(RUN_A, reservation=token)
    with pytest.raises(RuntimeError, match="forged, foreign, or already used"):
        reusable.begin(RUN_B, reservation=token)
    assert reusable.stats()["runs"] == 1
    assert reusable.stats()["pending_run_views"] == 0


def test_reserved_begin_collision_preserves_empty_follow_current() -> None:
    broker = StreamBroker(
        clock=FakeClock(),
        capacity=StreamCapacityLimits(max_run_views=2),
    )
    broker.begin(RUN_A)
    broker.observe_lifecycle(_finalize(RUN_A, 1))
    retained = broker.view(RUN_A)
    assert broker.current_run is None
    collided_context = ObservationContext(
        request_id="1" * 16,
        trace_id="2" * 32,
        span_id="3" * 16,
        run_id=str(RUN_A),
    )

    reservation = broker.reserve_run_view()
    token = broker.begin(
        RUN_A,
        context=collided_context,
        reservation=reservation,
    )

    assert token.created is False
    assert reservation.state == "consumed"
    assert broker.current_run is None
    assert broker.view(RUN_A) is retained
    assert retained is not None and retained.observation_context is None
    assert broker.stats()["pending_run_views"] == 0


def test_reserved_begin_collision_preserves_another_follow_current() -> None:
    broker = StreamBroker(
        clock=FakeClock(),
        capacity=StreamCapacityLimits(max_run_views=3),
    )
    broker.begin(RUN_A)
    broker.observe_lifecycle(_finalize(RUN_A, 1))
    broker.begin(RUN_B)
    assert broker.current_run == RUN_B

    reservation = broker.reserve_run_view()
    token = broker.begin(RUN_A, reservation=reservation)

    assert token.created is False
    assert token.previous_current == RUN_B
    assert reservation.state == "consumed"
    assert broker.current_run == RUN_B
    assert broker.stats()["pending_run_views"] == 0


def test_live_point_event_carries_typed_per_qubit_marginals():
    point = LivePoint(
        run_id=RUN_A, index=3, x=1.25, y=0.7, shots=10, counts=(1, 2, 3, 4),
        readout_qubits=(0, 2), per_qubit_counts=((4, 6), (3, 7)),
    )
    event = point.to_event()
    assert event["counts"] == [1, 2, 3, 4]
    assert event["readout_qubits"] == [0, 2]
    assert event["per_qubit"] == [
        {"qubit": 0, "bright_count": 6, "probability": 0.6,
         "histogram": {"0": 4, "1": 6}},
        {"qubit": 2, "bright_count": 7, "probability": 0.7,
         "histogram": {"0": 3, "1": 7}},
    ]


def test_live_point_event_keeps_photon_histograms_distinct_from_outcomes():
    point = LivePoint(
        run_id=RUN_A, index=0, x=1.0, y=0.4, shots=5, counts=(3, 2),
        readout_qubits=(0,), per_qubit_counts=((3, 2),),
        per_qubit_photon_histograms=((1, 2, 0, 0, 0, 0, 1, 1),),
        photon_count_threshold=6,
    )

    event = point.to_event()
    assert event["photon_count_threshold"] == 6
    assert event["per_qubit"][0]["histogram"] == {"0": 3, "1": 2}
    assert event["per_qubit"][0]["photon_histogram"] == {
        "0": 1, "1": 2, "6": 1, "7": 1,
    }
    assert event["per_qubit"][0]["mean_count"] == pytest.approx(3.0)


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"readout_qubits": (0,)}, "provided together"),
        ({"readout_qubits": (0,), "per_qubit_counts": ((2, 7),)}, "marginal count sum"),
        ({"readout_qubits": (0, 0), "per_qubit_counts": ((5, 5), (5, 5))}, "unique"),
        ({"readout_qubits": (0, 1), "per_qubit_counts": ((5, 5), (5, 5))},
         "raw outcome bin count"),
    ],
)
def test_live_point_rejects_ambiguous_per_qubit_telemetry(kwargs, message):
    with pytest.raises(ValueError, match=message):
        LivePoint(run_id=RUN_A, index=0, x=0.0, y=0.5, shots=10, counts=(5, 5), **kwargs)


def test_live_point_rejects_non_basis_or_negative_raw_counts():
    with pytest.raises(ValueError, match=r"2\*\*n"):
        LivePoint(run_id=RUN_A, index=0, x=0.0, y=0.5, shots=10, counts=(2, 3, 5))
    with pytest.raises(ValueError, match="non-negative"):
        LivePoint(run_id=RUN_A, index=0, x=0.0, y=0.5, shots=10, counts=(-1, 11))


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"per_qubit_photon_histograms": ((5, 5),)}, "typed readout qubits"),
        ({"readout_qubits": (0,), "per_qubit_counts": ((5, 5),),
          "per_qubit_photon_histograms": ((4, 5),)}, "photon histogram sum"),
        ({"readout_qubits": (0,), "per_qubit_counts": ((5, 5),),
          "per_qubit_photon_histograms": ((5, 5),),
          "photon_count_threshold": 1.5}, "non-negative integer"),
    ],
)
def test_live_point_rejects_invalid_photon_telemetry(kwargs, message):
    with pytest.raises(ValueError, match=message):
        LivePoint(run_id=RUN_A, index=0, x=0.0, y=0.5, shots=10, **kwargs)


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


def test_points_for_a_non_current_uncommitted_run_are_accepted():
    broker = StreamBroker(clock=FakeClock())
    broker.begin(RUN_A)
    broker.begin(RUN_B)
    assert broker.observe_point(_point(RUN_A, 0)) is True
    assert broker.view(RUN_A).points == [_point(RUN_A, 0)]
    assert broker.view(RUN_A).rejected_stale == 0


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


def test_interleaved_runs_keep_explicit_subscriptions_separate_and_follow_current_only():
    broker = StreamBroker(clock=FakeClock())
    broker.begin(RUN_A)
    run_a = broker.subscribe(RUN_A)
    follow = broker.subscribe(None)
    run_a.drain()
    follow.drain()

    broker.begin(RUN_B)
    run_b = broker.subscribe(RUN_B)
    run_b.drain()

    assert broker.observe_point(_point(RUN_A, 0)) is True
    assert broker.observe_point(_point(RUN_B, 0)) is True
    assert broker.observe_point(_point(RUN_A, 1)) is True
    assert broker.observe_point(_point(RUN_B, 1)) is True

    assert [point.index for point in broker.view(RUN_A).points] == [0, 1]
    assert [point.index for point in broker.view(RUN_B).points] == [0, 1]
    assert [event["index"] for event in run_a.drain() if event["type"] == "point"] == [0, 1]
    assert [event["index"] for event in run_b.drain() if event["type"] == "point"] == [0, 1]

    follow_points = [event for event in follow.drain() if event["type"] == "point"]
    assert [event["run_id"] for event in follow_points] == [str(RUN_B), str(RUN_B)]
    assert [event["index"] for event in follow_points] == [0, 1]


def test_terminal_event_reports_how_much_was_rejected():
    """被丟掉多少資料本身就是可觀測性的一部分。"""
    broker = StreamBroker(clock=FakeClock())
    broker.begin(RUN_A)
    sub = broker.subscribe(RUN_A)
    broker.observe_point(_point(RUN_A, 0))
    broker.observe_lifecycle(
        LifecycleEvent(RUN_A, Phase.RUNNING, Outcome.PENDING, state_rev=2)
    )
    broker.observe_lifecycle(
        LifecycleEvent(RUN_A, Phase.RUNNING, Outcome.PENDING, state_rev=1)
    )  # 亂序，拒絕
    broker.observe_lifecycle(_finalize(RUN_A, 3))

    terminal = [e for e in sub.drain() if e["type"] == "terminal"]
    assert terminal and terminal[0]["rejected_stale"] == 1


def test_run_manager_publishes_terminal_only_after_result_is_queryable(monkeypatch):
    entered_evidence = threading.Event()
    release_evidence = threading.Event()
    original_sha256 = RunConfig.sha256

    def slow_sha256(config: RunConfig) -> str:
        entered_evidence.set()
        assert release_evidence.wait(timeout=2.0)
        return original_sha256(config)

    monkeypatch.setattr(RunConfig, "sha256", slow_sha256)
    manager = RunManager(source_commit="0" * 40)
    config = RunConfig(
        profile_id="p", adapter="sim",
        axes=(ScanAxis("raman", "time", 0.0, 4.0, 3),),
        shots=5, qubits=(0,), seed=1, analysis="rabi", label="terminal-order",
    )
    handle = manager.submit(config, now="20260806-100000")
    assert entered_evidence.wait(timeout=2.0)

    view = manager.broker.view(handle.run_id)
    assert view is not None
    assert handle.result is None
    assert handle.error is None
    assert view.committed is False

    release_evidence.set()
    assert handle.thread is not None
    handle.thread.join(timeout=2.0)
    assert not handle.thread.is_alive()
    assert handle.result is not None
    assert view.committed is True
