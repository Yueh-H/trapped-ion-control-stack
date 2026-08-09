"""Mølmer–Sørensen 閘的設計與**驗收前檢查**（host-side，不需要 ARTIQ）。

## 為什麼一個閘需要一個模組

MS 閘不是「開一段脈衝」。它的正確性取決於兩件在相空間裡發生、
但在時域波形上看不出來的事：

1. **軌跡必須閉合**。閘結束時 ``α(τ) = 0``，否則自旋與運動態仍然糾纏——
   量出來的表現是保真度上不去，而波形本身完全正常。
2. **累積的幾何相位必須等於目標角度**。

所以這個模組的產出不是波形，是一份**通過檢查的設計**。
:func:`validate` 不通過就不該送去執行，而不是跑完再看數字漂不漂亮。

## 唯一的物理輸入

只有一條關係式是從文獻拿的，其餘全部是它的推論或比值（比值與慣例無關）：

    τ = K / ε        且        η·Ω = ε / (2√K)

其中 ε 是雙色驅動相對運動邊帶的失諧（Hz）、K 是相空間迴圈數、
η 是 Lamb–Dicke 參數、Ω 是單離子 Rabi 頻率（Hz）。
（``ν``、``μ`` 之間 ε = ν − μ。）

刻意**不**在程式裡放幾何相位的閉式係數：那個係數隨慣例差 2 或 4 倍，
而記錯的後果是一個角度錯掉的閘配上一條看起來完美的曲線。
相位調變之後的 Ω 由**比值**求出（見 :func:`solve_rabi_khz`），
比值裡那個係數會消掉。

## 相位調變

把閘切成數段、每段給一個固定相位，可以讓軌跡對 ε 的漂移不敏感
（Green & Biercuk, arXiv:1408.2749；Milne 等, Phys. Rev. Applied **13**,
024022 (2020)）。這與 arXiv:2403.04730 的 laser-free 閘用相位調變換取
穩健性是同一個想法，差別在那邊是連續調變、這邊是分段——
因為 AD9910 的 single-tone profile 只有 8 組，切換是離散的。

**分段是取樣，不是等價。** 取樣誤差可以算，見 :func:`closure_error`。
"""

from __future__ import annotations

import cmath
import math
import random
from dataclasses import dataclass, replace

#: AD9910 的 single-tone profile 數。超過就得改用 RAM 模式——
#: 那是另一種硬體用法，不是「多幾段」而已，所以這裡直接拒絕。
MAX_DDS_PROFILES = 8

#: 軌跡積分的取樣數（每段）。閉合誤差是對這個數收斂的量，
#: 所以它是模組常數而不是呼叫端參數：不同呼叫端用不同取樣數，
#: 算出來的「閉合誤差」就不可比。
SAMPLES_PER_SEGMENT = 256


class MSGateError(ValueError):
    """閘的設計不合法或未通過檢查。"""


@dataclass(frozen=True, slots=True)
class MSSegment:
    """一段固定相位的驅動。``phase_turns`` 是**運動相位**（見下）。"""

    duration_us: float
    phase_turns: float = 0.0

    def __post_init__(self) -> None:
        if not math.isfinite(self.duration_us):
            raise MSGateError("segment duration must be finite")
        if not math.isfinite(self.phase_turns):
            raise MSGateError("segment phase must be finite")
        if self.duration_us <= 0.0:
            raise MSGateError(f"segment duration must be positive, got {self.duration_us}")


