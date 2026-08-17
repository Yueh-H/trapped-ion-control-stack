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
from dataclasses import dataclass

from ..contracts import LivePoint
from .readout import computational_basis_parity

Fitter = Callable[[list[float], list[float]], dict[str, float]]
PointProjector = Callable[[LivePoint], float]


@dataclass(frozen=True, slots=True)
class FitterOutput:
    """One named quantity a fitter returns.  ``unit`` is documentation, not conversion."""

    name: str
    unit: str = ""
    role: str = ""


@dataclass(frozen=True, slots=True)
class FitterDescriptor:
    """What a fitter promises: its output fields and input requirements.

    Declarative consumers (the AutoCal graph loader) validate ``source`` fields
    against ``outputs`` **before** anything runs, so a recipe that names a field
    no fitter produces fails at load time instead of silently falling back.
    ``inferred=True`` marks a descriptor derived by running the fitter once on a
    generic dataset because the registration did not declare one.
    """

    outputs: tuple[FitterOutput, ...]
    min_points: int = 1
    input_kind: str = "scalar_y"
    deterministic: bool = True
    inferred: bool = False

    def __post_init__(self) -> None:
        names_seen = [output.name for output in self.outputs]
        if len(set(names_seen)) != len(names_seen):
            raise ValueError(f"duplicate fitter output names {names_seen}")
        if self.min_points < 1:
            raise ValueError("min_points must be at least 1")
        if self.input_kind not in {"scalar_y", "joint_counts"}:
            raise ValueError(f"unknown input_kind {self.input_kind!r}")

    @property
    def output_names(self) -> frozenset[str]:
        return frozenset(output.name for output in self.outputs)

    def to_dict(self) -> dict[str, object]:
        return {
            "outputs": [
                {"name": o.name, "unit": o.unit, "role": o.role} for o in self.outputs
            ],
            "min_points": self.min_points,
            "input_kind": self.input_kind,
            "deterministic": self.deterministic,
            "inferred": self.inferred,
        }


@dataclass(frozen=True, slots=True)
class RegisteredFitter:
    """A scalar fitter plus the typed LivePoint observable that feeds it.

    Most historical analyses consume :attr:`LivePoint.y`.  Joint analyses must
    declare a projector instead of asking an execution adapter to overload that
    scalar with analysis-specific meaning.  The object remains callable so the
    public ``get(name)(xs, ys)`` API and third-party callers stay compatible.
    """

    fitter: Fitter
    point_projector: PointProjector | None = None
    descriptor: FitterDescriptor | None = None

    def __call__(self, xs: list[float], ys: list[float]) -> dict[str, float]:
        return self.fitter(xs, ys)

    def analyze_points(self, points: list[LivePoint]) -> dict[str, float]:
        ys = [
            point.y if self.point_projector is None else self.point_projector(point)
            for point in points
        ]
        return self.fitter([point.x for point in points], ys)


_REGISTRY: dict[str, RegisteredFitter] = {}
_INFERRED: dict[str, FitterDescriptor] = {}


def register(
    name: str,
    fitter: Fitter,
    *,
    point_projector: PointProjector | None = None,
    descriptor: FitterDescriptor | None = None,
) -> None:
    if name in _REGISTRY:
        raise ValueError(f"fitter {name!r} is already registered")
    _REGISTRY[name] = RegisteredFitter(
        fitter=fitter,
        point_projector=point_projector,
        descriptor=descriptor,
    )


def get(name: str) -> RegisteredFitter:
    try:
        return _REGISTRY[name]
    except KeyError:
        raise KeyError(f"unknown fitter {name!r}; known: {sorted(_REGISTRY)}") from None


def names() -> list[str]:
    return sorted(_REGISTRY)


#: 推導 descriptor 用的通用資料：33 點、兩個週期的餘弦，落在 [0, 1] 之內。
#: 每個內建 fitter 都吃得下它；吃不下的第三方 fitter 會得到空的 outputs（inferred）。
_PROBE_XS: tuple[float, ...] = tuple(i / 32.0 for i in range(33))
_PROBE_YS: tuple[float, ...] = tuple(
    0.5 + 0.45 * math.cos(2.0 * math.pi * 2.0 * x) for x in _PROBE_XS
)


def describe(name: str) -> FitterDescriptor:
    """Return the fitter's descriptor, inferring one lazily when it was not declared."""
    registered = get(name)
    if registered.descriptor is not None:
        return registered.descriptor
    if name not in _INFERRED:
        try:
            probe = registered.fitter(list(_PROBE_XS), list(_PROBE_YS))
            outputs = tuple(FitterOutput(key) for key in sorted(probe))
        except Exception:  # noqa: BLE001 - a fitter that rejects the probe simply has unknown outputs
            outputs = ()
        _INFERRED[name] = FitterDescriptor(outputs=outputs, inferred=True)
    return _INFERRED[name]


