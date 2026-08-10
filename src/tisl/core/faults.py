"""失敗分類，以及由分類決定的重試策略。

**重點不是「有重試機制」，是「知道什麼不該重試」。**

擬合品質太低就重跑同一批資料，只會得到一模一樣的爛擬合，
浪費的是儀器時間——在共用實驗設備上，那是最貴的資源。
所以重試不是一個全域旗標，是每一類失敗各自的性質。
"""

from __future__ import annotations

import enum
from dataclasses import dataclass


class FaultKind(enum.Enum):
    """失敗種類。``retryable`` 是它的**內在性質**，不是呼叫端的選擇。"""

    NO_DATA = "no_data"
    INCOMPLETE_DATA = "incomplete_data"
    INFRA = "infra"
    TIMEOUT = "timeout"

    STALE_DATA = "stale_data"
    ALL_DARK = "all_dark"
    COUNT_MISMATCH = "count_mismatch"
    MISSING_DEVICE = "missing_device"
    INVALID_MAPPING = "invalid_mapping"
    UNSUPPORTED_CAPABILITY = "unsupported_capability"
    COMPILER_MISMATCH = "compiler_mismatch"
    INCOMPLETE_ARTIFACT = "incomplete_artifact"
    FAILED_ACCEPTANCE = "failed_acceptance"
    FIT_FAILED = "fit_failed"
    QUALITY_LOW = "quality_low"
    CONFIG = "config"
    STOPPED = "stopped"

    def __str__(self) -> str:
        return self.value

    @property
    def retryable(self) -> bool:
        """重跑同一件事有沒有可能得到不同結果？

        只有「這次環境不對」才可能。「這批資料本身不好」重跑沒有意義。
        """
        return self in _RETRYABLE

    @property
    def terminal_hint(self) -> str:
        """這類失敗應該收斂到哪個終態。"""
        return "interrupted" if self is FaultKind.STOPPED else "failed"


_RETRYABLE: frozenset[FaultKind] = frozenset(
    {
        FaultKind.NO_DATA,
        FaultKind.INCOMPLETE_DATA,
        FaultKind.INFRA,
        FaultKind.TIMEOUT,
    }
)


@dataclass(slots=True)
class Fault(Exception):
    """帶分類的失敗。

    ``user_message`` 與 ``suggested_action`` 是必填：
    一個只能丟出 traceback 的系統，等於要求每個操作員都是開發者。

    **刻意不是 ``frozen=True``**（本檔其他 dataclass 都是）。
    例外物件的 ``__traceback__`` / ``__cause__`` / ``__context__``
    是由直譯器賦值的，而 ``frozen`` 產生的 ``__setattr__`` 對
    ``type(self) is cls`` 的情況一律 raise ——連 ``__traceback__`` 也不放行。

    這不是理論問題。``raise``/``except`` 在 C 層設定 traceback（不經過
    ``__setattr__``），所以平常看不出來；但 ``contextlib.__exit__``
    是在 Python 層做 ``exc.__traceback__ = tb``。結果是
    **Fault 只要穿過一個 ``@contextmanager`` 就會變成 FrozenInstanceError**，
    原本的分類、訊息、建議動作全部消失——正好是本模組存在理由的反面。
    由 ``tests/unit/test_lifecycle_and_faults.py`` 的 contextmanager 測試守住。
    """

    kind: FaultKind
    user_message: str
    suggested_action: str
    detail: str = ""

    def __post_init__(self) -> None:
        if not self.user_message.strip():
            raise ValueError(f"fault {self.kind} needs a user-facing message")
        if not self.suggested_action.strip():
            raise ValueError(f"fault {self.kind} needs a suggested action")

    def __str__(self) -> str:
        return f"[{self.kind}] {self.user_message}"

    @property
    def retryable(self) -> bool:
        return self.kind.retryable

    def to_dict(self) -> dict[str, object]:
        """Return the bounded public projection used by event transports.

        ``detail`` is diagnostic-only and may contain exception representations,
        paths, endpoint material, or other deployment data.  It must never cross
        the JSONL/dataset boundary.
        """

        return {
            "kind": self.kind.value,
            "retryable": self.retryable,
            "user_message": self.user_message,
            "suggested_action": self.suggested_action,
            "terminal": self.kind.terminal_hint,
        }


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """有界重試。沒有「無限重試」這個選項。"""

    max_attempts: int = 3

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")

    def should_retry(self, fault: Fault, attempt: int) -> bool:
        return fault.retryable and attempt < self.max_attempts
