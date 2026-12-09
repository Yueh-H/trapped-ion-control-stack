"""證據等級。

這是整個平台的核心型別。它回答一個問題，而且只回答這一個問題：

    這個宣稱背後的證據有多強？

它**不**回答「這個功能做完了沒」。一個 UNIT_TESTED 的能力可能比
ELECTRICALLY_VERIFIED 的更完整、更重要。

等級之間是全序的，因為我們需要問「adapter 能不能產生這個等級的證據」。
"""

from __future__ import annotations

import enum
import functools


@functools.total_ordering
class ClaimLevel(enum.Enum):
    """證據強度，由弱到強。

    數值只用來比較，不具其他意義；不要序列化數值，序列化 ``value``（字串）。
    """

    PLANNED_ONLY = "planned_only"
    IMPLEMENTED = "implemented"
    UNIT_TESTED = "unit_tested"
    INTEGRATION_TESTED = "integration_tested"
    SOFTWARE_SIMULATED = "software_simulated"
    PHOTON_SIMULATED = "photon_simulated"
    ELECTRICALLY_VERIFIED = "electrically_verified"
    PHYSICAL_ION_VERIFIED = "physical_ion_verified"

    @property
    def rank(self) -> int:
        return _ORDER.index(self)

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, ClaimLevel):
            return NotImplemented
        return self.rank < other.rank

    def __str__(self) -> str:
        return self.value

    @classmethod
    def parse(cls, raw: str) -> "ClaimLevel":
        try:
            return cls(raw)
        except ValueError:
            known = ", ".join(c.value for c in _ORDER)
            raise ValueError(f"unknown claim level {raw!r}; known levels: {known}") from None


_ORDER: tuple[ClaimLevel, ...] = (
    ClaimLevel.PLANNED_ONLY,
    ClaimLevel.IMPLEMENTED,
    ClaimLevel.UNIT_TESTED,
    ClaimLevel.INTEGRATION_TESTED,
    ClaimLevel.SOFTWARE_SIMULATED,
    ClaimLevel.PHOTON_SIMULATED,
    ClaimLevel.ELECTRICALLY_VERIFIED,
    ClaimLevel.PHYSICAL_ION_VERIFIED,
)

#: 從這一級開始，宣稱涉及真實硬體，因此必須有 artifact 佐證。
ARTIFACT_REQUIRED_FROM = ClaimLevel.ELECTRICALLY_VERIFIED

#: 只有這一級能支撐 fidelity 類的物理宣稱。
#: 本 repo 目前沒有公開任何達到這一級的 artifact；實驗室的真離子運行證據未在此公開。
PHYSICAL_CLAIM_LEVEL = ClaimLevel.PHYSICAL_ION_VERIFIED


def hardware_claim_eligible(level: ClaimLevel) -> bool:
    """這個等級的結果可不可以被引用為「某個真實裝置的能力」？

    答案只有 PHYSICAL_ION_VERIFIED 是 True。ELECTRICALLY_VERIFIED 證明的是
    電訊號，不是量子態；把它當成裝置 fidelity 是一整類真實發生過的誤讀。
    """
    return level is PHYSICAL_CLAIM_LEVEL