@dataclass(frozen=True, slots=True)
class MSGateSpec:
    """一個 MS 閘的完整設計。

    ``segments`` 為單段且相位 0 時，就是課本上的未調變 MS 閘。
    """

    mode_khz: float          # ν —— 運動模頻率
    detuning_khz: float      # ε —— 雙色驅動相對邊帶的失諧
    loops: int               # K —— 相空間迴圈數
    eta: float               # η —— Lamb–Dicke 參數
    target_angle: float = math.pi / 4     # XX(θ)；π/4 為最大糾纏
    #: 分段。預設是空的：**沒有分段的設計不是一個閘**，而是一組參數。
    #: 用 :func:`plain` 或 :func:`optimise_phases` 之類的方案把它填起來。
    segments: tuple[MSSegment, ...] = ()
    spin_phase_turns: float = 0.0

    def __post_init__(self) -> None:
        finite_fields = {
            "mode": self.mode_khz,
            "detuning": self.detuning_khz,
            "Lamb-Dicke parameter": self.eta,
            "target angle": self.target_angle,
            "spin phase": self.spin_phase_turns,
        }
        for name, value in finite_fields.items():
            if not math.isfinite(value):
                raise MSGateError(f"{name} must be finite")
        if self.detuning_khz <= 0.0:
            raise MSGateError("detuning must be positive")
        if isinstance(self.loops, bool) or not isinstance(self.loops, int) or self.loops < 1:
            raise MSGateError("a gate needs at least one phase-space loop")
        if not 0.0 < self.eta < 1.0:
            raise MSGateError(f"Lamb-Dicke parameter {self.eta} is outside (0, 1)")
        if self.target_angle <= 0.0:
            raise MSGateError("target angle must be positive")
        if self.mode_khz <= self.detuning_khz:
            raise MSGateError(
                f"detuning {self.detuning_khz} kHz is not small compared with the mode "
                f"{self.mode_khz} kHz; the sideband approximation does not hold here"
            )

    # -- 由文獻關係式推出的量 ------------------------------------------------

    @property
    def gate_us(self) -> float:
        """τ = K / ε。"""
        return self.loops / (self.detuning_khz * 1e3) * 1e6

    @property
    def tone_offset_khz(self) -> float:
        """雙色 tone 相對載波的偏移 μ = ν − ε。紅色為 −μ、藍色為 +μ。"""
        return self.mode_khz - self.detuning_khz

    @property
    def unmodulated_rabi_khz(self) -> float:
        """η·Ω = ε / (2√K)。"""
        return self.detuning_khz / (2.0 * self.eta * math.sqrt(self.loops))

    def with_segments(self, segments: tuple[MSSegment, ...]) -> MSGateSpec:
        """換一組分段，並把每段長度重新正規化到 τ。"""
        total = sum(s.duration_us for s in segments)
        if total <= 0.0:
            raise MSGateError("segment durations sum to zero")
        scale = self.gate_us / total
        return replace(self, segments=tuple(
            replace(s, duration_us=s.duration_us * scale) for s in segments
        ))


# --- 相空間軌跡 --------------------------------------------------------------

def trajectory(spec: MSGateSpec, *, detuning_error_khz: float = 0.0) -> list[complex]:
    """相空間軌跡 α(t)，取樣點等距。

    共同的比例因子（ηΩ/2）被刻意省略：所有檢查都是閉合（是否為零）
    或比值，兩者都與這個因子無關。

    ``detuning_error_khz`` 讓呼叫端問「如果模頻率漂了會怎樣」——
    那正是相位調變要換取的東西。
    """
    if not math.isfinite(detuning_error_khz):
        raise MSGateError("detuning error must be finite")
    epsilon_hz = (spec.detuning_khz + detuning_error_khz) * 1e3
    points: list[complex] = [0j]
    alpha = 0j
    elapsed_s = 0.0

    for segment in spec.segments:
        step_s = segment.duration_us * 1e-6 / SAMPLES_PER_SEGMENT
        phase = cmath.exp(2j * math.pi * segment.phase_turns)
        for _ in range(SAMPLES_PER_SEGMENT):
            # 中點法：對這種振盪被積函數，梯形法的誤差會被誤讀成閉合誤差。
            mid = elapsed_s + step_s / 2.0
            alpha += phase * cmath.exp(2j * math.pi * epsilon_hz * mid) * step_s
            elapsed_s += step_s
            points.append(alpha)
    return points


