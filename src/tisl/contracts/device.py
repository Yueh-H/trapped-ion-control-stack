"""裝置設定檔：一台機器**用什麼機制**做閘、有哪些通道、校正值是多少。

這個型別存在的理由，是為了讓下面這句話成立：

    換一種物理實作方式（雷射 → 微波），編譯器的骨架不用改。

離子阱的閘至少有兩種驅動方式，它們對控制系統的要求**結構上就不同**：

``raman_laser``
    雙光子 Raman 躍遷。定址靠**空間**——AOD 把光束打到某顆離子上，
    所以每顆離子有一組 (x, y) 偏轉頻率。單量子位元閘的速率由光強決定。
    雙量子位元用雙色邊帶（Mølmer–Sørensen）。

``microwave_nearfield``（laser-free）
    直接用微波驅動超精細躍遷。定址靠**頻率**——靜態磁場梯度讓每顆離子的
    共振頻率不同，選離子等於選頻率，沒有光束要對準。雙量子位元閘來自
    梯度造成的自旋-運動耦合（MAGIC），閘速由梯度強度決定，不由光強決定。

這兩件事不是「同一件事的兩個參數」。定址語意不同（空間 vs 頻率）、
校正量不同（beam power vs MW power + 梯度電流）、失敗模式也不同
（光束漂移 vs 磁場漂移）。所以 modality 是一個**插件**，
不是 profile 裡的一個布林旗標。

.. note::

   「laser-free」在文獻裡指的幾乎都是 **laser-free 閘**。
   態的製備與讀出（螢光偵測）在絕大多數 laser-free 展示中**仍然用雷射**。
   本模組不會替任何 profile 隱藏這件事：見 :attr:`DeviceProfile.laser_free_scope`。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

#: 閘的物理驅動機制。字串是契約（會進證據包），不是註解。
MODALITY_RAMAN_LASER = "raman_laser"
MODALITY_MICROWAVE_NEARFIELD = "microwave_nearfield"

#: 定址語意。這是兩種 modality 之間**最結構性**的差別。
ADDRESSING_SPATIAL = "spatial"      # 把光束打到某個位置
ADDRESSING_SPECTRAL = "spectral"    # 把頻率調到某顆離子的共振

#: laser-free 的範圍。刻意做成三態而不是布林。
LASER_FREE_NONE = "none"            # 閘與讀出都用雷射
LASER_FREE_GATES = "gates"          # 閘不用雷射，讀出仍用（文獻上的常態）
LASER_FREE_FULL = "full"            # 連讀出都不用雷射
LASER_FREE_SCOPES: tuple[str, ...] = (LASER_FREE_NONE, LASER_FREE_GATES, LASER_FREE_FULL)


class DeviceProfileError(ValueError):
    """設定檔不合法。在編譯之前擋下來。"""


def _require_finite(path: str, value: object) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DeviceProfileError(f"{path} must be a finite number")
    if not math.isfinite(float(value)):
        raise DeviceProfileError(f"{path} must be finite")


@dataclass(frozen=True, slots=True)
class ChannelSpec:
    """一條控制通道。

    ``carrier_hz`` 是**通道自己**的載波（例如微波合成器的 12.6 GHz），
    脈衝上的 ``freq_mhz`` 是相對它的偏移。把載波放在通道而不是脈衝上，
    是因為它是硬體事實不是程式參數——而且 AD9910 根本產不出 12.6 GHz，
    把它寫進脈衝會讓人以為那是 DDS 直接輸出的頻率。
    """

    name: str
    role: str                       # drive / readout / gradient / cooling
    carrier_hz: float = 0.0
    max_amplitude: float = 1.0
    #: 這條通道實際掛在哪個 ARTIQ 裝置上。空字串 = 這條 lane 不驅動它。
    device: str = ""

    def __post_init__(self) -> None:
        if not self.name:
            raise DeviceProfileError("a channel needs a name")
        _require_finite(f"channel {self.name}: carrier_hz", self.carrier_hz)
        _require_finite(f"channel {self.name}: max_amplitude", self.max_amplitude)
        if self.max_amplitude <= 0.0:
            raise DeviceProfileError(f"channel {self.name}: max_amplitude must be positive")


@dataclass(frozen=True, slots=True)
class QubitCalibration:
    """一顆離子的校正值。

    欄位刻意是一個 dict 而不是固定欄位：不同 modality 需要的量不同
    （Raman 要 AOD 偏轉頻率，微波要相對梯度的頻率偏移），
    固定欄位會逼出一堆對某些 modality 永遠為 None 的欄位。
    合法性由 modality 檢查——它才知道自己需要什麼。
    """

    qubit: int
    values: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if isinstance(self.qubit, bool) or not isinstance(self.qubit, int) or self.qubit < 0:
            raise DeviceProfileError(f"qubit index must be a non-negative integer, got {self.qubit!r}")
        for name, value in self.values.items():
            _require_finite(f"q{self.qubit} calibration {name!r}", value)


@dataclass(frozen=True, slots=True)
class DeviceProfile:
    """一台（真實或假想的）機器的完整控制描述。"""

    device_id: str
    modality: str
    addressing: str
    channels: tuple[ChannelSpec, ...]
    qubits: tuple[QubitCalibration, ...]
    globals: dict[str, float] = field(default_factory=dict)
    laser_free_scope: str = LASER_FREE_NONE
    #: 這台機器**目前不能**做什麼。跟著編譯產物走，最後進證據包。
    notes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.addressing not in (ADDRESSING_SPATIAL, ADDRESSING_SPECTRAL):
            raise DeviceProfileError(f"unknown addressing {self.addressing!r}")
        if self.laser_free_scope not in LASER_FREE_SCOPES:
            raise DeviceProfileError(f"unknown laser_free_scope {self.laser_free_scope!r}")
        if not self.channels:
            raise DeviceProfileError(f"{self.device_id}: a profile needs at least one channel")
        if not self.qubits:
            raise DeviceProfileError(f"{self.device_id}: a profile needs at least one qubit")
        for name, value in self.globals.items():
            _require_finite(f"{self.device_id}: global {name!r}", value)
        names = [c.name for c in self.channels]
        if len(names) != len(set(names)):
            raise DeviceProfileError(f"{self.device_id}: duplicate channel names in {names}")
        indices = [q.qubit for q in self.qubits]
        if len(indices) != len(set(indices)):
            raise DeviceProfileError(f"{self.device_id}: duplicate qubit entries in {indices}")

    def channel(self, name: str) -> ChannelSpec:
        for spec in self.channels:
            if spec.name == name:
                return spec
        raise DeviceProfileError(
            f"{self.device_id} has no channel {name!r}; it has {[c.name for c in self.channels]}"
        )

    def calibration(self, qubit: int) -> dict[str, float]:
        for entry in self.qubits:
            if entry.qubit == qubit:
                return dict(entry.values)
        raise DeviceProfileError(
            f"{self.device_id} has no calibration for q{qubit}; "
            f"it covers {[q.qubit for q in self.qubits]}"
        )

    @property
    def n_qubits(self) -> int:
        return len(self.qubits)

    @property
    def channel_names(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.channels)

    def channels_with_role(self, role: str) -> tuple[str, ...]:
        return tuple(c.name for c in self.channels if c.role == role)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> DeviceProfile:
        """:meth:`to_dict` 的反向。

        存在的理由是**可追溯性**：提交的設定裡必須放得下整份 profile，
        否則證據包只會記得「用了某個叫 magic-reference 的東西」，
        而那個名字底下的數字可能已經換過了。往返由測試釘住。
        """
        try:
            return cls(
                device_id=payload["device_id"],
                modality=payload["modality"],
                addressing=payload["addressing"],
                laser_free_scope=payload.get("laser_free_scope", LASER_FREE_NONE),
                channels=tuple(
                    ChannelSpec(
                        name=entry["name"], role=entry["role"],
                        carrier_hz=float(entry.get("carrier_hz", 0.0)),
                        max_amplitude=float(entry.get("max_amplitude", 1.0)),
                        device=entry.get("device", ""),
                    )
                    for entry in payload["channels"]
                ),
                qubits=tuple(
                    QubitCalibration(qubit=int(entry["qubit"]),
                                     values={k: float(v) for k, v in entry["values"].items()})
                    for entry in payload["qubits"]
                ),
                globals={k: float(v) for k, v in payload.get("globals", {}).items()},
                notes=tuple(payload.get("notes", ())),
            )
        except KeyError as exc:
            raise DeviceProfileError(f"device profile is missing {exc.args[0]!r}") from exc

    def to_dict(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "modality": self.modality,
            "addressing": self.addressing,
            "laser_free_scope": self.laser_free_scope,
            "channels": [
                {"name": c.name, "role": c.role, "carrier_hz": c.carrier_hz,
                 "max_amplitude": c.max_amplitude, "device": c.device}
                for c in self.channels
            ],
            "qubits": [
                {"qubit": q.qubit, "values": dict(sorted(q.values.items()))} for q in self.qubits
            ],
            "globals": dict(sorted(self.globals.items())),
            "notes": list(self.notes),
        }
