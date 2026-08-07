"""Arbitrary scan：把 N 條軸套用到一份編譯好的排程上。

一條軸 = 一個參數位址 + 一組值（:class:`tisl.contracts.ScanAxis` 已經有這個形狀）。
N 條軸 = 它們的笛卡兒積，順序與 ``itertools.product`` 一致，也就是與
``sim`` / ``fake_hardware`` 兩條 lane 產生點的順序一致。**這個一致性不是巧合，
是必要的**：不然同一份設定在不同 lane 上跑出來的第 7 個點會是不同的東西。

## 為什麼掃描不重新編譯

重新編譯 N 次會讓「這條曲線上的每個點，除了被掃的那個參數以外都相同」
變成一個需要被相信的說法，而不是一個結構事實。在這裡它是結構事實：
所有點共用同一份基底排程，差別只有被 :func:`tisl.contracts.schedule.apply`
改掉的那一個位址。

## fail-closed

每一條軸的位址都在**產生第一個點之前**被驗證（:func:`validate_axes`）。
打錯的位址不會靜默地什麼都沒掃到——那個症狀是一條完美的平線，
而那正是最容易被當成「結果」的東西。
"""

from __future__ import annotations

import itertools
from collections.abc import Iterator

from ..contracts.run import ScanAxis
from ..contracts.schedule import PulseSchedule, apply, resolve


def validate_axes(schedule: PulseSchedule, axes: tuple[ScanAxis, ...]) -> None:
    """每條軸都要指到這份排程上真的存在的東西。不存在就 raise。"""
    for axis in axes:
        resolve(schedule, axis.block, axis.param)


def grid(axes: tuple[ScanAxis, ...]) -> list[tuple[float, ...]]:
    """N 維格點。順序與 ``itertools.product`` 一致。"""
    return list(itertools.product(*(axis.values() for axis in axes)))


def sweep(
    schedule: PulseSchedule, axes: tuple[ScanAxis, ...]
) -> Iterator[tuple[int, tuple[float, ...], PulseSchedule]]:
    """逐點產生 ``(索引, 座標, 該點的排程)``。

    是 generator 而不是 list：一個 3 維掃描可以有上萬個點，
    而每份排程都是完整的物件。掃描應該邊產生邊執行，不是先全部生出來。
    """
    validate_axes(schedule, axes)
    for index, coords in enumerate(grid(axes)):
        point = schedule
        for axis, value in zip(axes, coords, strict=True):
            point = apply(point, axis.block, axis.param, value)
        yield index, coords, point
