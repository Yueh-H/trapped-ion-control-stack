"""Modality registry —— 自動探索 + 唯一性驗證。

與 :mod:`tisl.registry` 是同一個機制（pkgutil 掃描 + 模組層 ``MODALITY``），
理由也一樣：手寫清單一定會有人忘記加，而衝突要在註冊當下就被抓到。

刻意**沒有**把兩個 registry 抽成一個共用泛型。它們掃的是不同的東西、
驗的是不同的規則，而且各自只有四十行——抽出來的共用層會比兩份加起來更難讀，
還會讓「adapter 與 modality 是兩個獨立的擴充點」這件事變模糊。
"""

from __future__ import annotations

import importlib
import pkgutil
from typing import Protocol, runtime_checkable

from ...contracts.circuit import NativeOp
from ...contracts.device import DeviceProfile
from ...contracts.schedule import PulseOp


class ModalityError(RuntimeError):
    """註冊期就能發現的錯誤。越早失敗越好。"""


@runtime_checkable
class Modality(Protocol):
    """一種閘的物理驅動機制。

    它的責任只有一個：**把一個原生原語變成一組脈衝**。
    它不管時間軸怎麼接（編譯器管）、不管脈衝怎麼送到硬體（adapter 管）。
    """

    modality_id: str

    def validate(self, profile: DeviceProfile) -> None:
        """這台機器的 profile 有沒有這個 modality 需要的通道與校正值。

        缺什麼要**指名**。`KeyError: 'aod_x_mhz'` 不是可以拿去修設定的訊息。
        """
        ...

    def required_channels(self, profile: DeviceProfile) -> tuple[str, ...]:
        ...

    def lower(self, op: NativeOp, index: int, profile: DeviceProfile) -> tuple[PulseOp, ...]:
        """一個原生原語 → 一組同時開始的脈衝。長度可以是 0（例如虛擬 Z 閘）。"""
        ...

    def effective_angle(self, pulse: PulseOp, profile: DeviceProfile) -> float:
        """:meth:`lower` 的反函式：這段脈衝**實際上**轉了多少角度。

        它是 arbitrary scan 能有物理意義的關鍵。掃描改的是排程
        （例如把所有 RX 的脈衝拉長），而理想模擬器吃的是電路——
        沒有這個反函式，掃描就掃不到模擬器，曲線會是一條平線。

        有了它，``lower`` → ``effective_angle`` 是一個可以被測試的
        往返：編譯出來的脈衝反推回去必須等於原來的角度。一個只有單向
        的編譯器，沒有任何東西能證明它算對了。
        """
        ...

    def limitations(self, profile: DeviceProfile) -> tuple[str, ...]:
        """這個 modality 在這台機器上**不能**證明或不能做的事。

        會被編譯進排程的 notes，最後跟著證據走。
        """
        ...


_CACHE: dict[str, Modality] | None = None


def _discover() -> dict[str, Modality]:
    found: dict[str, Modality] = {}
    for info in pkgutil.iter_modules(__path__):
        if info.name.startswith("_"):
            continue
        module = importlib.import_module(f"{__name__}.{info.name}")
        modality = getattr(module, "MODALITY", None)
        if modality is None:
            continue
        if not isinstance(modality, Modality):
            raise ModalityError(
                f"{module.__name__}.MODALITY does not implement the Modality protocol"
            )
        if modality.modality_id in found:
            raise ModalityError(
                f"duplicate modality id {modality.modality_id!r} declared by "
                f"{module.__name__} and {type(found[modality.modality_id]).__module__}"
            )
        found[modality.modality_id] = modality
    return found


def all_modalities(*, refresh: bool = False) -> dict[str, Modality]:
    global _CACHE
    if _CACHE is None or refresh:
        _CACHE = _discover()
    return dict(_CACHE)


def get_modality(modality_id: str) -> Modality:
    known = all_modalities()
    try:
        return known[modality_id]
    except KeyError:
        raise ModalityError(
            f"unknown modality {modality_id!r}; available: {sorted(known)}"
        ) from None


def modality_ids() -> list[str]:
    return sorted(all_modalities())