def _trajectory_endpoint(spec: MSGateSpec, *, detuning_error_khz: float = 0.0) -> complex:
    """Return the same midpoint-rule endpoint as :func:`trajectory` without its history.

    Optimization asks for the endpoint millions of times but never consumes the
    intermediate samples.  Each constant-phase segment is a finite geometric
    series, so evaluating that series directly preserves the declared midpoint
    model while avoiding a ``segments * SAMPLES_PER_SEGMENT`` allocation and
    Python loop for every objective probe.
    """
    if not math.isfinite(detuning_error_khz):
        raise MSGateError("detuning error must be finite")
    angular_frequency = 2.0 * math.pi * (
        spec.detuning_khz + detuning_error_khz
    ) * 1e3
    alpha = 0j
    elapsed_s = 0.0

    for segment in spec.segments:
        duration_s = segment.duration_us * 1e-6
        step_s = duration_s / SAMPLES_PER_SEGMENT
        sample_rotation = cmath.exp(1j * angular_frequency * step_s)
        denominator = sample_rotation - 1.0
        first_sample = cmath.exp(
            1j * angular_frequency * (elapsed_s + step_s / 2.0)
        )
        if abs(denominator) < 1e-12:
            # Near an integer sample rotation, direct division loses precision.
            # This rare path is still bounded by the fixed sampling contract.
            sample_sum = sum(
                cmath.exp(
                    1j * angular_frequency * (elapsed_s + (index + 0.5) * step_s)
                )
                for index in range(SAMPLES_PER_SEGMENT)
            )
        else:
            sample_sum = first_sample * (
                (sample_rotation ** SAMPLES_PER_SEGMENT - 1.0) / denominator
            )
        phase = cmath.exp(2j * math.pi * segment.phase_turns)
        alpha += phase * step_s * sample_sum
        elapsed_s += duration_s
    return alpha


def closure_error(spec: MSGateSpec, *, detuning_error_khz: float = 0.0) -> float:
    """``|α(τ)|`` 正規化到「完全不閉合」的尺度。0 = 閉合，1 = 最糟。

    分母是「所有相位同調累加」的情形（也就是軌跡走成一條直線），
    所以這個數是無量綱、可跨設計比較的。
    """
    worst = spec.gate_us * 1e-6
    endpoint = _trajectory_endpoint(spec, detuning_error_khz=detuning_error_khz)
    return abs(endpoint) / worst if worst > 0 else 0.0


def enclosed_area(spec: MSGateSpec) -> float:
    """軌跡包住的有向面積。幾何相位正比於它——**比例常數刻意不寫死**。"""
    points = trajectory(spec)
    area = 0.0
    for current, following in zip(points, points[1:]):
        area += 0.5 * (current.real * following.imag - following.real * current.imag)
    return area


def solve_rabi_khz(spec: MSGateSpec) -> float:
    """這個分段設計要達到 ``target_angle`` 需要多大的 Ω。

    做法是與**未調變**的同 K 閘取比值：幾何相位 ∝ Ω²·面積，
    所以

        Ω = Ω_unmod · √( A_unmod / A_this ) · √( θ_target / (π/4) )

    比值把幾何相位的慣例常數消掉了——這正是不把那個常數寫死的理由。
    """
    unmodulated = replace(spec, segments=(MSSegment(duration_us=spec.gate_us),))
    reference_area = enclosed_area(unmodulated)
    area = enclosed_area(spec)
    if abs(area) < 1e-18:
        raise MSGateError(
            "this segment plan encloses no area, so it cannot produce an entangling phase "
            "at any drive strength"
        )
    angle_scale = spec.target_angle / (math.pi / 4.0)
    return spec.unmodulated_rabi_khz * math.sqrt(abs(reference_area / area) * angle_scale)


# --- 驗收前檢查 --------------------------------------------------------------

#: 閉合誤差上限。0.02 的意思是「殘餘位移不超過完全不閉合的 2%」。
#: 這是一個**設計**門檻，不是量測門檻——它擋的是算錯的設計，不是硬體誤差。
CLOSURE_TOLERANCE = 0.02

#: 穩健性掃描的失諧範圍（相對 ε 的比例）。
ROBUSTNESS_SPAN = 0.1


@dataclass(frozen=True, slots=True)
class MSGateReport:
    gate_us: float
    rabi_khz: float
    tone_offset_khz: float
    closure_error: float
    worst_closure_over_detuning: float
    segments: int
    problems: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.problems

    def to_dict(self) -> dict[str, object]:
        return {
            "gate_us": self.gate_us, "rabi_khz": self.rabi_khz,
            "tone_offset_khz": self.tone_offset_khz,
            "closure_error": self.closure_error,
            "worst_closure_over_detuning": self.worst_closure_over_detuning,
            "segments": self.segments, "problems": list(self.problems),
        }


