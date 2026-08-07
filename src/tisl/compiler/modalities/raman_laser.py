"""雷射 modality —— 雙光子 Raman 躍遷 + AOD 空間定址。

放在這裡不是為了「也支援雷射」，而是為了讓 laser-free 的那條路**有東西可比**。
一個只實作了一種 modality 的 modality 抽象層，是沒有被驗證過的抽象層。

與 :mod:`.microwave_nearfield` 的差別集中在三處，而且它們都是結構性的：

============  ==========================  ==============================
              ``raman_laser``             ``microwave_nearfield``
============  ==========================  ==============================
定址          空間（AOD 偏轉到某位置）     頻譜（頻率調到某顆離子共振）
單量子位元    每顆離子一條獨立光束通道      一條共用天線，不同 tone
雙量子位元    雙色邊帶（兩個 tone）        一道相位調變連續場（一個 tone）
============  ==========================  ==============================

最後一列是這個抽象層真正被測試到的地方：MS 閘降出**兩個** PulseOp
（紅藍邊帶），MAGIC 閘降出**一個**帶相位調變的 PulseOp。
如果 modality 介面只是個裝飾，這兩者不可能都自然地表達出來。

參考值取自公開文獻的典型量級，**不是任何本地機台的校正值**。
"""

from __future__ import annotations

import math

from ...contracts.circuit import IDLE, MEASURE, RX, RY, RZ, XXPHASE, NativeOp
from ...contracts.device import ADDRESSING_SPATIAL, DeviceProfile, DeviceProfileError
from ...contracts.schedule import ENVELOPE_BLACKMAN, ENVELOPE_SQUARE, PulseOp

MODALITY_ID = "raman_laser"

REQUIRED_QUBIT_KEYS: tuple[str, ...] = ("aod_x_mhz", "aod_y_mhz", "t_pi_us")
REQUIRED_GLOBALS: tuple[str, ...] = ("motional_mode_khz",)


