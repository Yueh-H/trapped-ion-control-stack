"""校正基準儲存 —— 帶 fail-closed 寫入 gate。

**這是 Demo 2 的核心論點。**

一個來自模擬器的校正值不是「有點不準」，它是一個假參數。
讓它進入校正基準的後果是：所有下游實驗都建立在那個假參數上，
而且**不會拋任何例外**——你會在幾週後才發現，然後無法判斷哪些結果還算數。

所以 gate 檢查的不是數值好壞，是**資料來源**。而且拒絕是預設行為：
``propose()`` 只有在所有條件都成立時才寫入，其餘一律 raise。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from ..atomic_io import atomic_write_json
from ..contracts import CalibrationEntry, CalibrationRejected, DataSource

#: 擬合品質下限。低於這個值的擬合，其最佳值沒有意義。
MIN_FIT_QUALITY = 0.90


def baseline_gate(
    entry: CalibrationEntry, *, min_fit_quality: float = MIN_FIT_QUALITY, dry_run: bool = False,
) -> str | None:
    """**唯一**的 baseline 寫入 gate。回 ``None`` = 准許，否則回拒絕理由。

    三道檢查，順序刻意——先擋最根本的問題：資料來源（沒有覆寫選項）、dry-run、擬合品質。
    ``CalibrationStore.propose`` 與 SQLite repository 的 ``accept`` 都呼叫這裡，
    兩邊不會各長一套規則。
    """
    if not entry.data_source.may_persist:
        return (
            f"data_source={entry.data_source} may not be persisted to the calibration baseline; "
            "only values measured on real hardware count"
        )
    if dry_run:
        return "dry-run: nothing is persisted"
    if entry.r_squared < min_fit_quality:
        return f"fit quality {entry.r_squared:.4f} below floor {min_fit_quality:.2f}"
    return None


@dataclass
class CalibrationStore:
    """記憶體 + 可選落盤的校正基準。

    ``history`` 記錄**每一次提案**，包含被拒絕的——被拒絕的提案往往
    比被接受的更有除錯價值。
    """

    values: dict[str, CalibrationEntry] = field(default_factory=dict)
    history: list[dict[str, object]] = field(default_factory=list)
    min_fit_quality: float = MIN_FIT_QUALITY

    def propose(self, entry: CalibrationEntry, *, dry_run: bool = False) -> CalibrationEntry:
        """提案一個新的校正值。不符合條件就 raise :class:`CalibrationRejected`。

        三道 gate，順序是刻意的——先擋最根本的問題：

        1. **資料來源**：非真實硬體量測，一律拒絕。這道 gate 沒有覆寫選項。
        2. **dry-run**：預演不落盤。
        3. **擬合品質**：R² 太低代表這個「最佳值」是雜訊。
        """
        reason = baseline_gate(entry, min_fit_quality=self.min_fit_quality, dry_run=dry_run)

        self.history.append(
            {
                "key": entry.key,
                "value": entry.value,
                "data_source": entry.data_source.value,
                "r_squared": entry.r_squared,
                "measured_by_run": entry.measured_by_run,
                "accepted": reason is None,
                "reason": reason or "",
            }
        )
        if reason is not None:
            raise CalibrationRejected(f"{entry.key}: {reason}")
        self.values[entry.key] = entry
        return entry

    def get(self, key: str, *, now_h: float) -> CalibrationEntry:
        try:
            entry = self.values[key]
        except KeyError:
            raise CalibrationRejected(f"no calibration value for {key!r}") from None
        if entry.is_stale(now_h=now_h):
            raise CalibrationRejected(
                f"calibration {key!r} is stale: recorded at {entry.recorded_at_h}h, "
                f"valid for {entry.valid_hours}h, now {now_h}h"
            )
        return entry

    def save(self, path: Path) -> None:
        payload = {
            "values": {
                k: {
                    "value": v.value,
                    "data_source": v.data_source.value,
                    "r_squared": v.r_squared,
                    "measured_by_run": v.measured_by_run,
                    "valid_hours": v.valid_hours,
                    "recorded_at_h": v.recorded_at_h,
                }
                for k, v in self.values.items()
            },
            "history": self.history,
        }
        atomic_write_json(path, payload, indent=2, sort_keys=True)

    @classmethod
    def load(cls, path: Path) -> "CalibrationStore":
        raw = json.loads(path.read_text(encoding="utf-8"))
        store = cls()
        for key, item in raw.get("values", {}).items():
            store.values[key] = CalibrationEntry(
                key=key,
                value=item["value"],
                data_source=DataSource(item["data_source"]),
                r_squared=item["r_squared"],
                measured_by_run=item["measured_by_run"],
                valid_hours=item["valid_hours"],
                recorded_at_h=item.get("recorded_at_h", 0.0),
            )
        store.history = list(raw.get("history", []))
        return store
