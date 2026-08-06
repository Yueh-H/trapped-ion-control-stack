"""執行生命週期狀態機。

設計要點：**單一寫入源、多視圖派生**。

``phase`` 與 ``outcome`` 是兩個正交的軸，加上一個單調遞增的 ``state_rev``。
對外那個「執行狀態」字串是從這三者**推導**出來的視圖，不是獨立寫入的欄位。

為什麼要這樣：如果狀態字串是獨立寫入的，它就會跟 phase/outcome 不同步，
而且不同步的時候沒有任何機制會發現。推導出來的視圖不可能不同步。
"""

from __future__ import annotations

from collections.abc import Callable

from ..contracts import LifecycleEvent, Outcome, Phase, RunId, TerminalState


class InvalidTransition(RuntimeError):
    """非法的狀態轉移。這是程式錯誤，不是使用者錯誤——不要吞掉它。"""


#: 合法的 phase 轉移。``FINALIZED`` 沒有出邊：終點就是終點。
VALID_TRANSITIONS: dict[Phase, frozenset[Phase]] = {
    Phase.CREATED: frozenset({Phase.PREPARING, Phase.FINALIZING}),
    Phase.PREPARING: frozenset({Phase.PREPARED, Phase.FINALIZING}),
    Phase.PREPARED: frozenset({Phase.RUNNING, Phase.FINALIZING}),
    Phase.RUNNING: frozenset({Phase.FINALIZING}),
    Phase.FINALIZING: frozenset({Phase.FINALIZED}),
    Phase.FINALIZED: frozenset(),
}


def derive_public_status(phase: Phase, outcome: Outcome) -> str:
    """對外狀態字串的**唯一**產生公式。

    刻意做成模組層級的純函式而不是方法：這樣消費者端可以 import 同一個公式，
    而不是各自重新實作一遍「怎麼判斷成功」。
    """
    if phase is not Phase.FINALIZED:
        return "running" if phase is Phase.RUNNING else phase.value
    if outcome is Outcome.COMPLETED:
        return "success"
    if outcome is Outcome.INTERRUPTED:
        return "interrupted"
    return "failed"


class RunLifecycle:
    """一次執行的狀態機。

    ``sink`` 會收到每次轉移產生的 :class:`LifecycleEvent`。
    """

    def __init__(self, run_id: RunId, *, sink: Callable[[LifecycleEvent], None] | None = None) -> None:
        self.run_id = run_id
        self._phase = Phase.CREATED
        self._outcome = Outcome.PENDING
        self._state_rev = 0
        self._sink = sink
        self._emit()

    @property
    def phase(self) -> Phase:
        return self._phase

    @property
    def outcome(self) -> Outcome:
        return self._outcome

    @property
    def state_rev(self) -> int:
        return self._state_rev

    @property
    def public_status(self) -> str:
        return derive_public_status(self._phase, self._outcome)

    @property
    def is_finalized(self) -> bool:
        return self._phase is Phase.FINALIZED

    def to(self, phase: Phase, *, outcome: Outcome | None = None, **detail: object) -> LifecycleEvent:
        if phase not in VALID_TRANSITIONS[self._phase]:
            allowed = sorted(p.value for p in VALID_TRANSITIONS[self._phase])
            raise InvalidTransition(f"cannot go {self._phase.value} -> {phase.value}; allowed: {allowed}")
        self._phase = phase
        if outcome is not None:
            self._outcome = outcome
        return self._emit(detail)

    def settle(self, terminal: TerminalState, **detail: object) -> LifecycleEvent:
        """從任何階段收斂到終點。

        這是 ``finally`` 區塊會呼叫的路徑，所以它必須能從**任何**狀態出發，
        而且必須是冪等的——重複呼叫不會產生第二個終點事件。
        """
        if self._phase is Phase.FINALIZED:
            return self._current_event()
        outcome = {
            TerminalState.COMPLETED: Outcome.COMPLETED,
            TerminalState.INTERRUPTED: Outcome.INTERRUPTED,
            TerminalState.FAILED: Outcome.FAILED,
        }[terminal]
        if self._phase is not Phase.FINALIZING:
            self.to(Phase.FINALIZING, outcome=outcome)
        else:
            self._outcome = outcome
        return self.to(Phase.FINALIZED, outcome=outcome, **detail)

    def _emit(self, detail: dict[str, object] | None = None) -> LifecycleEvent:
        self._state_rev += 1
        event = LifecycleEvent(
            run_id=self.run_id,
            phase=self._phase,
            outcome=self._outcome,
            state_rev=self._state_rev,
            detail=dict(detail or {}),
        )
        if self._sink is not None:
            self._sink(event)
        return event

    def _current_event(self) -> LifecycleEvent:
        return LifecycleEvent(
            run_id=self.run_id,
            phase=self._phase,
            outcome=self._outcome,
            state_rev=self._state_rev,
            detail={},
        )
