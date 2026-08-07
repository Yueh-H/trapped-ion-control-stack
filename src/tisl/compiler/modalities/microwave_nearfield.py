"""Laser-free modality —— MAGIC（Magnetic Gradient Induced Coupling）。

同調控制完全用長波長輻射（微波／RF）+ 靜態磁場梯度，不用雷射。

## 參考文獻與這些數字的地位

預設值取自公開文獻，**不是本平台量到的，也不是任何本地機台的校正值**：

* T. Sriarunothai 等，*Fast, Robust, and Laser-Free Universal Entangling Gates
  for Trapped-Ion Quantum Computing*, Phys. Rev. X **15**, 021079 (2025)；
  arXiv:2403.04730。（作者含 eleQtron GmbH, Siegen）
* Ch. Piltz 等，*A trapped-ion-based quantum byte with 10⁻⁵ next-neighbour
  cross-talk*, Nat. Commun. **5**, 4679 (2014)。

它們在這裡的角色是**讓 profile 有一組物理上自洽的預設**，這樣掃描範圍、
閘長度、通道規格才不是憑空捏的。任何由它們產生的結果都是模擬，
claim level 不會因為數字來自真的論文而升級。

## 這個 modality 與雷射系統的三個結構性差別

**1. 定址在頻率空間，不在真實空間。**
19.09 T/m 的靜態梯度讓每顆離子的共振頻率不同（論文中相鄰兩顆差
2π × 4.342(1) MHz）。所以「打到第 3 顆離子」= 把驅動頻率調到它的共振，
而不是把光束偏到它的位置。物理上只有**一根天線**，個別定址是
同一條通道上的不同 tone——這對通道模型的影響是根本性的。

**2. 單量子位元閘的速率由驅動場強度決定，不由光強決定。**
論文的 Ω₁ = 2π × 94.8 kHz。旋轉角 θ 的脈衝長度 = θ / Ω₁。

**3. 雙量子位元閘是一道相位調變的連續場，不是方波。**
double-dressed states：每顆離子加一道 Rabi 頻率 Ω₁、以 Ω₁ 為調變頻率、
深度 Ω₂ 的相位調變場（論文 Ω₂ = 2π × 71 kHz，Ω₂/Ω₁ ≈ 0.75），
失諧 ε = ν − Ω₁ 且滿足 ε = ην。有效耦合 J ∝ (ην)² / (8ε)。
論文量到 Bell |Φ⁺⟩ 閘長 313 μs、保真度 98⁺²₋₃ %。

.. warning::

   **laser-free 指的是同調控制。** 論文本身仍使用 Doppler 冷卻
   （之後接 RF 邊帶冷卻）與光學態讀出。這個限制會被寫進排程的 notes，
   一路帶進證據包——它太容易在轉述時消失。
"""

from __future__ import annotations

import math

from ...contracts.circuit import IDLE, MEASURE, RX, RY, RZ, XXPHASE, NativeOp
from ...contracts.device import (
    ADDRESSING_SPECTRAL,
    LASER_FREE_GATES,
    DeviceProfile,
    DeviceProfileError,
)
from ...contracts.schedule import ENVELOPE_SQUARE, PulseOp

MODALITY_ID = "microwave_nearfield"

#: 文獻參考值（PRX 15, 021079 / arXiv:2403.04730）。單位一律寫在名字裡。
REF_GRADIENT_T_PER_M = 19.09
REF_QUBIT_SPLITTING_HZ = 12.6e9
REF_RABI_KHZ = 94.8            # Ω₁ / 2π
REF_PM_DEPTH_KHZ = 71.0        # Ω₂ / 2π
REF_COM_MODE_KHZ = 98.08       # ν / 2π
REF_RADIAL_MODE_KHZ = 380.0
REF_NEIGHBOUR_SPACING_MHZ = 4.342
REF_BELL_GATE_US = 313.0

#: profile 必須提供的每顆離子校正值。缺任何一個都要**指名**。
REQUIRED_QUBIT_KEYS: tuple[str, ...] = ("freq_offset_mhz", "rabi_khz")
#: profile 必須提供的全域值。
REQUIRED_GLOBALS: tuple[str, ...] = ("gradient_t_per_m", "com_mode_khz")
#: profile 必須提供的通道角色。
DRIVE_CHANNEL_ROLE = "drive"


