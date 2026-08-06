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
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from ..contracts import LifecycleEvent, LivePoint, RunId

#: 執行端已經回報終態、但遲遲沒有走到收尾時，等多久就強制收尾（秒）。
DEFAULT_COMMIT_TIMEOUT_S = 120.0

#: 每個執行保留多少事件供晚加入的訂閱者補看。
REPLAY_BUFFER = 500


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

    def snapshot(self) -> dict[str, Any]:
        return {
            "type": "snapshot",
            "run_id": str(self.run_id),
            "points": [p.to_event() for p in self.points],
            "committed": self.committed,
            "state_rev": self.last_state_rev,
        }


class Subscriber:
    """一個訂閱者。``run_id`` 為 None 表示 follow-mode（追隨目前活躍執行）。"""

    __slots__ = ("run_id", "_queue", "_closed")

    def __init__(self, run_id: RunId | None) -> None:
        self.run_id = run_id
        self._queue: deque[dict[str, Any]] = deque()
        self._closed = False

    def push(self, event: dict[str, Any]) -> None:
        if not self._closed:
            self._queue.append(event)

    def drain(self) -> list[dict[str, Any]]:
        out = list(self._queue)
        self._queue.clear()
        return out

    def close(self) -> None:
        self._closed = True

    @property
    def closed(self) -> bool:
        return self._closed


class StreamBroker:
    """把執行端的事件扇出給訂閱者，並負責身分歸屬與收尾判定。

    ``clock`` 可注入，測試不需要真的等 120 秒。
    """

    def __init__(self, *, clock: Callable[[], float], commit_timeout_s: float = DEFAULT_COMMIT_TIMEOUT_S) -> None:
        self._clock = clock
        self._commit_timeout_s = commit_timeout_s
        self._runs: dict[str, RunView] = {}
        self._order: list[str] = []
        self._current: RunId | None = None
        self._subscribers: list[Subscriber] = []
        self._seq = itertools.count(1)

    # ------------------------------------------------------------------ 查詢

    @property
    def current_run(self) -> RunId | None:
        return self._current

    def view(self, run_id: RunId | str) -> RunView | None:
        return self._runs.get(str(run_id))

    def known_runs(self) -> list[str]:
        return list(self._order)

    # ------------------------------------------------------------ 訂閱與扇出

    def subscribe(self, run_id: RunId | None = None) -> Subscriber:
        sub = Subscriber(run_id)
        self._subscribers.append(sub)
        target = run_id or self._current
        if target is not None:
            view = self._runs.get(str(target))
            if view is not None:
                sub.push(view.snapshot())
                for event in view.events:
                    sub.push(event)
        return sub

    def unsubscribe(self, sub: Subscriber) -> None:
        sub.close()
        if sub in self._subscribers:
            self._subscribers.remove(sub)

    def _fanout(self, run_id: RunId, event: dict[str, Any]) -> None:
        event = dict(event, seq=next(self._seq))
        view = self._runs[str(run_id)]
        view.events.append(event)
        for sub in list(self._subscribers):
            if sub.closed:
                self._subscribers.remove(sub)
                continue
            if sub.run_id is None:
                # follow-mode：只跟目前活躍的執行。
                if self._current is not None and str(self._current) == str(run_id):
                    sub.push(event)
            elif str(sub.run_id) == str(run_id):
                sub.push(event)

    # ------------------------------------------------------------------ 輸入

    def _ensure(self, run_id: RunId) -> RunView:
        key = str(run_id)
        if key not in self._runs:
            self._runs[key] = RunView(run_id=run_id)
            self._order.append(key)
        return self._runs[key]

    def begin(self, run_id: RunId) -> None:
        """宣告一次新執行成為目前活躍的執行。

        順序很重要：先建立這個執行的狀態容器，**再**把它設為 current。
        反過來的話，follow-mode 的訂閱者會在容器還不存在時收到指向它的事件。
        """
        self._ensure(run_id)
        self._current = run_id

    def observe_point(self, point: LivePoint) -> bool:
        """收下一個資料點。回傳是否被接受。

        被拒絕的兩種情況都會計數，因為「多少資料被丟掉」本身是可觀測性的一部分。
        """
        view = self._ensure(point.run_id)
        if view.committed:
            view.rejected_after_commit += 1
            return False
        if self._current is not None and str(self._current) != str(point.run_id):
            # 這個點屬於一個已經不是「目前」的執行。它不會污染目前的執行，
            # 但也不該被當成新資料廣播出去。
            view.rejected_stale += 1
            return False
        view.points.append(point)
        self._fanout(point.run_id, point.to_event())
        return True

    def observe_lifecycle(self, event: LifecycleEvent) -> bool:
        view = self._ensure(event.run_id)
        if view.committed:
            view.rejected_after_commit += 1
            return False
        if event.state_rev <= view.last_state_rev:
            # 重送或亂序。state_rev 單調，所以這是可以偵測的。
            view.rejected_stale += 1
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
        now = self._clock()
        forced: list[str] = []
        for view in self._runs.values():
            if view.committed or view.terminal_seen_at is None:
                continue
            if now - view.terminal_seen_at >= self._commit_timeout_s:
                self._commit(view, reason="timeout_fallback")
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
                "points": len(view.points),
                "rejected_stale": view.rejected_stale,
                "rejected_after_commit": view.rejected_after_commit,
            },
        )
        if self._current is not None and str(self._current) == str(view.run_id):
            self._current = None

    # ---------------------------------------------------------------- 統計

    def stats(self) -> dict[str, Any]:
        return {
            "runs": len(self._runs),
            "current": str(self._current) if self._current else None,
            "subscribers": len(self._subscribers),
            "rejected_stale": sum(v.rejected_stale for v in self._runs.values()),
            "rejected_after_commit": sum(v.rejected_after_commit for v in self._runs.values()),
        }

    def iter_events(self, run_id: RunId | str) -> Iterator[dict[str, Any]]:
        view = self._runs.get(str(run_id))
        if view is None:
            return iter(())
        return iter(list(view.events))