def robustness(spec: MSGateSpec, *, points: int = 21) -> list[tuple[float, float]]:
    """失諧偏移 → 閉合誤差。相位調變買到的東西就是這條曲線的平坦程度。"""
    span = spec.detuning_khz * ROBUSTNESS_SPAN
    out = []
    for index in range(points):
        offset = -span + 2.0 * span * index / (points - 1)
        out.append((offset, closure_error(spec, detuning_error_khz=offset)))
    return out


def validate(spec: MSGateSpec) -> MSGateReport:
    """算出這個設計的所有可檢查量，並列出它過不了的地方。**不 raise。**

    回傳而不是丟例外，是因為呼叫端常常要的是「這個設計差多少」，
    而不是「停下來」。要 fail-closed 的地方用 :func:`require_valid`。
    """
    problems: list[str] = []

    if len(spec.segments) > MAX_DDS_PROFILES:
        problems.append(
            f"{len(spec.segments)} segments exceeds the {MAX_DDS_PROFILES} single-tone "
            "profiles an AD9910 has; this plan needs RAM mode, which is a different "
            "hardware path, not just more segments"
        )

    error = closure_error(spec)
    if error > CLOSURE_TOLERANCE:
        problems.append(
            f"phase-space trajectory does not close: |alpha(tau)| = {error:.4f} of full "
            f"scale, above the {CLOSURE_TOLERANCE} design tolerance. Spin and motion stay "
            "entangled; the waveform will look perfectly normal and the fidelity will not."
        )

    try:
        rabi_khz = solve_rabi_khz(spec)
    except MSGateError as exc:
        rabi_khz = float("nan")
        problems.append(str(exc))

    worst = max(value for _, value in robustness(spec))

    return MSGateReport(
        gate_us=spec.gate_us,
        rabi_khz=rabi_khz,
        tone_offset_khz=spec.tone_offset_khz,
        closure_error=error,
        worst_closure_over_detuning=worst,
        segments=len(spec.segments),
        problems=tuple(problems),
    )


def require_valid(spec: MSGateSpec) -> MSGateReport:
    """通不過就 raise。送去執行之前用這個。"""
    report = validate(spec)
    if not report.ok:
        raise MSGateError(
            "MS gate design rejected before execution:\n  - " + "\n  - ".join(report.problems)
        )
    return report


# --- 分段方案 ----------------------------------------------------------------

def plain(spec: MSGateSpec) -> MSGateSpec:
    """課本上的未調變 MS 閘：一段、相位 0。"""
    return spec.with_segments((MSSegment(duration_us=1.0),))


def sampled_sinusoid(spec: MSGateSpec, n_segments: int, amplitude_turns: float,
                     cycles: float = 1.0) -> MSGateSpec:
    """把連續的正弦相位調變取樣成分段常數。

    連續調變是 arXiv:2403.04730 用的形式；AD9910 的 single-tone profile
    給的是分段常數，所以這是**取樣**，不是等價。

    .. warning::

       這個形狀**不會**改善穩健性。實測（見
       ``tests/unit/test_ms_gate_design.py``）：未調變閘在 ±10% 失諧下的
       最差閉合誤差約 0.109，取樣正弦（n=8, A=0.2, cycles=2）約 0.141——
       更差。而且只有特定的 ``cycles`` 值會閉合。

       「有相位調變」不等於「穩健」。穩健的相位是解出來的，不是套一個
       好看的形狀，見 :func:`optimise_phases`。這個函式留著是為了讓那件事
       可以被示範，不是為了拿來用。
    """
    phases = [
        amplitude_turns * math.sin(2.0 * math.pi * cycles * (index + 0.5) / n_segments)
        for index in range(n_segments)
    ]
    return spec.with_segments(tuple(
        MSSegment(duration_us=1.0, phase_turns=phase) for phase in phases
    ))


#: 最佳化的重啟次數。固定值 + 固定 seed ⇒ 同樣的輸入得到逐 byte 相同的相位。
#: 這是重播能比對的前提，所以它不是呼叫端參數。
OPTIMISER_RESTARTS = 6
OPTIMISER_SEED = 20260806
#: 穩健性目標的取樣點數。奇數，讓 0 偏移一定被算到。
OPTIMISER_PROBES = 9