class MicrowaveNearFieldModality:
    """MAGIC：微波／RF + 靜態磁場梯度。"""

    modality_id = MODALITY_ID

    # ---------------------------------------------------------------- 檢查

    def validate(self, profile: DeviceProfile) -> None:
        if profile.addressing != ADDRESSING_SPECTRAL:
            raise DeviceProfileError(
                f"{profile.device_id}: MAGIC addresses ions in frequency space, but this profile "
                f"declares addressing={profile.addressing!r}. A spatial-addressing profile means "
                "there is a beam to steer; there is no beam here."
            )
        missing_globals = [k for k in REQUIRED_GLOBALS if k not in profile.globals]
        if missing_globals:
            raise DeviceProfileError(
                f"{profile.device_id}: MAGIC needs globals {missing_globals}. "
                "The gradient sets both the addressing spacing and the spin-motion coupling; "
                "without it nothing about this modality is defined."
            )
        if profile.globals["gradient_t_per_m"] <= 0.0:
            raise DeviceProfileError(
                f"{profile.device_id}: gradient_t_per_m must be positive — a zero gradient "
                "removes both individual addressing and the two-qubit coupling."
            )
        if not profile.channels_with_role(DRIVE_CHANNEL_ROLE):
            raise DeviceProfileError(
                f"{profile.device_id}: no channel with role {DRIVE_CHANNEL_ROLE!r}"
            )
        for entry in profile.qubits:
            missing = [k for k in REQUIRED_QUBIT_KEYS if k not in entry.values]
            if missing:
                raise DeviceProfileError(
                    f"{profile.device_id}: q{entry.qubit} is missing {missing}. "
                    "freq_offset_mhz IS the addressing — an ion without it cannot be selected."
                )
        self._check_addressing_is_resolvable(profile)

    def _check_addressing_is_resolvable(self, profile: DeviceProfile) -> None:
        """兩顆離子的共振太接近 = 定址不成立。

        這個檢查是 spectral addressing 特有的，spatial 沒有對應物。
        分離度必須大於驅動的頻譜寬度（≈ Rabi 頻率），否則驅動一顆會同時
        驅動另一顆——那不是 crosstalk 大一點，是根本沒有個別定址。
        """
        entries = sorted(profile.qubits, key=lambda q: q.values["freq_offset_mhz"])
        for left, right in zip(entries, entries[1:]):
            spacing_mhz = abs(right.values["freq_offset_mhz"] - left.values["freq_offset_mhz"])
            linewidth_mhz = max(left.values["rabi_khz"], right.values["rabi_khz"]) / 1000.0
            if spacing_mhz <= linewidth_mhz:
                raise DeviceProfileError(
                    f"{profile.device_id}: q{left.qubit} and q{right.qubit} are "
                    f"{spacing_mhz * 1000:.1f} kHz apart but the drive linewidth is "
                    f"{linewidth_mhz * 1000:.1f} kHz. Spectral addressing needs the ions "
                    "resolved; increase the gradient or lower the Rabi frequency."
                )

    def required_channels(self, profile: DeviceProfile) -> tuple[str, ...]:
        return profile.channels_with_role(DRIVE_CHANNEL_ROLE)

    def limitations(self, profile: DeviceProfile) -> tuple[str, ...]:
        limits = [
            "gate parameters are literature reference values (Phys. Rev. X 15, 021079 / "
            "arXiv:2403.04730), not measurements taken on this device",
        ]
        if profile.laser_free_scope == LASER_FREE_GATES:
            limits.append(
                "laser-free applies to coherent control only: Doppler cooling, rf sideband "
                "cooling and optical state detection are still laser-based in this profile"
            )
        limits.append(
            "the compiler emits one drive tone per ion; it does not model crosstalk between "
            "spectrally-neighbouring ions, which is the dominant addressing error of this scheme"
        )
        return tuple(limits)

    # ---------------------------------------------------------------- 降階

    def lower(self, op: NativeOp, index: int, profile: DeviceProfile) -> tuple[PulseOp, ...]:
        if op.kind in (RX, RY):
            return self._rotation(op, index, profile)
        if op.kind == RZ:
            return self._virtual_z(op, index, profile)
        if op.kind == XXPHASE:
            return self._magic_xx(op, index, profile)
        if op.kind == IDLE:
            return self._idle(op, index, profile)
        if op.kind == MEASURE:
            return self._measure(op, index, profile)
        raise DeviceProfileError(f"{MODALITY_ID} cannot lower {op.kind!r}")

    def effective_angle(self, pulse: PulseOp, profile: DeviceProfile) -> float:
        """脈衝 → 角度。與 :meth:`lower` 互為反函式（由測試釘住往返）。"""
        if pulse.origin_kind == RZ:
            return pulse.phase_turns * 2.0 * math.pi
        if pulse.origin_kind in (RX, RY):
            cal = profile.calibration(pulse.qubits[0])
            magnitude = 2.0 * math.pi * cal["rabi_khz"] * 1e3 * pulse.duration_us * 1e-6
            axis_turns = 0.0 if pulse.origin_kind == RX else 0.25
            flipped = abs((pulse.phase_turns - axis_turns) % 1.0 - 0.5) < 1e-9
            return -magnitude if flipped else magnitude
        if pulse.origin_kind == XXPHASE:
            gate_us = profile.globals.get("xx_gate_us", REF_BELL_GATE_US)
            return (math.pi / 4.0) * pulse.duration_us / gate_us
        return 0.0

    def _drive_channel(self, profile: DeviceProfile) -> str:
        # 物理上只有一根天線：所有離子共用同一條驅動通道，靠頻率分開。
        return self.required_channels(profile)[0]

    def _rotation(self, op: NativeOp, index: int, profile: DeviceProfile) -> tuple[PulseOp, ...]:
        """共振脈衝。長度 = θ / Ω₁；轉軸由相位決定。"""
        cal = profile.calibration(op.q1)
        rabi_hz = cal["rabi_khz"] * 1e3
        duration_us = abs(op.angle) / (2.0 * math.pi * rabi_hz) * 1e6
        # 負角度 = 反方向轉 = 相位加半圈。用負的持續時間表示是行不通的。
        phase_turns = (0.0 if op.kind == RX else 0.25) + (0.5 if op.angle < 0 else 0.0)
        return (
            PulseOp(
                channel=self._drive_channel(profile),
                start_us=0.0,
                duration_us=duration_us,
                freq_mhz=cal["freq_offset_mhz"],
                phase_turns=phase_turns % 1.0,
                amplitude=cal.get("drive_amplitude", 1.0),
                envelope=ENVELOPE_SQUARE,
                origin_kind=op.kind,
                origin_index=index,
                qubits=(op.q1,),
            ),
        )

    def _virtual_z(self, op: NativeOp, index: int, profile: DeviceProfile) -> tuple[PulseOp, ...]:
        """RZ 是零長度的相位推進，不是脈衝。

        這不是最佳化，是這個 modality 的事實：qubit 的相位參考就是驅動場的
        相位，改參考不需要照任何東西。留一個 duration=0 的 op 而不是完全
        不留，是為了讓證據裡看得到「這裡確實有一個 Z 閘」。
        """
        cal = profile.calibration(op.q1)
        return (
            PulseOp(
                channel=self._drive_channel(profile),
                start_us=0.0,
                duration_us=0.0,
                freq_mhz=cal["freq_offset_mhz"],
                phase_turns=(op.angle / (2.0 * math.pi)) % 1.0,
                amplitude=0.0,
                origin_kind=RZ,
                origin_index=index,
                qubits=(op.q1,),
            ),
        )

    def _magic_xx(self, op: NativeOp, index: int, profile: DeviceProfile) -> tuple[PulseOp, ...]:
        """double-dressed 閘：**每顆離子一道相位調變的連續場**，同時施加。

        參數關係取自 PRX 15, 021079：調變頻率 = Ω₁，調變深度 = Ω₂，
        兩者的比值（≈0.75）是主要的校正旋鈕，所以 ``pm_depth`` 是可掃描欄位。
        閘長由有效耦合 J ∝ (ην)²/(8ε) 決定；這裡用 profile 的
        ``xx_gate_us`` 做為 XX(π/4) 的參考長度，並依角度線性縮放。
        """
        gate_us = profile.globals.get("xx_gate_us", REF_BELL_GATE_US)
        # XX(π/4) 是最大糾纏。其餘角度按比例——一階近似，夠用於排程與掃描，
        # 但**不是**閘設計；真正的波形最佳化不在這一層。
        duration_us = gate_us * abs(op.angle) / (math.pi / 4.0)
        channel = self._drive_channel(profile)

        pulses = []
        for qubit in (op.q1, op.q2):
            cal = profile.calibration(qubit)
            rabi_khz = cal["rabi_khz"]
            pulses.append(
                PulseOp(
                    channel=channel,
                    start_us=0.0,
                    duration_us=duration_us,
                    freq_mhz=cal["freq_offset_mhz"],
                    phase_turns=0.0,
                    amplitude=cal.get("drive_amplitude", 1.0),
                    envelope=ENVELOPE_SQUARE,
                    # 連續驅動的相位調變：這兩個欄位就是這個閘的本體。
                    pm_freq_mhz=rabi_khz / 1000.0,
                    pm_depth=cal.get("pm_depth", REF_PM_DEPTH_KHZ / REF_RABI_KHZ),
                    # ε = ν − Ω₁
                    detuning_mhz=(profile.globals["com_mode_khz"] - rabi_khz) / 1000.0,
                    origin_kind=XXPHASE,
                    origin_index=index,
                    qubits=(op.q1, op.q2),
                )
            )
        return tuple(pulses)

    def _idle(self, op: NativeOp, index: int, profile: DeviceProfile) -> tuple[PulseOp, ...]:
        return (
            PulseOp(
                channel=self._drive_channel(profile),
                start_us=0.0,
                duration_us=op.angle * 1e6,   # idle 的 angle 是秒
                amplitude=0.0,
                origin_kind=IDLE,
                origin_index=index,
                qubits=(op.q1,),
            ),
        )

    def _measure(self, op: NativeOp, index: int, profile: DeviceProfile) -> tuple[PulseOp, ...]:
        readout = profile.channels_with_role("readout")
        if not readout:
            raise DeviceProfileError(
                f"{profile.device_id}: the circuit measures q{op.q1} but the profile has no "
                "readout channel. In this modality readout is still optical — it does not "
                "come for free with the laser-free drive."
            )
        return (
            PulseOp(
                channel=readout[0],
                start_us=0.0,
                duration_us=profile.globals.get("detect_us", 400.0),
                amplitude=1.0,
                origin_kind=MEASURE,
                origin_index=index,
                qubits=(op.q1,),
            ),
        )


MODALITY = MicrowaveNearFieldModality()
