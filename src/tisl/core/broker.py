"""Live point broker —— Demo 1 的核心。

**這個模組修的是一個具體的、真實發生過的問題。**

三個進程共享一塊全域資料看板：編排端、執行端、觀測端。看板沒有命名空間。
於是「這批資料點屬於哪次執行」變成一個時序問題：如果上一次執行還在收尾、
下一次已經開始寫入，資料就會歸錯人，而且**不會有任何錯誤訊息**。

這裡的處理分兩層：

1. **型別層**（在 :mod:`tisl.contracts.telemetry`）：``LivePoint.run_id`` 是必填欄位。
   一個不知道自己屬於誰的點無法被建構。這消滅了「隱式綁定」這整類問題。
2. **狀態層**（這裡）：即使每個點都帶身分，仍然要決定「已經收尾的執行又收到資料」
   該怎麼辦。答案是拒絕，並且記下來——靜默丟棄跟靜默接受一樣糟。

第 2 層還要處理一個現實：執行端可能被硬殺，永遠不會送出收尾訊號。
所以收尾有兩條路徑：正常的終點事件，以及**有界的逾時 fallback**。
沒有 fallback 的話，前端會永遠停在「執行中」。
"""

from __future__ import annotations

import itertools
import threading
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from ..contracts import LifecycleEvent, LivePoint, RunId
from ..observability import ObservationContext, ObservabilityHub

#: 執行端已經回報終態、但遲遲沒有走到收尾時，等多久就強制收尾（秒）。
DEFAULT_COMMIT_TIMEOUT_S = 120.0

#: 每個執行保留多少事件供晚加入的訂閱者補看。
REPLAY_BUFFER = 500

#: In-memory observation is a cache, not the scientific archive.  Every limit
#: is explicit and reported in health/observability status.
DEFAULT_MAX_RUN_VIEWS = 256
DEFAULT_MAX_POINTS_PER_RUN = 10_000
DEFAULT_SUBSCRIBER_QUEUE = 1_024
DEFAULT_MAX_SUBSCRIBERS = 32


class StreamCapacityError(RuntimeError):
    """No committed run can be evicted to admit another live run."""


@dataclass(frozen=True, slots=True)
class StreamCapacityLimits:
    max_run_views: int = DEFAULT_MAX_RUN_VIEWS
    max_points_per_run: int = DEFAULT_MAX_POINTS_PER_RUN
    subscriber_queue: int = DEFAULT_SUBSCRIBER_QUEUE
    max_subscribers: int = DEFAULT_MAX_SUBSCRIBERS
    replay_events_per_run: int = REPLAY_BUFFER

    def __post_init__(self) -> None:
        for name, value in (
            ("max_run_views", self.max_run_views),
            ("max_points_per_run", self.max_points_per_run),
            ("subscriber_queue", self.subscriber_queue),
            ("max_subscribers", self.max_subscribers),
            ("replay_events_per_run", self.replay_events_per_run),
        ):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")


@dataclass
class RunView:
    """單一執行在 broker 眼中的狀態。"""

    run_id: RunId
    points: list[LivePoint] = field(default_factory=list)
    events: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=REPLAY_BUFFER))
    committed: bool = False
    terminal_seen_at: float | None = None
    last_state_rev: int = 0
    rejected_stale: int = 0
    rejected_after_commit: int = 0
    total_points: int = 0
    dropped_points: int = 0
    observation_context: ObservationContext | None = None

    def snapshot(self) -> dict[str, Any]:
        return {
            "type": "snapshot",
            "run_id": str(self.run_id),
            "points": [p.to_event() for p in self.points],
            "total_points": self.total_points,
            "retained_points": len(self.points),
            "dropped_points": self.dropped_points,
            "points_truncated": self.dropped_points > 0,
            "committed": self.committed,
            "state_rev": self.last_state_rev,
        }


@dataclass(frozen=True, slots=True)
class BrokerBeginToken:
    """Rollback token for the no-event interval of ``StreamBroker.begin``."""

    run_id: RunId
    previous_current: RunId | None
    created: bool


@dataclass(slots=True)
class BrokerCapacityReservation:
    """Single-owner reservation for one future broker run view."""

    state: str = "pending"