def catalog() -> list[dict[str, object]]:
    return [{"name": name, **describe(name).to_dict()} for name in names()]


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
    """Least squares line.  Deliberately lenient: a single point yields slope 0 and
    r_squared 1.0, which many smoke requests rely on as the cheapest analysis.  Its
    descriptor therefore declares ``min_points=1``; a calibration node that needs a
    real slope must ask for more points itself.  Empty input is still an error."""
    if not xs or len(xs) != len(ys):
        raise ValueError("linear fit needs at least 1 paired point")
    slope, intercept = _linear_least_squares(xs, ys)
    model = [slope * x + intercept for x in xs]
    return {"slope": slope, "intercept": intercept, "r_squared": _r_squared(ys, model)}


def summarize_snapshot(_xs: list[float], ys: list[float]) -> dict[str, float]:
    """Coordinate-invariant summary for one-shot or N-D result collections."""

    if not ys:
        raise ValueError("snapshot analysis needs at least one point")
    return {
        "mean_probability": sum(ys) / len(ys),
        "min_probability": min(ys),
        "max_probability": max(ys),
    }


def fit_ramsey(xs: list[float], ys: list[float]) -> dict[str, float]:
    """Fit ``offset + a·cos(2πfx) + b·sin(2πfx)`` by frequency grid search."""
    if len(xs) < 5:
        raise ValueError("ramsey fit needs at least 5 points")
    ordered = sorted(set(xs))
    span = ordered[-1] - ordered[0]
    if span <= 0.0:
        raise ValueError("ramsey fit needs a non-degenerate x range")
    spacings = [right - left for left, right in zip(ordered, ordered[1:])]
    min_spacing = min(spacing for spacing in spacings if spacing > 0.0)
    lo = 0.25 / span
    hi = min(0.5 / min_spacing, 8.0 / span)
    best: tuple[float, float, float, float, float] | None = None
    for index in range(601):
        frequency = lo + (hi - lo) * index / 600
        cosine = [math.cos(2.0 * math.pi * frequency * x) for x in xs]
        sine = [math.sin(2.0 * math.pi * frequency * x) for x in xs]
        a, b, offset = _sinusoid_least_squares(cosine, sine, ys)
        model = [
            offset + a * cos_value + b * sin_value
            for cos_value, sin_value in zip(cosine, sine, strict=True)
        ]
        r2 = _r_squared(ys, model)
        if best is None or r2 > best[0]:
            best = (r2, frequency, a, b, offset)
    assert best is not None
    r2, frequency, a, b, offset = best
    return {
        "frequency": frequency,
        "period": 1.0 / frequency,
        "amplitude": math.hypot(a, b),
        "phase_rad": math.atan2(b, a),
        "offset": offset,
        "r_squared": r2,
    }


def fit_parity_phase(xs: list[float], ys: list[float]) -> dict[str, float]:
    """Fit one parity oscillation over a phase axis expressed in turns.

    The shipped profile displays 33 samples over the closed interval ``[0, 1]``:
    32 unique phase intervals plus the repeated endpoint used for an explicit
    closure check.  The repeated endpoint remains visible and is reported as
    ``closure_error``, but is removed from the least-squares input so phase zero
    does not receive twice the statistical weight of every other phase.
    """

    if len(xs) < 5 or len(xs) != len(ys):
        raise ValueError("parity phase fit needs at least 5 paired points")
    if any(not math.isfinite(value) for value in (*xs, *ys)):
        raise ValueError("parity phase fit needs finite values")
    if any(value < -1.0 or value > 1.0 for value in ys):
        raise ValueError("parity values must be between -1 and 1")

    fit_xs = xs
    fit_ys = ys
    result: dict[str, float] = {}
    span_turns = xs[-1] - xs[0]
    nearest_periods = round(span_turns)
    if (
        nearest_periods != 0
        and math.isclose(span_turns, nearest_periods, rel_tol=0.0, abs_tol=1e-12)
    ):
        result["closure_error"] = abs(ys[-1] - ys[0])
        fit_xs = xs[:-1]
        fit_ys = ys[:-1]

    cosine = [math.cos(2.0 * math.pi * phase_turns) for phase_turns in fit_xs]
    sine = [math.sin(2.0 * math.pi * phase_turns) for phase_turns in fit_xs]
    a, b, offset = _sinusoid_least_squares(cosine, sine, fit_ys)
    model = [
        offset + a * cos_value + b * sin_value
        for cos_value, sin_value in zip(cosine, sine, strict=True)
    ]
    result.update(
        amplitude=math.hypot(a, b),
        phase_rad=math.atan2(b, a),
        offset=offset,
        r_squared=_r_squared(fit_ys, model),
        displayed_points=float(len(xs)),
        fitted_points=float(len(fit_xs)),
    )
    return result


def _two_qubit_parity(point: LivePoint) -> float:
    """Project one typed two-qubit joint readout point to Z-basis parity."""

    if len(point.readout_qubits) != 2 or len(point.counts) != 4:
        raise ValueError(
            "parity_phase analysis requires typed joint counts for exactly two qubits"
        )
    return computational_basis_parity(point.counts, shots=point.shots)