class RamanLaserModality:
    """雙光子 Raman：全域光束 + 個別定址光束。"""

    modality_id = MODALITY_ID

    def validate(self, profile: DeviceProfile) -> None:
        if profile.addressing != ADDRESSING_SPATIAL:
            raise DeviceProfileError(
                f"{profile.device_id}: Raman addressing is spatial (the AOD steers a beam), "
                f"but this profile declares addressing={profile.addressing!r}."
            )
        missing_globals = [k for k in REQUIRED_GLOBALS if k not in profile.globals]
        if missing_globals:
            raise DeviceProfileError(f"{profile.device_id}: Raman needs globals {missing_globals}")
        if not profile.channels_with_role("drive"):
            raise DeviceProfileError(f"{profile.device_id}: no channel with role 'drive'")
        for entry in profile.qubits:
            missing = [k for k in REQUIRED_QUBIT_KEYS if k not in entry.values]
            if missing:
                raise DeviceProfileError(
                    f"{profile.device_id}: q{entry.qubit} is missing {missing}. "
                    "aod_x/y_mhz IS the addressing — an ion without a beam position "
                    "cannot be driven."
                )

    def required_channels(self, profile: DeviceProfile) -> tuple[str, ...]:
        return profile.channels_with_role("drive")

    def limitations(self, profile: DeviceProfile) -> tuple[str, ...]:
        return (
            "gate parameters are reference values of typical magnitude, not measurements "
            "taken on this device",
            "the compiler does not model beam-pointing drift, which is the dominant "
            "addressing error of spatial addressing",
            "AC Stark shifts from the off-resonant Raman beams are not compensated here",
        )

    # ---------------------------------------------------------------- 降階

    def lower(self, op: NativeOp, index: int, profile: DeviceProfile) -> tuple[PulseOp, ...]:
        if op.kind in (RX, RY):
            return self._rotation(op, index, profile)
        if op.kind == RZ:
            return self._virtual_z(op, index, profile)
        if op.kind == XXPHASE:
            return self._ms_gate(op, index, profile)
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
            magnitude = math.pi * pulse.duration_us / cal["t_pi_us"]
            axis_turns = 0.0 if pulse.origin_kind == RX else 0.25
            flipped = abs((pulse.phase_turns - axis_turns) % 1.0 - 0.5) < 1e-9
            return -magnitude if flipped else magnitude
        if pulse.origin_kind == XXPHASE:
            gate_us = profile.globals.get("xx_gate_us", 200.0)
            return (math.pi / 4.0) * pulse.duration_us / gate_us
        return 0.0

    def _beam(self, profile: DeviceProfile, qubit: int) -> str:
        """每顆離子有自己的個別定址光束通道；沒有就退回共用通道。"""
        drive = profile.channels_with_role("drive")
        named = f"raman_ind_{qubit}"
        return named if named in profile.channel_names else drive[0]

    def _rotation(self, op: NativeOp, index: int, profile: DeviceProfile) -> tuple[PulseOp, ...]:
        cal = profile.calibration(op.q1)
        duration_us = cal["t_pi_us"] * abs(op.angle) / math.pi
        phase_turns = (0.0 if op.kind == RX else 0.25) + (0.5 if op.angle < 0 else 0.0)
        return (
            PulseOp(
                channel=self._beam(profile, op.q1),
                start_us=0.0,
                duration_us=duration_us,
                # 空間定址：頻率是 AOD 的偏轉頻率，它決定光束**打到哪裡**，
                # 不是離子的共振頻率。這和頻譜定址的語意相反。
                freq_mhz=cal["aod_x_mhz"],
                phase_turns=phase_turns % 1.0,
                amplitude=cal.get("drive_amplitude", 1.0),
                envelope=ENVELOPE_BLACKMAN,
                origin_kind=op.kind,
                origin_index=index,
                qubits=(op.q1,),
            ),
        )

    def _virtual_z(self, op: NativeOp, index: int, profile: DeviceProfile) -> tuple[PulseOp, ...]:
        cal = profile.calibration(op.q1)
        return (
            PulseOp(
                channel=self._beam(profile, op.q1),
                start_us=0.0,
                duration_us=0.0,
                freq_mhz=cal["aod_x_mhz"],
                phase_turns=(op.angle / (2.0 * math.pi)) % 1.0,
                amplitude=0.0,
                origin_kind=RZ,
                origin_index=index,
                qubits=(op.q1,),
            ),
        )

    def _ms_gate(self, op: NativeOp, index: int, profile: DeviceProfile) -> tuple[PulseOp, ...]:
        """Mølmer–Sørensen：**雙色**邊帶，每顆離子兩個 tone。

        這是與 MAGIC 最明顯的差別——那邊是一個 tone 加相位調變。
        兩者都能糾纏，但控制系統要準備的東西完全不同。
        """
        gate_us = profile.globals.get("xx_gate_us", 200.0)
        duration_us = gate_us * abs(op.angle) / (math.pi / 4.0)
        mode_mhz = profile.globals["motional_mode_khz"] / 1000.0
        detuning_mhz = profile.globals.get("ms_detuning_khz", 5.0) / 1000.0

        pulses = []
        for qubit in (op.q1, op.q2):
            cal = profile.calibration(qubit)
            for sign in (+1.0, -1.0):     # 藍、紅邊帶
                pulses.append(
                    PulseOp(
                        channel=self._beam(profile, qubit),
                        start_us=0.0,
                        duration_us=duration_us,
                        freq_mhz=cal["aod_x_mhz"],
                        phase_turns=0.0,
                        amplitude=cal.get("drive_amplitude", 1.0) / 2.0,
                        envelope=ENVELOPE_BLACKMAN,
                        detuning_mhz=sign * (mode_mhz - detuning_mhz),
                        origin_kind=XXPHASE,
                        origin_index=index,
                        qubits=(op.q1, op.q2),
                    )
                )
        return tuple(pulses)

    def _idle(self, op: NativeOp, index: int, profile: DeviceProfile) -> tuple[PulseOp, ...]:
        return (
            PulseOp(
                channel=self._beam(profile, op.q1),
                start_us=0.0,
                duration_us=op.angle * 1e6,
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
                "readout channel"
            )
        return (
            PulseOp(
                channel=readout[0],
                start_us=0.0,
                duration_us=profile.globals.get("detect_us", 400.0),
                amplitude=1.0,
                envelope=ENVELOPE_SQUARE,
                origin_kind=MEASURE,
                origin_index=index,
                qubits=(op.q1,),
            ),
        )


MODALITY = RamanLaserModality()
