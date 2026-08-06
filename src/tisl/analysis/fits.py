"""Registry-driven 擬合。

加一個擬合模型 = 一次 :func:`register` 呼叫。不需要改任何既有檔案，
也不需要在某個 dispatch 表裡加一個 elif——那種地方永遠會有人忘記加。

所有擬合都是純函式（只吃 list、只回傳 dict），因此可以離線測試，
而且同一組資料餵給模擬 lane 與重播 lane 必然得到相同結果。
沒有用 numpy/scipy：這幾個模型用不到，而少一個相依就少一種
「在別人機器上跑不起來」的方式。
"""

from __future__ import annotations

import math
from collections.abc import Callable

Fitter = Callable[[list[float], list[float]], dict[str, float]]

_REGISTRY: dict[str, Fitter] = {}


def register(name: str, fitter: Fitter) -> None:
    if name in _REGISTRY:
        raise ValueError(f"fitter {name!r} is already registered")
    _REGISTRY[name] = fitter


def get(name: str) -> Fitter:
    try:
        return _REGISTRY[name]
    except KeyError:
        raise KeyError(f"unknown fitter {name!r}; known: {sorted(_REGISTRY)}") from None


def names() -> list[str]:
    return sorted(_REGISTRY)


def _r_squared(ys: list[float], model: list[float]) -> float:
    mean = sum(ys) / len(ys)
    ss_tot = sum((y - mean) ** 2 for y in ys)
    ss_res = sum((y - m) ** 2 for y, m in zip(ys, model, strict=True))
    if ss_tot == 0.0:
        return 1.0 if ss_res == 0.0 else 0.0
    return max(0.0, 1.0 - ss_res / ss_tot)


def fit_rabi(xs: list[float], ys: list[float]) -> dict[str, float]:
    """P(t) = A·sin²(π·t / (2·t_pi)) + offset

    以格點搜尋估計 ``t_pi``。這是刻意的最小方案：資料點少、範圍已知，
    格點搜尋既穩健又不需要任何最佳化函式庫，而且**完全確定性**——
    這對 replay 的 hash 比對很重要，梯度法的浮點路徑可能因平台而異。
    """
    if len(xs) < 3:
        raise ValueError("rabi fit needs at least 3 points")
    span = max(xs) - min(xs)
    if span <= 0:
        raise ValueError("rabi fit needs a non-degenerate x range")
    lo, hi = max(xs) * 0.05, max(xs) * 2.0
    best: tuple[float, float, float, float] | None = None
    steps = 400
    for i in range(steps + 1):
        t_pi = lo + (hi - lo) * i / steps
        if t_pi <= 0:
            continue
        basis = [math.sin(math.pi * x / (2.0 * t_pi)) ** 2 for x in xs]
        amp, offset = _linear_least_squares(basis, ys)
        model = [amp * b + offset for b in basis]
        r2 = _r_squared(ys, model)
        if best is None or r2 > best[0]:
            best = (r2, t_pi, amp, offset)
    assert best is not None
    r2, t_pi, amp, offset = best
    return {"t_pi": t_pi, "amplitude": amp, "offset": offset, "r_squared": r2}


def fit_exponential_decay(xs: list[float], ys: list[float]) -> dict[str, float]:
    """P(t) = A·exp(-t/tau) + offset，同樣用格點搜尋 tau。"""
    if len(xs) < 3:
        raise ValueError("decay fit needs at least 3 points")
    lo, hi = max(1e-9, max(xs) * 0.02), max(xs) * 5.0
    best: tuple[float, float, float, float] | None = None
    steps = 400
    for i in range(steps + 1):
        tau = lo + (hi - lo) * i / steps
        basis = [math.exp(-x / tau) for x in xs]
        amp, offset = _linear_least_squares(basis, ys)
        model = [amp * b + offset for b in basis]
        r2 = _r_squared(ys, model)
        if best is None or r2 > best[0]:
            best = (r2, tau, amp, offset)
    assert best is not None
    r2, tau, amp, offset = best
    return {"tau": tau, "amplitude": amp, "offset": offset, "r_squared": r2}


def fit_linear(xs: list[float], ys: list[float]) -> dict[str, float]:
    slope, intercept = _linear_least_squares(xs, ys)
    model = [slope * x + intercept for x in xs]
    return {"slope": slope, "intercept": intercept, "r_squared": _r_squared(ys, model)}


def _linear_least_squares(xs: list[float], ys: list[float]) -> tuple[float, float]:
    n = len(xs)
    sx = sum(xs)
    sy = sum(ys)
    sxx = sum(x * x for x in xs)
    sxy = sum(x * y for x, y in zip(xs, ys, strict=True))
    denom = n * sxx - sx * sx
    if abs(denom) < 1e-15:
        return 0.0, sy / n
    slope = (n * sxy - sx * sy) / denom
    intercept = (sy - slope * sx) / n
    return slope, intercept


register("rabi", fit_rabi)
register("exponential_decay", fit_exponential_decay)
register("linear", fit_linear)