def fit_lorentzian(xs: list[float], ys: list[float]) -> dict[str, float]:
    """Fit ``offset + amplitude/(1 + ((x-center)/half_width)^2)``."""
    if len(xs) < 5:
        raise ValueError("lorentzian fit needs at least 5 points")
    left, right = min(xs), max(xs)
    span = right - left
    if span <= 0.0:
        raise ValueError("lorentzian fit needs a non-degenerate x range")
    unique = sorted(set(xs))
    min_spacing = min(
        (b - a for a, b in zip(unique, unique[1:]) if b > a),
        default=span / 10.0,
    )
    width_lo = max(min_spacing * 0.35, span / 400.0)
    width_hi = span
    best: tuple[float, float, float, float, float] | None = None
    for center_index in range(121):
        center = left + span * center_index / 120
        for width_index in range(101):
            fraction = width_index / 100
            half_width = width_lo * (width_hi / width_lo) ** fraction
            basis = [1.0 / (1.0 + ((x - center) / half_width) ** 2) for x in xs]
            amplitude, offset = _linear_least_squares(basis, ys)
            model = [offset + amplitude * value for value in basis]
            r2 = _r_squared(ys, model)
            if best is None or r2 > best[0]:
                best = (r2, center, half_width, amplitude, offset)
    assert best is not None
    r2, center, half_width, amplitude, offset = best
    return {
        "center": center,
        "half_width": half_width,
        "fwhm": 2.0 * half_width,
        "amplitude": amplitude,
        "offset": offset,
        "r_squared": r2,
    }


def _sinusoid_least_squares(
    cosine: list[float], sine: list[float], ys: list[float],
) -> tuple[float, float, float]:
    mean_c = sum(cosine) / len(cosine)
    mean_s = sum(sine) / len(sine)
    mean_y = sum(ys) / len(ys)
    centered_c = [value - mean_c for value in cosine]
    centered_s = [value - mean_s for value in sine]
    centered_y = [value - mean_y for value in ys]
    cc = sum(value * value for value in centered_c)
    ss = sum(value * value for value in centered_s)
    cs = sum(a * b for a, b in zip(centered_c, centered_s, strict=True))
    cy = sum(a * b for a, b in zip(centered_c, centered_y, strict=True))
    sy = sum(a * b for a, b in zip(centered_s, centered_y, strict=True))
    determinant = cc * ss - cs * cs
    if abs(determinant) < 1e-15:
        return 0.0, 0.0, mean_y
    a = (cy * ss - sy * cs) / determinant
    b = (sy * cc - cy * cs) / determinant
    offset = mean_y - a * mean_c - b * mean_s
    return a, b, offset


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


def _quality() -> FitterOutput:
    return FitterOutput("r_squared", unit="1", role="quality")


register("rabi", fit_rabi, descriptor=FitterDescriptor(
    outputs=(
        FitterOutput("t_pi", unit="axis", role="estimate"),
        FitterOutput("amplitude"), FitterOutput("offset"), _quality(),
    ),
    min_points=3,
))
register("exponential_decay", fit_exponential_decay, descriptor=FitterDescriptor(
    outputs=(
        FitterOutput("tau", unit="axis", role="estimate"),
        FitterOutput("amplitude"), FitterOutput("offset"), _quality(),
    ),
    min_points=3,
))
register("lorentzian", fit_lorentzian, descriptor=FitterDescriptor(
    outputs=(
        FitterOutput("center", unit="axis", role="estimate"),
        FitterOutput("half_width", unit="axis"), FitterOutput("fwhm", unit="axis"),
        FitterOutput("amplitude"), FitterOutput("offset"), _quality(),
    ),
    min_points=5,
))
register("ramsey", fit_ramsey, descriptor=FitterDescriptor(
    outputs=(
        FitterOutput("frequency", unit="1/axis", role="estimate"),
        FitterOutput("period", unit="axis"), FitterOutput("amplitude"),
        FitterOutput("phase_rad", unit="rad"), FitterOutput("offset"), _quality(),
    ),
    min_points=5,
))
register("parity_phase", fit_parity_phase, point_projector=_two_qubit_parity, descriptor=FitterDescriptor(
    # ``closure_error`` is only reported when the axis spans a whole number of
    # turns, so it is deliberately *not* part of the declared contract: a graph
    # may only reference outputs that are present on every successful fit.
    outputs=(
        FitterOutput("amplitude", role="estimate"), FitterOutput("phase_rad", unit="rad"),
        FitterOutput("offset"),
        FitterOutput("displayed_points"), FitterOutput("fitted_points"), _quality(),
    ),
    min_points=5,
    input_kind="joint_counts",
))
register("linear", fit_linear, descriptor=FitterDescriptor(
    outputs=(
        FitterOutput("slope", role="estimate"), FitterOutput("intercept"), _quality(),
    ),
    min_points=1,
))
register("snapshot", summarize_snapshot, descriptor=FitterDescriptor(
    outputs=(
        FitterOutput("mean_probability", unit="1", role="estimate"),
        FitterOutput("min_probability", unit="1"), FitterOutput("max_probability", unit="1"),
    ),
    min_points=1,
))