class Subscriber:
    """一個訂閱者。``run_id`` 為 None 表示 follow-mode（追隨目前活躍執行）。"""

    __slots__ = (
        "run_id", "_queue", "_closed", "_capacity", "_pending_dropped",
        "_total_dropped", "_lock",
    )

    def __init__(self, run_id: RunId | None, *, capacity: int) -> None:
        self.run_id = run_id
        self._queue: deque[dict[str, Any]] = deque()
        self._closed = False
        self._capacity = capacity
        self._pending_dropped = 0
        self._total_dropped = 0
        self._lock = threading.Lock()

    def push(self, event: dict[str, Any]) -> int:
        """Queue one event and return how many old events were displaced."""

        with self._lock:
            if self._closed:
                return 0
            dropped = 0
            if len(self._queue) >= self._capacity:
                self._queue.popleft()
                self._pending_dropped += 1
                self._total_dropped += 1
                dropped = 1
            self._queue.append(event)
            return dropped

    def drain(self) -> list[dict[str, Any]]:
        with self._lock:
            out = list(self._queue)
            self._queue.clear()
            if self._pending_dropped:
                out.insert(0, {
                    "type": "gap",
                    "reason": "subscriber_queue_overflow",
                    "dropped_events": self._pending_dropped,
                    "resume_required": True,
                })
                self._pending_dropped = 0
            return out

    def close(self) -> None:
        with self._lock:
            self._closed = True

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def queue_depth(self) -> int:
        with self._lock:
            return len(self._queue)

    @property
    def total_dropped(self) -> int:
        with self._lock:
            return self._total_dropped

    @property
    def capacity(self) -> int:
        return self._capacity


