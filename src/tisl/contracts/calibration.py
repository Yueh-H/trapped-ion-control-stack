"""校正資料契約。

這裡只有一個真正重要的東西：``DataSource``。

一個校正值如果來自模擬器，它就不是校正值，是一個好看的數字。
讓它進入校正基準的後果不是「有點不準」，而是**所有下游實驗都建立在一個假參數上**，
而且不會拋任何例外——你會在幾週後才發現。

所以 ``DataSource`` 不是註解，是型別，而且寫入 gate 檢查它。
"""

from __future__ import annotations

import enum
from dataclasses import dataclass

from .evidence import CalibrationRef


class DataSource(enum.Enum):
    """這個數字是哪裡來的。"""

    REAL = "real"
    SOFTWARE_SIM = "software_sim"
    PHOTON_SIM = "photon_sim"
    MANUAL = "manual"

    def __str__(self) -> str:
        return self.value

    @property
    def may_persist(self) -> bool:
        """只有真實硬體量出來的值可以寫進校正基準。"""
        return self is DataSource.REAL


class CalibrationRejected(RuntimeError):
    """校正寫入被拒絕。這是設計上的正常路徑，不是意外。"""


@dataclass(frozen=True, slots=True)
class CalibrationEntry:
    """一筆待寫入的校正值。

    provenance 三件套（``r_squared`` / ``measured_by_run`` / ``valid_hours``）
    在 ``CalibrationRef`` 那邊就是必填，這裡沿用。
    """

    key: str
    value: float
    data_source: DataSource
    r_squared: float
    measured_by_run: str
    valid_hours: float
    #: 建立時間（小時為單位的單調時鐘值，由呼叫端提供，contracts 不讀時鐘）。
    recorded_at_h: float = 0.0

    def as_ref(self) -> CalibrationRef:
        return CalibrationRef(
            key=self.key,
            value=self.value,
            r_squared=self.r_squared,
            measured_by_run=self.measured_by_run,
            valid_hours=self.valid_hours,
        )

    def is_stale(self, *, now_h: float) -> bool:
        return (now_h - self.recorded_at_h) > self.valid_hours