def optimise_phases(spec: MSGateSpec, n_segments: int) -> MSGateSpec:
    """解出一組讓軌跡**在一段失諧範圍內都接近閉合**的分段相位。

    這才是相位調變買到穩健性的方式：目標函數是「±10% 失諧範圍內的
    最差閉合誤差」，直接對它做座標下降。單純套一個解析形狀
    （見 :func:`sampled_sinusoid`）做不到這件事——實測會更差。

    做法刻意很笨：多起點 + 座標下降 + 步長減半。理由是
    **確定性**（固定 seed、固定重啟次數 ⇒ 逐 byte 相同的結果，重播才比對得起來）
    以及**零相依**。這不是最好的最佳化器；文獻上的做法會同時最佳化
    振幅與段長，並直接對失諧的一階導數加約束
    （Green & Biercuk, arXiv:1408.2749；Milne 等, PRApplied **13**, 024022 (2020)）。

    第一段的相位固定為 0：整體相位只是把軌跡轉一圈，不影響閉合，
    留著它會讓最佳化在一個沒有意義的方向上打轉。

    .. warning::

       **段數越多不代表越好。** 實測（raman-reference profile，±10% 失諧）：
       n=4 的最差閉合誤差 0.0062、需要 Ω=38 kHz；n=8 反而是 0.0151、
       且需要 Ω=66 kHz。原因是這個座標下降在 7 維空間裡探索得不夠，
       不是物理上做不到。要更多段就得換更好的最佳化器——
       在那之前，先用 :func:`validate` 比較，不要假設多就是好。
    """
    if not 2 <= n_segments <= MAX_DDS_PROFILES:
        raise MSGateError(
            f"n_segments must be in 2..{MAX_DDS_PROFILES} (an AD9910 has "
            f"{MAX_DDS_PROFILES} single-tone profiles)"
        )

    def build(phases: list[float]) -> MSGateSpec:
        return spec.with_segments(tuple(MSSegment(1.0, phase) for phase in phases))

    def cost(phases: list[float]) -> float:
        candidate = build(phases)
        span = spec.detuning_khz * ROBUSTNESS_SPAN
        return max(
            closure_error(candidate,
                          detuning_error_khz=-span + 2.0 * span * index / (OPTIMISER_PROBES - 1))
            for index in range(OPTIMISER_PROBES)
        )

    rng = random.Random(OPTIMISER_SEED)
    best_phases: list[float] | None = None
    best_cost = float("inf")

    for _ in range(OPTIMISER_RESTARTS):
        phases = [0.0] + [rng.uniform(-0.5, 0.5) for _ in range(n_segments - 1)]
        current = cost(phases)
        step = 0.25
        while step > 0.002:
            improved = False
            for index in range(1, n_segments):
                for delta in (step, -step):
                    trial = list(phases)
                    trial[index] += delta
                    value = cost(trial)
                    if value < current - 1e-9:
                        phases, current, improved = trial, value, True
            if not improved:
                step /= 2.0
        if current < best_cost:
            best_cost, best_phases = current, phases

    assert best_phases is not None
    return build(best_phases)


# --- 從 DeviceProfile 取參數 -------------------------------------------------

def from_profile(profile: object, *, loops: int = 1,
                 target_angle: float = math.pi / 4) -> MSGateSpec:
    """用一份 :class:`tisl.contracts.device.DeviceProfile` 建出未調變的設計。

    需要 ``globals`` 裡有 ``motional_mode_khz``、``ms_detuning_khz``、``lamb_dicke_eta``。
    缺哪一個就指名哪一個——閘的參數不該有「預設值」，那會讓一個沒設定過的
    機器看起來也能跑閘。
    """
    globals_ = getattr(profile, "globals", {})
    required = ("motional_mode_khz", "ms_detuning_khz", "lamb_dicke_eta")
    missing = [key for key in required if key not in globals_]
    if missing:
        raise MSGateError(
            f"{getattr(profile, 'device_id', '?')}: MS gate design needs globals {missing}. "
            "These are not given defaults on purpose — a machine that was never characterised "
            "should not look like one that can run an entangling gate."
        )
    spec = MSGateSpec(
        mode_khz=globals_["motional_mode_khz"],
        detuning_khz=globals_["ms_detuning_khz"],
        loops=loops,
        eta=globals_["lamb_dicke_eta"],
        target_angle=target_angle,
    )
    return plain(spec)