class StreamBroker:
    """把執行端的事件扇出給訂閱者，並負責身分歸屬與收尾判定。

    ``clock`` 可注入，測試不需要真的等 120 秒。
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float],
        commit_timeout_s: float = DEFAULT_COMMIT_TIMEOUT_S,
        capacity: StreamCapacityLimits = StreamCapacityLimits(),
        observability: ObservabilityHub | None = None,
    ) -> None:
        self._clock = clock
        self._commit_timeout_s = commit_timeout_s
        self._capacity = capacity
        self._observability = observability
        self._runs: dict[str, RunView] = {}
        self._order: list[str] = []
        # Identity membership, not a caller-controlled token field, is the
        # authority to consume one reserved view.  This makes forged, foreign,
        # and reused reservation objects incapable of bypassing the hard cap.
        self._pending_run_view_reservations: dict[
            int, BrokerCapacityReservation
        ] = {}
        self._current: RunId | None = None
        self._subscribers: list[Subscriber] = []
        self._seq = itertools.count(1)
        self._evicted_runs = 0
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ 查詢

    @property
    def current_run(self) -> RunId | None:
        with self._lock:
            return self._current

    def bind_observability(self, observability: ObservabilityHub | None) -> None:
        """Attach the composition-owned hub without rebuilding broker state."""

        with self._lock:
            self._observability = observability
            self._refresh_metrics()

    def view(self, run_id: RunId | str) -> RunView | None:
        with self._lock:
            return self._runs.get(str(run_id))

    def known_runs(self) -> list[str]:
        with self._lock:
            return list(self._order)

    # ------------------------------------------------------------ 訂閱與扇出

    def subscribe(self, run_id: RunId | None = None) -> Subscriber:
        with self._lock:
            # Long-lived SSE requests consume one HTTP worker thread each.  The
            # broker is the shared admission point for HTTP and direct clients,
            # so reject before the handler sends a 200 response.
            self._subscribers[:] = [sub for sub in self._subscribers if not sub.closed]
            if len(self._subscribers) >= self._capacity.max_subscribers:
                if self._observability is not None:
                    self._observability.event(
                        "broker.subscriber_capacity",
                        component="broker",
                        operation="subscriber_admission",
                        outcome="capacity",
                        severity="error",
                        attributes={"max_subscribers": self._capacity.max_subscribers},
                    )
                raise StreamCapacityError(
                    "stream subscriber capacity is exhausted; retry after a stream closes"
                )
            sub = Subscriber(run_id, capacity=self._capacity.subscriber_queue)
            self._subscribers.append(sub)
            target = run_id or self._current
            if target is not None:
                view = self._runs.get(str(target))
                if view is not None:
                    sub.push(view.snapshot())
                    for event in view.events:
                        sub.push(event)
            self._refresh_metrics()
            return sub

    def unsubscribe(self, sub: Subscriber) -> None:
        with self._lock:
            sub.close()
            if sub in self._subscribers:
                self._subscribers.remove(sub)
            self._refresh_metrics()

    def _fanout(self, run_id: RunId, event: dict[str, Any]) -> None:
        event = dict(event, seq=next(self._seq))
        view = self._runs[str(run_id)]
        view.events.append(event)
        displaced = 0
        for sub in list(self._subscribers):
            if sub.closed:
                self._subscribers.remove(sub)
                continue
            if sub.run_id is None:
                # follow-mode：只跟目前活躍的執行。
                if self._current is not None and str(self._current) == str(run_id):
                    displaced += sub.push(event)
            elif str(sub.run_id) == str(run_id):
                displaced += sub.push(event)
        if displaced and self._observability is not None:
            self._observability.increment(
                "tisl_broker_dropped_events_total",
                float(displaced),
                labels={"reason": "subscriber_queue_overflow"},
            )
            self._observability.event(
                "broker.subscriber_overflow",
                component="broker",
                operation="subscriber_overflow",
                outcome="overflow",
                severity="warning",
                context=view.observation_context,
                attributes={"dropped_events": displaced},
            )
        self._refresh_metrics()

    # ------------------------------------------------------------------ 輸入

    def _ensure(
        self,
        run_id: RunId,
        *,
        context: ObservationContext | None = None,
    ) -> RunView:
        key = str(run_id)
        if key not in self._runs:
            self._evict_for_new_run()
            self._runs[key] = RunView(
                run_id=run_id,
                events=deque(maxlen=self._capacity.replay_events_per_run),
                observation_context=context,
            )
            self._order.append(key)
        elif context is not None and self._runs[key].observation_context is None:
            self._runs[key].observation_context = context
        return self._runs[key]

    def _evict_for_new_run(self) -> None:
        if (
            len(self._runs) + len(self._pending_run_view_reservations)
            < self._capacity.max_run_views
        ):
            return
        for key in tuple(self._order):
            view = self._runs[key]
            if view.committed and (
                self._current is None or str(self._current) != key
            ):
                self._order.remove(key)
                del self._runs[key]
                self._evicted_runs += 1
                if self._observability is not None:
                    self._observability.increment("tisl_broker_evicted_runs_total")
                    self._observability.event(
                        "broker.run_evicted",
                        component="broker",
                        operation="run_retention",
                        context=view.observation_context,
                        attributes={"retained_run_capacity": self._capacity.max_run_views},
                    )
                return
        if self._observability is not None:
            self._observability.event(
                "broker.run_capacity",
                component="broker",
                operation="run_capacity",
                outcome="capacity",
                severity="error",
                attributes={"retained_run_capacity": self._capacity.max_run_views},
            )
        raise StreamCapacityError(
            "stream broker run capacity is exhausted and no committed run can be evicted"
        )

    def reserve_run_view(self) -> BrokerCapacityReservation:
        """Reserve capacity before any run-start side effect occurs."""

        with self._lock:
            self._evict_for_new_run()
            reservation = BrokerCapacityReservation()
            self._pending_run_view_reservations[id(reservation)] = reservation
            self._refresh_metrics()
            return reservation

    def release_run_view(self, reservation: BrokerCapacityReservation) -> None:
        with self._lock:
            owned = self._pending_run_view_reservations.get(id(reservation))
            if owned is not reservation or reservation.state != "pending":
                raise RuntimeError(
                    "broker run-view reservation is forged, foreign, or already used"
                )
            del self._pending_run_view_reservations[id(reservation)]
            reservation.state = "released"
            self._refresh_metrics()

    def begin(
        self,
        run_id: RunId,
        *,
        context: ObservationContext | None = None,
        reservation: BrokerCapacityReservation | None = None,
    ) -> BrokerBeginToken:
        """宣告一次新執行，並讓 follow-mode 開始追隨它。

        順序很重要：先建立這個執行的狀態容器，**再**把它設為 current。
        反過來的話，follow-mode 的訂閱者會在容器還不存在時收到指向它的事件。

        ``current`` 只控制沒有指定 run id 的 follow-mode 顯示；它不是資料
        admission gate。每個點已由型別明確綁定 run id，所以先前開始、尚未
        committed 的 run 在另一個 run 開始後仍可並行送點。
        """
        with self._lock:
            key = str(run_id)
            previous_current = self._current
            created = key not in self._runs
            consumed_reservation = False
            try:
                if reservation is not None:
                    owned = self._pending_run_view_reservations.get(id(reservation))
                    if owned is not reservation or reservation.state != "pending":
                        raise RuntimeError(
                            "broker run-view reservation is forged, foreign, or already used"
                        )
                    del self._pending_run_view_reservations[id(reservation)]
                    reservation.state = "consumed"
                    consumed_reservation = True
                    if not created:
                        # A reserved begin is the broker half of a new-run
                        # admission, not an idempotent follow-mode switch.  If
                        # another owner won the identity race, consume the
                        # capacity token but leave the retained view, its
                        # observation context, and ``current`` untouched.
                        self._refresh_metrics()
                        return BrokerBeginToken(
                            run_id=run_id,
                            previous_current=previous_current,
                            created=False,
                        )
                self._ensure(run_id, context=context)
                self._current = run_id
                self._refresh_metrics()
            except BaseException:
                # ``begin`` is the broker-side half of run admission.  Keep it
                # rollback-safe even when capacity or injected telemetry fails
                # after a view was created.
                if created:
                    self._runs.pop(key, None)
                    if key in self._order:
                        self._order.remove(key)
                if consumed_reservation:
                    assert reservation is not None
                    reservation.state = "pending"
                    self._pending_run_view_reservations[id(reservation)] = reservation
                self._current = previous_current
                raise
            return BrokerBeginToken(
                run_id=run_id,
                previous_current=previous_current,
                created=created,
            )

    def rollback_begin(self, token: BrokerBeginToken) -> bool:
        """Remove a newly begun view before any point or lifecycle is emitted.

        RunManager uses this when durable intent admission fails.  Once data
        exists, rollback would erase evidence and is therefore refused.
        """

        with self._lock:
            key = str(token.run_id)
            view = self._runs.get(key)
            if not token.created or view is None:
                return False
            if (
                view.points
                or view.events
                or view.committed
                or view.last_state_rev != 0
                or view.total_points != 0
            ):
                raise RuntimeError("cannot roll back a broker run after evidence exists")
            del self._runs[key]
            if key in self._order:
                self._order.remove(key)
            if self._current is not None and str(self._current) == key:
                prior = token.previous_current
                self._current = (
                    prior
                    if prior is not None and str(prior) in self._runs
                    else None
                )
            self._refresh_metrics()
            return True

    def observe_point(self, point: LivePoint) -> bool:
        """收下一個資料點。回傳是否被接受。

        被拒絕的兩種情況都會計數，因為「多少資料被丟掉」本身是可觀測性的一部分。
        """
        with self._lock:
            view = self._ensure(point.run_id)
            if view.committed:
                view.rejected_after_commit += 1
                self._observe_rejection(point.run_id, "after_commit")
                return False
            view.total_points += 1
            view.points.append(point)
            if len(view.points) > self._capacity.max_points_per_run:
                overflow = len(view.points) - self._capacity.max_points_per_run
                del view.points[:overflow]
                view.dropped_points += overflow
            self._fanout(point.run_id, point.to_event())
            self._refresh_metrics()
            return True

    def observe_lifecycle(self, event: LifecycleEvent) -> bool:
        with self._lock:
            view = self._ensure(event.run_id)
            if view.committed:
                view.rejected_after_commit += 1
                self._observe_rejection(event.run_id, "after_commit")
                return False
            if event.state_rev <= view.last_state_rev:
                # 重送或亂序。state_rev 單調，所以這是可以偵測的。
                view.rejected_stale += 1
                self._observe_rejection(event.run_id, "stale_revision")
                return False
            view.last_state_rev = event.state_rev
            self._fanout(event.run_id, event.to_event())
            if event.is_terminal:
                self._commit(view, reason="finalized")
            elif event.outcome.value in {"completed", "interrupted", "failed"}:
                # 執行端已經知道結果，但還沒收尾（可能正在寫 partial 資料）。
                # 從這一刻開始計時：如果它永遠不收尾，我們自己收。
                if view.terminal_seen_at is None:
                    view.terminal_seen_at = self._clock()
            return True

    def tick(self) -> list[str]:
        """檢查逾時。回傳這次被強制收尾的執行。

        由呼叫端週期性驅動（服務層、或測試直接呼叫）。broker 自己不起執行緒——
        一個會自己長出背景執行緒的元件，在測試裡是災難。
        """
        with self._lock:
            now = self._clock()
            forced: list[str] = []
            for view in self._runs.values():
                if view.committed or view.terminal_seen_at is None:
                    continue
                if now - view.terminal_seen_at >= self._commit_timeout_s:
                    self._commit(view, reason="timeout_fallback")
                    if self._observability is not None:
                        self._observability.event(
                            "run.lifecycle.timeout",
                            component="run",
                            operation="lifecycle.timeout",
                            outcome="degraded",
                            severity="error",
                            context=(
                                view.observation_context
                                or self._observability.root_context().bind_run(
                                    str(view.run_id)
                                )
                            ),
                        )
                    forced.append(str(view.run_id))
            return forced

    def _commit(self, view: RunView, *, reason: str) -> None:
        if view.committed:
            return
        view.committed = True
        self._fanout(
            view.run_id,
            {
                "type": "terminal",
                "run_id": str(view.run_id),
                "reason": reason,
                "points": view.total_points,
                "retained_points": len(view.points),
                "dropped_points": view.dropped_points,
                "rejected_stale": view.rejected_stale,
                "rejected_after_commit": view.rejected_after_commit,
            },
        )
        if self._current is not None and str(self._current) == str(view.run_id):
            self._current = None
        self._refresh_metrics()

    def _observe_rejection(self, run_id: RunId, reason: str) -> None:
        if self._observability is not None:
            view = self._runs.get(str(run_id))
            context = (
                view.observation_context
                if view is not None and view.observation_context is not None
                else self._observability.root_context().bind_run(str(run_id))
            )
            self._observability.event(
                "telemetry.rejected",
                component="telemetry",
                operation="broker_admission",
                outcome="rejected",
                severity="warning",
                context=context,
                attributes={"reason": reason},
            )

    def _refresh_metrics(self) -> None:
        if self._observability is None:
            return
        self._observability.set_gauge(
            "tisl_broker_subscribers", float(len(self._subscribers)),
        )
        self._observability.set_gauge(
            "tisl_broker_queue_depth",
            float(sum(sub.queue_depth for sub in self._subscribers)),
        )
        self._observability.set_gauge(
            "tisl_broker_retained_runs", float(len(self._runs)),
        )
        self._observability.set_gauge(
            "tisl_broker_retained_points",
            float(sum(len(view.points) for view in self._runs.values())),
        )

    # ---------------------------------------------------------------- 統計

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "runs": len(self._runs),
                "pending_run_views": len(self._pending_run_view_reservations),
                "current": str(self._current) if self._current else None,
                "subscribers": len(self._subscribers),
                "rejected_stale": sum(v.rejected_stale for v in self._runs.values()),
                "rejected_after_commit": sum(
                    v.rejected_after_commit for v in self._runs.values()
                ),
                "retained_points": sum(len(v.points) for v in self._runs.values()),
                "total_points": sum(v.total_points for v in self._runs.values()),
                "dropped_points": sum(v.dropped_points for v in self._runs.values()),
                "subscriber_queue_depth": sum(
                    s.queue_depth for s in self._subscribers
                ),
                "subscriber_dropped_events": sum(
                    s.total_dropped for s in self._subscribers
                ),
                "evicted_runs": self._evicted_runs,
                "capacity": {
                    "max_run_views": self._capacity.max_run_views,
                    "max_points_per_run": self._capacity.max_points_per_run,
                    "subscriber_queue": self._capacity.subscriber_queue,
                    "max_subscribers": self._capacity.max_subscribers,
                    "replay_events_per_run": self._capacity.replay_events_per_run,
                },
            }

    def iter_events(self, run_id: RunId | str) -> Iterator[dict[str, Any]]:
        with self._lock:
            view = self._runs.get(str(run_id))
            if view is None:
                return iter(())
            return iter(list(view.events))
